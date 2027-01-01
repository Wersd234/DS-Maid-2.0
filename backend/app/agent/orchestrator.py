"""Core agent orchestration: streaming replies, tool calls and L3 approval.

The orchestrator keeps the system prompt byte-stable: only the static persona
card body and enabled long-term memories are sent as ``system``.  The exact
timestamp, channel name, channel instruction and per-turn vision context are
attached to the newest user message only, so channel switches share the same
KV prefix.  The database continues to store the user's original clean text.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.agent.llm_client import (
    LLMClient,
    LLMConfigurationError,
    LLMError,
    LLMUnreachableError,
)
from app.agent.memory_service import MemoryService
from app.agent.tag_parser import StreamTagBuffer, TagState
from app.config import Settings
from app.core.database import Database
from app.core.event_bus import EventBus
from app.core.persona import (
    PersonaChannelError,
    PersonaManager,
    PersonaNotLoadedError,
)
from app.core.ws_manager import WSManager
from app.tools.registry import RiskLevel, ToolRegistry

logger = logging.getLogger(__name__)

MAX_TOOL_ROUNDS: Final[int] = 10
DEFAULT_CONFIRM_TIMEOUT_S: Final[float] = 120.0

_WEEKDAY_NAMES: Final[tuple[str, ...]] = (
    "周一",
    "周二",
    "周三",
    "周四",
    "周五",
    "周六",
    "周日",
)
_CONVERSATION_ROLES: Final[frozenset[str]] = frozenset(
    {"user", "assistant", "system"}
)
_REJECTED_TOOL_RESULT: Final[dict[str, str]] = {
    "status": "rejected_by_user",
    "message": "主人取消了该操作",
}
_FALLBACK_RAW_TEXT: Final[str] = (
    "[mood:thinking][action:none]主人，我尝试了好几步还是没能得出结论呢……"
)
_FALLBACK_CLEAN_TEXT: Final[str] = (
    "主人，我尝试了好几步还是没能得出结论呢……"
)


@dataclass(slots=True)
class ChatTurnResult:
    """Result of one completed user turn."""

    message_id: str
    user_message_id: str
    clean_text: str
    mood: str
    action: str
    raw_text: str = ""
    tool_rounds: int = 0


@dataclass(slots=True)
class _ToolCallAccum:
    index: int
    id: str
    name: str
    arguments: str = "{}"


@dataclass(slots=True)
class _LLMTurn:
    raw_text: str
    clean_text: str
    mood: str
    action: str
    tool_calls: list[_ToolCallAccum]
    finish_reason: str | None = None


@dataclass(slots=True)
class _StreamProgress:
    """Best-effort clean text emitted so far, for cancellation persistence."""

    raw_text: str = ""
    clean_text: str = ""
    mood: str = "thinking"
    action: str = "none"


class AgentOrchestrator:
    """Process user messages through the LLM, tools and WebSocket clients."""

    def __init__(
        self,
        db: Database,
        persona: PersonaManager | None = None,
        llm_client: LLMClient | None = None,
        tool_registry: ToolRegistry | None = None,
        memory_service: MemoryService | None = None,
        ws_manager: WSManager | None = None,
        *,
        persona_manager: PersonaManager | None = None,
        event_bus: EventBus | None = None,
        settings: Settings | None = None,
        max_context_messages: int | None = None,
        max_tool_rounds: int = MAX_TOOL_ROUNDS,
        confirm_timeout_s: float | None = None,
        user_title: str | None = None,
        vision_context: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
        tz: str | None = None,
        tts_service: Any | None = None,
    ) -> None:
        resolved_persona = persona or persona_manager
        if resolved_persona is None:
            raise ValueError("persona manager is required")
        self.db = db
        self.persona = resolved_persona
        self.llm_client = llm_client
        self.tool_registry = tool_registry or ToolRegistry()
        self.memory_service = memory_service or MemoryService(db)
        self.ws_manager = ws_manager or WSManager()
        self.event_bus = event_bus
        self.settings = settings
        self.user_title = user_title
        self.vision_context = vision_context
        self._now_fn = now_fn
        self._tts_service = tts_service
        self.max_tool_rounds = max(1, int(max_tool_rounds))
        if max_context_messages is None:
            if settings is not None:
                max_context_messages = settings.max_context_messages
            else:
                max_context_messages = self.memory_service.max_context_messages
        self.max_context_messages = max(1, int(max_context_messages))
        if confirm_timeout_s is None:
            confirm_timeout_s = (
                settings.tool_confirm_timeout_s
                if settings is not None
                else DEFAULT_CONFIRM_TIMEOUT_S
            )
        self.confirm_timeout_s = float(confirm_timeout_s)

        if tz is None:
            timezone_name = (
                settings.tz if settings is not None else ""
            ) or os.getenv("TZ", "UTC")
        else:
            timezone_name = tz
        try:
            self._tzinfo: ZoneInfo | None = (
                ZoneInfo(timezone_name) if timezone_name else None
            )
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Unknown orchestrator timezone %r; falling back to local time",
                timezone_name,
            )
            self._tzinfo = None

        self._confirm_lock = asyncio.Lock()
        self._pending_confirmations: dict[str, asyncio.Future[bool]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._active_generation_tasks: dict[
            str,
            asyncio.Task[ChatTurnResult | None],
        ] = {}
        self._closed = False

    # ------------------------------------------------------------------
    # Time and prompt helpers
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        if self._now_fn is not None:
            now = self._now_fn()
        elif self._tzinfo is not None:
            now = datetime.now(self._tzinfo)
        else:
            now = datetime.now().astimezone()
        if now.tzinfo is None:
            now = (
                now.replace(tzinfo=self._tzinfo)
                if self._tzinfo is not None
                else now.astimezone()
            )
        elif self._tzinfo is not None:
            now = now.astimezone(self._tzinfo)
        return now

    def _iso_now(self) -> str:
        return self._now().isoformat(timespec="seconds")

    @staticmethod
    def _normalise_session_id(session_id: Any) -> str:
        if isinstance(session_id, str):
            normalised = session_id.strip()
            if normalised:
                return normalised
        return "main"

    @staticmethod
    def format_time_header(now: datetime, channel: str) -> str:
        """Build the cache-friendly timestamp prefix for the newest user message."""
        weekday = _WEEKDAY_NAMES[now.weekday()]
        return (
            f"[当前时间: {now.strftime('%Y-%m-%d')} {weekday} "
            f"{now.strftime('%H:%M')} | 通道: {channel}]"
        )

    def _build_system_prompt(
        self,
        channel: str,
        memory_lines: list[str],
    ) -> str:
        builder = self.persona.build_system_prompt
        try:
            parameters = inspect.signature(builder).parameters
        except (TypeError, ValueError):  # pragma: no cover - exotic fakes
            parameters = {}
        accepts_flag = "include_current_time" in parameters or any(
            parameter.kind is inspect.Parameter.VAR_KEYWORD
            for parameter in parameters.values()
        )
        if accepts_flag:
            return builder(
                channel,
                self.user_title,
                memory_lines,
                include_current_time=False,
            )
        return builder(
            channel,
            self.user_title,
            memory_lines,
        )

    def _channel_instruction(self, channel: str) -> str:
        getter = getattr(self.persona, "channel_instruction", None)
        if not callable(getter):
            return ""
        return str(getter(channel) or "").strip()

    def _build_user_prefix(self, now: datetime, channel: str) -> str:
        parts = [self.format_time_header(now, channel)]
        instruction = self._channel_instruction(channel)
        if instruction:
            parts.append(f"[通道指令]\n{instruction}")
        vision = (
            self.vision_context.strip()
            if isinstance(self.vision_context, str)
            and self.vision_context.strip()
            else ""
        )
        if vision:
            parts.append(f"[视觉参考]\n{vision}")
        return "\n".join(parts)

    async def _build_llm_messages(
        self,
        text: str,
        channel: str,
        session_id: str,
        user_message_id: str,
        now: datetime,
    ) -> list[dict[str, Any]]:
        recent = await self.memory_service.get_recent_messages(
            session_id,
            limit=max(1, self.max_context_messages),
        )
        memories = await self.memory_service.get_enabled_memories()
        memory_lines = self.memory_service.format_memory_context(memories)
        system_prompt = self._build_system_prompt(channel, memory_lines)
        header = self._build_user_prefix(now, channel)

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
        ]
        annotated = False
        for row in recent:
            role = row.get("role")
            if role not in _CONVERSATION_ROLES:
                continue
            content = row.get("content") or ""
            if role == "user" and row.get("id") == user_message_id:
                content = f"{header}\n{content}"
                annotated = True
            messages.append({"role": role, "content": content})
        if not annotated:
            messages.append(
                {"role": "user", "content": f"{header}\n{text}"}
            )
        return messages

    # ------------------------------------------------------------------
    # Event helpers
    # ------------------------------------------------------------------
    async def _push_avatar_state(
        self,
        mood: str,
        action: str,
        *,
        speaking: bool = False,
        idle_target: str | None = None,
    ) -> None:
        payload = {
            "mood": mood,
            "action": action,
            "speaking": speaking,
            "idle_target": idle_target,
        }
        broadcast_visual = getattr(
            self.ws_manager,
            "broadcast_visual",
            None,
        )
        if broadcast_visual is not None:
            await broadcast_visual("avatar.state", payload)
        else:
            await self.ws_manager.broadcast("avatar.state", payload)

    async def _push_tool_status(
        self,
        audit_id: str,
        tool_name: str,
        display_label: str,
        status: str,
    ) -> None:
        await self.ws_manager.broadcast(
            "tool.status",
            {
                "audit_id": audit_id,
                "tool_name": tool_name,
                "display_label": display_label,
                "status": status,
            },
        )

    async def _push_error(self, code: str, message: str) -> None:
        await self.ws_manager.broadcast(
            "error",
            {"code": code, "message": message},
        )

    # ------------------------------------------------------------------
    # Audit helpers
    # ------------------------------------------------------------------
    async def _insert_audit(
        self,
        audit_id: str,
        tool_name: str,
        plugin_id: str,
        risk_level: str,
        arguments_json: str,
        status: str,
        *,
        created_at: str | None = None,
    ) -> None:
        timestamp = created_at or self._iso_now()
        await self.db.execute(
            "INSERT INTO tool_audit_logs "
            "(id, tool_name, plugin_id, risk_level, arguments_json, status, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                audit_id,
                tool_name,
                plugin_id,
                risk_level,
                arguments_json,
                status,
                timestamp,
            ),
        )

    async def _update_audit(
        self,
        audit_id: str,
        *,
        status: str,
        result_summary: str | None = None,
        error_message: str | None = None,
        duration_ms: int | None = None,
    ) -> None:
        await self.db.execute(
            "UPDATE tool_audit_logs SET status = ?, result_summary = ?, "
            "error_message = ?, duration_ms = ? WHERE id = ?",
            (
                status,
                result_summary,
                error_message,
                duration_ms,
                audit_id,
            ),
        )

    @staticmethod
    def _duration_ms(started: float) -> int:
        return int(round((time.monotonic() - started) * 1000))

    @staticmethod
    def _json_text(value: Any, *, max_length: int | None = None) -> str:
        try:
            text = json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            )
        except (TypeError, ValueError):
            text = str(value)
        if max_length is not None and len(text) > max_length:
            text = text[: max_length - 3] + "..."
        return text

    @staticmethod
    def _parse_tool_arguments(raw: str) -> dict[str, Any] | None:
        if not raw or not raw.strip():
            return {}
        try:
            value = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
        if not isinstance(value, dict):
            return None
        return value

    def _summarize_tool_call(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
    ) -> str:
        compact = self._json_text(arguments, max_length=200)
        return f"调用工具 {tool_name}：{compact}"

    # ------------------------------------------------------------------
    # Tool execution and L3 approval
    # ------------------------------------------------------------------
    async def _execute_tool_call(
        self,
        tool_call: _ToolCallAccum,
        *,
        channel: str,
    ) -> dict[str, Any]:
        del channel
        tool_name = tool_call.name or "unknown"
        definition = self.tool_registry.get(tool_name)
        audit_id = str(uuid.uuid4())
        started = time.monotonic()

        if definition is None:
            raw_arguments = tool_call.arguments or "{}"
            await self._insert_audit(
                audit_id,
                tool_name,
                "unknown",
                "L1",
                raw_arguments,
                "failed",
            )
            await self._push_tool_status(
                audit_id,
                tool_name,
                f"正在执行 {tool_name}...",
                "failed",
            )
            return {
                "status": "error",
                "message": f"未知工具: {tool_name}",
            }

        risk = self.tool_registry.effective_risk(tool_name)
        plugin_id = definition.plugin_id
        display_label = self.tool_registry.display_label(tool_name)
        raw_arguments = tool_call.arguments or "{}"
        arguments = self._parse_tool_arguments(raw_arguments)
        if arguments is None:
            await self._insert_audit(
                audit_id,
                tool_name,
                plugin_id,
                str(risk),
                raw_arguments,
                "failed",
            )
            await self._push_tool_status(
                audit_id,
                tool_name,
                display_label,
                "failed",
            )
            return {
                "status": "error",
                "message": "工具参数必须是合法的 JSON 对象",
            }

        if risk is RiskLevel.L3:
            await self._insert_audit(
                audit_id,
                tool_name,
                plugin_id,
                str(risk),
                self._json_text(arguments),
                "pending_confirm",
            )
            loop = asyncio.get_running_loop()
            future: asyncio.Future[bool] = loop.create_future()
            self._pending_confirmations[audit_id] = future
            summary = self._summarize_tool_call(tool_name, arguments)
            try:
                await self.ws_manager.broadcast(
                    "tool.confirm_request",
                    {
                        "audit_id": audit_id,
                        "tool_name": tool_name,
                        "plugin_id": plugin_id,
                        "summary": summary,
                        "arguments": arguments,
                        "expires_in_sec": max(
                            1,
                            int(round(self.confirm_timeout_s)),
                        ),
                    },
                )
                try:
                    approved = await asyncio.wait_for(
                        future,
                        timeout=self.confirm_timeout_s,
                    )
                except TimeoutError:
                    async with self._confirm_lock:
                        await self._update_audit(
                            audit_id,
                            status="rejected",
                            error_message="approval timed out",
                            duration_ms=self._duration_ms(started),
                        )
                        self._pending_confirmations.pop(audit_id, None)
                    return dict(_REJECTED_TOOL_RESULT)
                except asyncio.CancelledError:
                    if not future.done():
                        future.cancel()
                    async with self._confirm_lock:
                        await self._update_audit(
                            audit_id,
                            status="cancelled",
                            error_message="cancelled by user",
                            duration_ms=self._duration_ms(started),
                        )
                    raise
            finally:
                async with self._confirm_lock:
                    self._pending_confirmations.pop(audit_id, None)

            if not approved:
                return dict(_REJECTED_TOOL_RESULT)
            await self._push_tool_status(
                audit_id,
                tool_name,
                display_label,
                "running",
            )
            return await self._run_tool_and_audit(
                audit_id,
                tool_name,
                arguments,
                display_label,
                started,
            )

        await self._insert_audit(
            audit_id,
            tool_name,
            plugin_id,
            str(risk),
            self._json_text(arguments),
            "approved",
        )
        await self._push_tool_status(
            audit_id,
            tool_name,
            display_label,
            "running",
        )
        return await self._run_tool_and_audit(
            audit_id,
            tool_name,
            arguments,
            display_label,
            started,
        )

    async def _run_tool_and_audit(
        self,
        audit_id: str,
        tool_name: str,
        arguments: dict[str, Any],
        display_label: str,
        started: float,
    ) -> dict[str, Any]:
        try:
            result = await self.tool_registry.call_tool(
                tool_name,
                arguments,
            )
        except asyncio.CancelledError:
            await self._update_audit(
                audit_id,
                status="cancelled",
                error_message="cancelled by user",
                duration_ms=self._duration_ms(started),
            )
            raise
        except Exception as exc:
            logger.warning(
                "Tool %s failed: %s",
                tool_name,
                exc,
            )
            await self._update_audit(
                audit_id,
                status="failed",
                error_message=str(exc),
                duration_ms=self._duration_ms(started),
            )
            await self._push_tool_status(
                audit_id,
                tool_name,
                display_label,
                "failed",
            )
            return {"status": "error", "message": str(exc)}

        await self._update_audit(
            audit_id,
            status="succeeded",
            result_summary=self._json_text(result, max_length=500),
            duration_ms=self._duration_ms(started),
        )
        await self._push_tool_status(
            audit_id,
            tool_name,
            display_label,
            "succeeded",
        )
        return result

    async def resolve_tool_confirmation(
        self,
        audit_id: str,
        approved: bool,
    ) -> str | None:
        """Approve or reject a pending L3 tool call.

        Returns ``"approved"`` / ``"rejected"`` when the audit id was pending,
        otherwise ``None`` (unknown or expired).
        """
        if not isinstance(audit_id, str) or not audit_id.strip():
            return None
        async with self._confirm_lock:
            future = self._pending_confirmations.get(audit_id)
            if future is None or future.done():
                return None
            status = "approved" if approved else "rejected"
            await self._update_audit(
                audit_id,
                status=status,
                error_message=None if approved else "rejected by user",
            )
            if not future.done():
                future.set_result(bool(approved))
            return status

    @property
    def pending_confirmation_ids(self) -> list[str]:
        return [
            audit_id
            for audit_id, future in self._pending_confirmations.items()
            if not future.done()
        ]

    # ------------------------------------------------------------------
    # LLM streaming turn
    # ------------------------------------------------------------------
    async def _stream_llm_turn(
        self,
        conversation: list[dict[str, Any]],
        *,
        tools: list[dict[str, Any]] | None,
        reply_message_id: str,
        emit_deltas: bool,
        progress: _StreamProgress | None = None,
    ) -> _LLMTurn:
        if self.llm_client is None:
            raise LLMConfigurationError("LLM 尚未配置")

        buffer = StreamTagBuffer(on_state=None)
        raw_parts: list[str] = []
        tool_acc: dict[int, dict[str, str]] = {}
        state_sent = False
        finish_reason: str | None = None
        base_clean = progress.clean_text if progress is not None else ""

        async def handle_delta(delta: Any) -> None:
            nonlocal state_sent, finish_reason
            if isinstance(delta, Mapping):
                content = delta.get("content") or ""
                tool_call_id = delta.get("tool_call_id")
                tool_name = delta.get("tool_name")
                arguments_delta = delta.get("arguments_delta")
                finish = delta.get("finish_reason")
                raw_index = delta.get("index", 0)
            else:
                content = getattr(delta, "content", "") or ""
                tool_call_id = getattr(delta, "tool_call_id", None)
                tool_name = getattr(delta, "tool_name", None)
                arguments_delta = getattr(delta, "arguments_delta", None)
                finish = getattr(delta, "finish_reason", None)
                raw_index = getattr(delta, "index", 0)

            if content:
                raw_parts.append(str(content))
                if progress is not None:
                    progress.raw_text += str(content)
                body = buffer.feed(str(content))
                if progress is not None:
                    progress.clean_text = base_clean + buffer.clean_text
                    if buffer.state_resolved:
                        progress.mood = buffer.state.mood
                        progress.action = buffer.state.action
                if (
                    buffer.state_resolved
                    and not state_sent
                    and (body or buffer.clean_text)
                ):
                    await self._push_avatar_state(
                        buffer.state.mood,
                        buffer.state.action,
                    )
                    state_sent = True
                if body and emit_deltas:
                    await self.ws_manager.broadcast(
                        "chat.delta",
                        {
                            "message_id": reply_message_id,
                            "delta": body,
                        },
                    )

            if tool_name or arguments_delta or tool_call_id:
                try:
                    index = int(raw_index) if raw_index is not None else 0
                except (TypeError, ValueError):
                    index = 0
                pending = tool_acc.get(index)
                if (
                    pending is not None
                    and tool_call_id
                    and pending["id"] != str(tool_call_id)
                    and pending["arguments"]
                ):
                    # A second complete tool call arrived without an OpenAI
                    # index; keep both calls instead of overwriting the first.
                    index = max(tool_acc) + 1
                    pending = None
                if pending is None:
                    pending = {
                        "id": f"call_{index}_{uuid.uuid4().hex[:8]}",
                        "name": "",
                        "arguments": "",
                    }
                    tool_acc[index] = pending
                if tool_call_id:
                    pending["id"] = str(tool_call_id)
                if tool_name:
                    pending["name"] = str(tool_name)
                if arguments_delta:
                    if isinstance(arguments_delta, Mapping):
                        pending["arguments"] += json.dumps(
                            arguments_delta,
                            ensure_ascii=False,
                        )
                    else:
                        pending["arguments"] += str(arguments_delta)

            if finish:
                finish_reason = str(finish)

        result = self.llm_client.stream_chat(conversation, tools)
        if inspect.isawaitable(result):
            result = await result
        try:
            if hasattr(result, "__aiter__"):
                async for delta in result:
                    await handle_delta(delta)
            else:
                for delta in result:
                    await handle_delta(delta)
        finally:
            leftover = buffer.flush()
            if progress is not None:
                progress.clean_text = base_clean + buffer.clean_text
                if buffer.state_resolved:
                    progress.mood = buffer.state.mood
                    progress.action = buffer.state.action
            if (
                buffer.state_resolved
                and not state_sent
                and (leftover or buffer.clean_text)
            ):
                await self._push_avatar_state(
                    buffer.state.mood,
                    buffer.state.action,
                )
                state_sent = True
            if leftover and emit_deltas:
                await self.ws_manager.broadcast(
                    "chat.delta",
                    {
                        "message_id": reply_message_id,
                        "delta": leftover,
                    },
                )
            close = getattr(result, "aclose", None)
            if callable(close):
                try:
                    await close()
                except Exception as exc:
                    logger.warning(
                        "Closing LLM stream failed: %s",
                        type(exc).__name__,
                    )

        tool_calls: list[_ToolCallAccum] = []
        for index in sorted(tool_acc):
            pending = tool_acc[index]
            if not pending["name"]:
                continue
            tool_calls.append(
                _ToolCallAccum(
                    index=index,
                    id=pending["id"],
                    name=pending["name"],
                    arguments=pending["arguments"] or "{}",
                )
            )
        state: TagState = buffer.state
        return _LLMTurn(
            raw_text="".join(raw_parts),
            clean_text=buffer.clean_text,
            mood=state.mood,
            action=state.action,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
        )

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------
    async def handle_user_message(
        self,
        text: str,
        channel: str,
        session_id: str = "main",
        stream: bool = True,
        *,
        enable_tts: bool = False,
        user_message_id: str | None = None,
        echo_user_message: bool | None = None,
    ) -> ChatTurnResult | None:
        """Process one user message and stream the assistant reply."""
        if self._closed:
            raise RuntimeError("orchestrator is closed")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("text must be a non-empty string")
        if not isinstance(channel, str) or not channel.strip():
            raise ValueError("channel must be a non-empty string")
        session = self._normalise_session_id(session_id)
        now = self._now()
        created_at = now.isoformat(timespec="seconds")
        user_id = user_message_id or str(uuid.uuid4())
        reply_id = str(uuid.uuid4())
        progress = _StreamProgress()
        reply_persisted = False
        done_sent = False
        tool_rounds = 0

        try:
            await self.db.execute(
                "INSERT INTO messages "
                "(id, session_id, channel, role, content, clean_text, "
                "created_at) VALUES (?, ?, ?, 'user', ?, ?, ?)",
                (
                    user_id,
                    session,
                    channel,
                    text,
                    text,
                    created_at,
                ),
            )
            if echo_user_message is None:
                echo_user_message = (
                    channel.startswith("im_") or channel == "proactive"
                )
            if echo_user_message:
                await self.ws_manager.broadcast(
                    "chat.user_echo",
                    {
                        "message_id": user_id,
                        "channel": channel,
                        "text": text,
                    },
                )

            await self._push_avatar_state("thinking", "note")
            conversation = await self._build_llm_messages(
                text,
                channel,
                session,
                user_id,
                now,
            )
            tools = self.tool_registry.openai_tools() or None

            final_turn: _LLMTurn | None = None
            last_turn: _LLMTurn | None = None
            for _ in range(self.max_tool_rounds):
                turn = await self._stream_llm_turn(
                    conversation,
                    tools=tools,
                    reply_message_id=reply_id,
                    emit_deltas=stream,
                    progress=progress,
                )
                last_turn = turn
                if not turn.tool_calls:
                    final_turn = turn
                    break

                conversation.append(
                    {
                        "role": "assistant",
                        "content": turn.raw_text or None,
                        "tool_calls": [
                            {
                                "id": call.id,
                                "type": "function",
                                "function": {
                                    "name": call.name,
                                    "arguments": call.arguments,
                                },
                            }
                            for call in turn.tool_calls
                        ],
                    }
                )
                for call in turn.tool_calls:
                    result = await self._execute_tool_call(
                        call,
                        channel=channel,
                    )
                    conversation.append(
                        {
                            "role": "tool",
                            "tool_call_id": call.id,
                            "name": call.name,
                            "content": self._json_text(result),
                        }
                    )
                tool_rounds += 1

            if final_turn is None:
                logger.warning(
                    "MAX_TOOL_ROUNDS=%d reached for session %s",
                    self.max_tool_rounds,
                    session,
                )
                if last_turn is not None and (
                    last_turn.raw_text or last_turn.clean_text
                ):
                    final_turn = last_turn
                else:
                    final_turn = _LLMTurn(
                        raw_text=_FALLBACK_RAW_TEXT,
                        clean_text=_FALLBACK_CLEAN_TEXT,
                        mood="thinking",
                        action="none",
                        tool_calls=[],
                    )
            raw_text = final_turn.raw_text
            clean_text = final_turn.clean_text
            mood = final_turn.mood
            action = final_turn.action
            if not raw_text and not clean_text:
                raw_text = _FALLBACK_RAW_TEXT
                clean_text = _FALLBACK_CLEAN_TEXT
                mood = "thinking"
                action = "none"

            assistant_created_at = self._iso_now()
            await self.db.execute(
                "INSERT INTO messages "
                "(id, session_id, channel, role, content, clean_text, mood, "
                "action, created_at) "
                "VALUES (?, ?, ?, 'assistant', ?, ?, ?, ?, ?)",
                (
                    reply_id,
                    session,
                    channel,
                    raw_text,
                    clean_text,
                    mood,
                    action,
                    assistant_created_at,
                ),
            )
            reply_persisted = True
            await self.ws_manager.broadcast(
                "chat.done",
                {
                    "message_id": reply_id,
                    "clean_text": clean_text,
                    "mood": mood,
                    "action": action,
                },
            )
            done_sent = True
            self._schedule_tts_reply(
                reply_id,
                clean_text,
                mood,
                enable_tts=enable_tts,
            )
            return ChatTurnResult(
                message_id=reply_id,
                user_message_id=user_id,
                clean_text=clean_text,
                mood=mood,
                action=action,
                raw_text=raw_text,
                tool_rounds=tool_rounds,
            )
        except asyncio.CancelledError:
            logger.info(
                "Chat generation cancelled for session %s",
                session,
            )
            await self._finalize_cancelled_turn(
                session_id=session,
                channel=channel,
                reply_id=reply_id,
                progress=progress,
                reply_persisted=reply_persisted,
                done_sent=done_sent,
            )
            raise
        except PersonaChannelError as exc:
            await self._push_error("INVALID_CHANNEL", str(exc))
            return None
        except PersonaNotLoadedError as exc:
            await self._push_error("PERSONA_NOT_LOADED", str(exc))
            return None
        except LLMConfigurationError as exc:
            await self._push_error("LLM_ERROR", str(exc))
            return None
        except LLMUnreachableError as exc:
            await self._push_error("LLM_ERROR", str(exc))
            return None
        except LLMError as exc:
            await self._push_error("LLM_ERROR", str(exc))
            return None
        except Exception as exc:
            logger.exception(
                "Unexpected orchestrator failure for session %s",
                session,
            )
            await self._push_error(
                "LLM_ERROR",
                f"处理消息时发生内部错误: {type(exc).__name__}",
            )
            return None

    async def _finalize_cancelled_turn(
        self,
        *,
        session_id: str,
        channel: str,
        reply_id: str,
        progress: _StreamProgress,
        reply_persisted: bool,
        done_sent: bool,
    ) -> None:
        if done_sent:
            return
        clean_text = progress.clean_text.strip()
        raw_text = progress.raw_text if clean_text else ""
        mood = progress.mood
        action = progress.action
        if clean_text and not reply_persisted:
            await self.db.execute(
                "INSERT INTO messages "
                "(id, session_id, channel, role, content, clean_text, mood, "
                "action, created_at) "
                "VALUES (?, ?, ?, 'assistant', ?, ?, ?, ?, ?)",
                (
                    reply_id,
                    session_id,
                    channel,
                    raw_text,
                    clean_text,
                    mood,
                    action,
                    self._iso_now(),
                ),
            )
        await self.ws_manager.broadcast(
            "chat.done",
            {
                "message_id": reply_id,
                "clean_text": clean_text,
                "mood": mood,
                "action": action,
                "cancelled": True,
            },
        )

    # ------------------------------------------------------------------
    # Background task management
    # ------------------------------------------------------------------
    def schedule_user_message(
        self,
        text: str,
        channel: str,
        session_id: str = "main",
        *,
        stream: bool = True,
        enable_tts: bool = False,
        user_message_id: str | None = None,
        echo_user_message: bool | None = None,
    ) -> asyncio.Task[ChatTurnResult | None]:
        """Schedule a turn without blocking the WebSocket receive loop."""
        if self._closed:
            raise RuntimeError("orchestrator is closed")
        session = self._normalise_session_id(session_id)
        previous = self._active_generation_tasks.get(session)
        if previous is not None and not previous.done():
            previous.cancel()
        task = asyncio.create_task(
            self.handle_user_message(
                text,
                channel,
                session,
                stream,
                enable_tts=enable_tts,
                user_message_id=user_message_id,
                echo_user_message=echo_user_message,
            ),
            name="chat-turn",
        )
        self._background_tasks.add(task)
        self._active_generation_tasks[session] = task
        task.add_done_callback(self._on_background_task_done)
        return task

    def cancel_current(self, session_id: str = "main") -> bool:
        """Request cancellation of the active generation for one session."""
        session = self._normalise_session_id(session_id)
        task = self._active_generation_tasks.get(session)
        if task is None or task.done():
            return False
        task.cancel()
        return True

    def _on_background_task_done(
        self,
        task: asyncio.Task[ChatTurnResult | None],
    ) -> None:
        self._background_tasks.discard(task)
        for session, active in list(
            self._active_generation_tasks.items()
        ):
            if active is task:
                self._active_generation_tasks.pop(session, None)
                break
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "Background chat task failed: %s",
                exc,
                exc_info=exc,
            )

    @property
    def background_task_count(self) -> int:
        return len(self._background_tasks)

    def _schedule_tts_reply(
        self,
        message_id: str,
        text: str,
        mood: str,
        *,
        enable_tts: bool,
    ) -> None:
        """Schedule voice playback after chat.done without blocking text."""
        if not enable_tts or self._tts_service is None:
            return
        if not text.strip() or self._closed:
            return
        task = asyncio.create_task(
            self._run_tts_reply(message_id, text, mood),
            name="tts-reply",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        task.add_done_callback(self._on_tts_reply_done)

    async def _run_tts_reply(
        self,
        message_id: str,
        text: str,
        mood: str,
    ) -> None:
        service = self._tts_service
        if service is None:
            return
        try:
            result = await service.synthesize(
                text,
                message_id=message_id,
                mood=mood,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - TTS must not break chat
            logger.warning(
                "TTS reply synthesis failed for %s: %s",
                message_id,
                type(exc).__name__,
            )
            return
        audio_url = getattr(result, "audio_url", None)
        if not getattr(result, "ok", False) or not audio_url:
            return
        try:
            await self.ws_manager.broadcast(
                "audio.play",
                {
                    "message_id": message_id,
                    "audio_url": audio_url,
                    "text": text,
                    "mood": mood,
                    "provider": getattr(
                        result,
                        "provider_used",
                        "unknown",
                    ),
                    "fallback_used": bool(
                        getattr(result, "fallback_used", False)
                    ),
                    "is_instant_wake": False,
                },
            )
        except Exception as exc:  # noqa: BLE001 - best-effort broadcast
            logger.warning(
                "TTS audio.play broadcast failed for %s: %s",
                message_id,
                type(exc).__name__,
            )

    @staticmethod
    def _on_tts_reply_done(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            logger.warning(
                "TTS reply task failed: %s",
                type(exc).__name__,
            )

    async def shutdown(self) -> None:
        """Reject pending confirmations and cancel background chat tasks."""
        self._closed = True
        async with self._confirm_lock:
            pending = list(self._pending_confirmations.items())
            for audit_id, future in pending:
                if future.done():
                    continue
                await self._update_audit(
                    audit_id,
                    status="rejected",
                    error_message="server shutdown",
                )
                future.set_result(False)
            self._pending_confirmations.clear()

        tasks = [
            task for task in self._background_tasks
            if not task.done()
        ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
