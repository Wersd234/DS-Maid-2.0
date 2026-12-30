"""Discord Bot inbound channel and outbound tools for the maid agent.

The bot token is decrypted from :class:`SettingsStore` on demand.  It is never
written to logs or returned in error messages.  Inbound messages are accepted
only from the configured whitelist; everyone else is ignored silently before
any database write, LLM call or Discord reply happens.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

import httpx

from app.core.crypto import decrypt_sensitive_config
from app.core.settings_store import SettingsStore
from app.core.ws_manager import WSManager
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

logger = logging.getLogger(__name__)

PLUGIN_ID: Final[str] = "discord"
DISCORD_API_ME: Final[str] = "https://discord.com/api/v10/users/@me"
DISCORD_HTTP_TIMEOUT_S: Final[float] = 10.0
CLIENT_CLOSE_TIMEOUT_S: Final[float] = 5.0
MESSAGE_LIMIT: Final[int] = 2000
MAX_HISTORY_LIMIT: Final[int] = 30
DEFAULT_HISTORY_LIMIT: Final[int] = 10
DEFAULT_EMBED_COLOR: Final[int] = 0xD4AF6A
_AVATAR_TAG_PATTERN = re.compile(
    r"\[(?:mood|action):[^\]]*\]",
    re.IGNORECASE,
)


class DiscordError(RuntimeError):
    """Safe Discord plugin error without token material."""


@dataclass(frozen=True, slots=True)
class DiscordBotConfig:
    """Decrypted Discord plugin configuration."""

    bot_token: str = field(default="", repr=False)
    allowed_user_ids: tuple[str, ...] = ()
    default_channel_id: str | None = None
    contact_aliases: dict[str, str] = field(default_factory=dict)
    enabled: bool = True

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        enabled: bool = True,
    ) -> DiscordBotConfig:
        raw_token = raw.get("bot_token")
        token = raw_token.strip() if isinstance(raw_token, str) else ""

        allowed: list[str] = []
        raw_ids = raw.get("allowed_user_ids")
        if isinstance(raw_ids, (list, tuple, set)):
            for item in raw_ids:
                if isinstance(item, (str, int)) and not isinstance(
                    item, bool
                ):
                    text = str(item).strip()
                    if text:
                        allowed.append(text)

        raw_channel = raw.get("default_channel_id")
        default_channel: str | None = None
        if isinstance(raw_channel, (str, int)) and not isinstance(
            raw_channel, bool
        ):
            text = str(raw_channel).strip()
            if text:
                default_channel = text

        aliases: dict[str, str] = {}
        raw_aliases = raw.get("contact_aliases")
        if isinstance(raw_aliases, Mapping):
            for alias_value, target_value in raw_aliases.items():
                if not isinstance(alias_value, str):
                    continue
                if not isinstance(target_value, (str, int)) or isinstance(
                    target_value, bool
                ):
                    continue
                alias = alias_value.strip()
                target = str(target_value).strip()
                if alias and target:
                    aliases[alias] = target

        return cls(
            bot_token=token,
            allowed_user_ids=tuple(allowed),
            default_channel_id=default_channel,
            contact_aliases=aliases,
            enabled=enabled,
        )

    @property
    def configured(self) -> bool:
        return bool(self.bot_token.strip())


def _coerce_config(
    value: DiscordBotConfig | Mapping[str, Any] | None,
) -> DiscordBotConfig | None:
    if value is None:
        return None
    if isinstance(value, DiscordBotConfig):
        return value
    if isinstance(value, Mapping):
        enabled_value = value.get("enabled")
        return DiscordBotConfig.from_mapping(
            value,
            enabled=True if enabled_value is None else bool(enabled_value),
        )
    raise TypeError("config must be a DiscordBotConfig or a mapping")


def strip_avatar_tags(text: str) -> str:
    """Remove ``[mood:...]`` / ``[action:...]`` tags from Discord content."""
    if not isinstance(text, str):
        return ""
    return _AVATAR_TAG_PATTERN.sub("", text).strip()


def split_discord_message(
    text: str,
    limit: int = MESSAGE_LIMIT,
) -> list[str]:
    """Split text safely into Discord-sized chunks."""
    safe_limit = max(1, min(int(limit), MESSAGE_LIMIT))
    remaining = text.strip()
    if not remaining:
        return []
    chunks: list[str] = []
    while len(remaining) > safe_limit:
        cut = remaining.rfind("\n", 0, safe_limit)
        if cut <= 0:
            cut = remaining.rfind(" ", 0, safe_limit)
        if cut <= 0:
            cut = safe_limit
        chunk = remaining[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def _tool_error(code: str, message: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": {"code": code, "message": message},
    }


def _coerce_snowflake(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit():
            parsed = int(text)
            return parsed if parsed > 0 else None
    return None


def _parse_color(value: Any) -> int:
    if isinstance(value, bool):
        return DEFAULT_EMBED_COLOR
    if isinstance(value, int):
        return value & 0xFFFFFF
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("#"):
            text = text[1:]
        elif text.lower().startswith("0x"):
            text = text[2:]
        try:
            return int(text, 16) & 0xFFFFFF
        except ValueError:
            return DEFAULT_EMBED_COLOR
    return DEFAULT_EMBED_COLOR


def _normalise_embed_fields(
    raw_fields: Any,
) -> tuple[list[dict[str, Any]], str | None]:
    if not isinstance(raw_fields, list):
        return [], "fields 必须是数组。"
    if len(raw_fields) > 25:
        return [], "fields 最多支持 25 个字段。"
    fields: list[dict[str, Any]] = []
    for index, item in enumerate(raw_fields):
        if not isinstance(item, Mapping):
            return [], f"fields[{index}] 必须是对象。"
        name = item.get("name")
        value = item.get("value")
        if not isinstance(name, str) or not name.strip():
            return [], f"fields[{index}].name 不能为空。"
        if not isinstance(value, str) or not value.strip():
            return [], f"fields[{index}].value 不能为空。"
        fields.append(
            {
                "name": name.strip(),
                "value": value.strip(),
                "inline": bool(item.get("inline", False)),
            }
        )
    return fields, None


def _handler_parameters(handler: Any) -> set[str]:
    try:
        signature = inspect.signature(handler)
    except (TypeError, ValueError):
        return set()
    names = set(signature.parameters)
    if any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in signature.parameters.values()
    ):
        names.add("*")
    return names


def _message_to_dict(message: Any) -> dict[str, Any]:
    author = getattr(message, "author", None)
    created_at = getattr(message, "created_at", None)
    if isinstance(created_at, datetime):
        created_iso = created_at.isoformat()
    elif created_at is None:
        created_iso = None
    else:
        created_iso = str(created_at)
    return {
        "id": str(getattr(message, "id", "") or ""),
        "author_id": str(getattr(author, "id", "") or ""),
        "author_name": str(
            getattr(author, "display_name", None)
            or getattr(author, "name", None)
            or ""
        ),
        "content": str(getattr(message, "content", None) or ""),
        "created_at": created_iso,
        "is_bot": bool(getattr(author, "bot", False)),
    }


def _default_client_factory(config: DiscordBotConfig) -> Any:
    del config
    try:
        import discord
    except ImportError as exc:  # pragma: no cover - depends on installation
        raise DiscordError("discord.py 未安装。") from exc
    intents = discord.Intents.default()
    intents.message_content = True
    return discord.Client(intents=intents)


class DiscordPlugin:
    """Discord bidirectional channel plus outbound agent tools."""

    PLUGIN_ID = PLUGIN_ID

    def __init__(
        self,
        settings_store: SettingsStore | None = None,
        ws_manager: WSManager | None = None,
        orchestrator: Any | None = None,
        *,
        config: DiscordBotConfig | Mapping[str, Any] | None = None,
        client_factory: Callable[[DiscordBotConfig], Any] | None = None,
        http_client_factory: Callable[..., Any] | None = None,
        message_limit: int = MESSAGE_LIMIT,
    ) -> None:
        self._settings_store = settings_store
        self._ws_manager = ws_manager
        self._orchestrator = orchestrator
        self._client_factory = client_factory or _default_client_factory
        self._http_client_factory = http_client_factory
        self._message_limit = max(1, min(int(message_limit), MESSAGE_LIMIT))
        self._explicit_config = _coerce_config(config)
        self._config: DiscordBotConfig | None = self._explicit_config
        self._client: Any | None = None
        self._task: asyncio.Task[Any] | None = None
        self._connected = False
        self._lifecycle_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Configuration and lifecycle
    # ------------------------------------------------------------------
    @property
    def current_config(self) -> DiscordBotConfig | None:
        return self._config

    @property
    def is_enabled(self) -> bool:
        return bool(self._config is not None and self._config.enabled)

    @property
    def is_connected(self) -> bool:
        client = self._client
        if client is None:
            return False
        is_ready = getattr(client, "is_ready", None)
        if callable(is_ready):
            try:
                return bool(is_ready())
            except Exception:
                pass
        return self._connected

    def set_orchestrator(self, orchestrator: Any | None) -> None:
        self._orchestrator = orchestrator

    def set_ws_manager(self, ws_manager: WSManager | None) -> None:
        self._ws_manager = ws_manager

    async def refresh_config(self) -> DiscordBotConfig | None:
        if self._explicit_config is not None:
            self._config = self._explicit_config
            return self._config
        if self._settings_store is None:
            return self._config
        try:
            record = await self._settings_store.get_plugin_raw(PLUGIN_ID)
        except Exception as exc:
            logger.warning(
                "Discord 配置读取失败：%s",
                type(exc).__name__,
            )
            return self._config
        if not isinstance(record, Mapping):
            self._config = None
            return None
        raw_config = record.get("config")
        if not isinstance(raw_config, Mapping):
            raw_config = {}
        try:
            decrypted = decrypt_sensitive_config(
                raw_config,
                self._settings_store.cipher,
            )
        except Exception as exc:
            logger.warning(
                "Discord 配置解密失败：%s",
                type(exc).__name__,
            )
            self._config = None
            return None
        self._config = DiscordBotConfig.from_mapping(
            decrypted,
            enabled=bool(record.get("enabled")),
        )
        return self._config

    async def start(self) -> None:
        async with self._lifecycle_lock:
            if (
                self._task is not None
                and not self._task.done()
            ):
                return
            if self._client is not None or self._task is not None:
                await self._stop_locked()
            await self._start_locked()

    async def reload(self) -> None:
        async with self._lifecycle_lock:
            await self._stop_locked()
            await self._start_locked()

    async def stop(self) -> None:
        async with self._lifecycle_lock:
            await self._stop_locked()

    async def _start_locked(self) -> None:
        config = await self.refresh_config()
        if (
            config is None
            or not config.enabled
            or not config.configured
        ):
            return
        try:
            client = self._client_factory(config)
        except Exception as exc:
            logger.warning(
                "Discord 客户端创建失败：%s",
                type(exc).__name__,
            )
            return
        self._register_events(client)
        self._client = client
        self._connected = False
        try:
            start_result = client.start(config.bot_token)
            if not inspect.isawaitable(start_result):
                logger.warning(
                    "Discord 客户端 start() 未返回可等待对象。"
                )
                self._client = None
                return
            self._task = asyncio.create_task(
                start_result,
                name="discord-bot",
            )
            self._task.add_done_callback(self._on_task_done)
        except Exception as exc:
            logger.warning(
                "Discord Bot 启动失败：%s",
                type(exc).__name__,
            )
            self._client = None
            self._task = None

    async def _stop_locked(self) -> None:
        client = self._client
        task = self._task
        self._client = None
        self._task = None
        self._connected = False
        if client is not None:
            close = getattr(client, "close", None)
            if callable(close):
                try:
                    close_result = close()
                    if inspect.isawaitable(close_result):
                        await asyncio.wait_for(
                            close_result,
                            timeout=CLIENT_CLOSE_TIMEOUT_S,
                        )
                except Exception as exc:
                    logger.warning(
                        "Discord 客户端关闭失败：%s",
                        type(exc).__name__,
                    )
        if task is not None:
            if not task.done():
                task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning(
                    "Discord Bot 任务停止异常：%s",
                    type(exc).__name__,
                )

    def _register_events(self, client: Any) -> None:
        event = getattr(client, "event", None)
        if callable(event):
            for handler in (self.on_ready, self.on_message):
                try:
                    event(handler)
                except Exception as exc:
                    logger.warning(
                        "Discord 事件注册失败：%s",
                        type(exc).__name__,
                    )
            return
        try:
            client.on_ready = self.on_ready
            client.on_message = self.on_message
        except Exception as exc:
            logger.warning(
                "Discord 事件注册失败：%s",
                type(exc).__name__,
            )

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        if task is self._task:
            self._connected = False
        if task.cancelled():
            return
        try:
            exception = task.exception()
        except asyncio.CancelledError:
            return
        if exception is not None:
            logger.warning(
                "Discord Bot 任务异常退出：%s",
                type(exception).__name__,
            )

    async def on_ready(self) -> None:
        self._connected = True
        user = getattr(self._client, "user", None)
        logger.info(
            "Discord Bot connected as %s",
            getattr(user, "name", "unknown"),
        )

    # ------------------------------------------------------------------
    # Inbound message handling
    # ------------------------------------------------------------------
    async def on_message(self, message: Any) -> None:
        try:
            await self.handle_message(message)
        except Exception as exc:
            logger.warning(
                "Discord message handler failed: %s",
                type(exc).__name__,
            )

    async def handle_message(self, message: Any) -> dict[str, Any]:
        config = await self.refresh_config()
        if config is None or not config.enabled:
            return {"status": "ignored", "reason": "disabled"}
        if not config.configured:
            return {"status": "ignored", "reason": "unconfigured"}
        author = getattr(message, "author", None)
        if author is None:
            return {"status": "ignored", "reason": "no_author"}
        if bool(getattr(author, "bot", False)):
            return {"status": "ignored", "reason": "bot_author"}
        client = self._client
        client_user = (
            getattr(client, "user", None)
            if client is not None
            else None
        )
        bot_id = getattr(client_user, "id", None)
        author_id = getattr(author, "id", None)
        if (
            bot_id is not None
            and author_id is not None
            and str(author_id) == str(bot_id)
        ):
            return {"status": "ignored", "reason": "self"}
        if not self._is_whitelisted(config, author_id):
            return {"status": "ignored", "reason": "not_whitelisted"}
        if not self._is_dm_or_mentioned(message, bot_id):
            return {"status": "ignored", "reason": "not_dm_or_mentioned"}
        text = self._extract_text(message, bot_id)
        if not text:
            return {"status": "ignored", "reason": "empty"}

        orchestrator = self._orchestrator
        handler = (
            getattr(orchestrator, "handle_user_message", None)
            if orchestrator is not None
            else None
        )
        if not callable(handler):
            return {
                "status": "error",
                "reason": "orchestrator_unavailable",
            }

        message_id = str(uuid.uuid4())
        if self._ws_manager is not None:
            try:
                await self._ws_manager.broadcast(
                    "chat.user_echo",
                    {
                        "message_id": message_id,
                        "channel": "im_discord",
                        "text": text,
                    },
                )
            except Exception as exc:
                logger.warning(
                    "Discord user echo broadcast failed: %s",
                    type(exc).__name__,
                )

        params = _handler_parameters(handler)
        kwargs: dict[str, Any] = {
            "channel": "im_discord",
            "session_id": "main",
            "stream": False,
        }
        if "*" in params or "echo_user_message" in params:
            kwargs["echo_user_message"] = False
        if "*" in params or "user_message_id" in params:
            kwargs["user_message_id"] = message_id
        try:
            result = await handler(text, **kwargs)
        except Exception as exc:
            logger.warning(
                "Discord orchestrator call failed: %s",
                type(exc).__name__,
            )
            return {
                "status": "error",
                "reason": "orchestrator_failed",
            }
        if result is None:
            return {"status": "error", "reason": "empty_result"}

        clean_text = getattr(result, "clean_text", None)
        raw_text = getattr(result, "raw_text", None)
        reply = strip_avatar_tags(clean_text or raw_text or "")
        if not reply:
            reply = "嗯，这次先这样吧。"
        chunks = split_discord_message(reply, self._message_limit)
        channel = getattr(message, "channel", None)
        if channel is None:
            return {"status": "error", "reason": "no_channel"}
        sent = 0
        for chunk in chunks:
            try:
                await channel.send(chunk)
                sent += 1
            except Exception as exc:
                logger.warning(
                    "Discord reply send failed: %s",
                    type(exc).__name__,
                )
                return {
                    "status": "error",
                    "reason": "send_failed",
                    "sent": sent,
                }
        return {
            "status": "ok",
            "sent": sent,
            "chunks": len(chunks),
            "text": reply,
        }

    @staticmethod
    def _is_whitelisted(
        config: DiscordBotConfig,
        author_id: Any,
    ) -> bool:
        if author_id is None:
            return False
        allowed = {
            str(item) for item in config.allowed_user_ids
        }
        return bool(allowed) and str(author_id) in allowed

    @staticmethod
    def _is_dm_or_mentioned(
        message: Any,
        bot_id: Any,
    ) -> bool:
        if getattr(message, "guild", None) is None:
            return True
        if bot_id is None:
            return False
        mentions = getattr(message, "mentions", None) or []
        return any(
            str(getattr(mention, "id", "")) == str(bot_id)
            for mention in mentions
        )

    @staticmethod
    def _extract_text(message: Any, bot_id: Any) -> str:
        content = getattr(message, "content", "")
        if not isinstance(content, str):
            return ""
        text = content
        if bot_id is not None:
            text = re.sub(
                rf"<@!?{re.escape(str(bot_id))}>",
                "",
                text,
            )
        return text.strip()

    # ------------------------------------------------------------------
    # Outbound tool implementations
    # ------------------------------------------------------------------
    async def _active_context(
        self,
    ) -> tuple[DiscordBotConfig | None, Any | None]:
        config = await self.refresh_config()
        if config is None or not config.enabled:
            return None, None
        if self._client is None:
            return config, None
        return config, self._client

    def _resolve_target(
        self,
        config: DiscordBotConfig,
        target_alias_or_id: Any,
    ) -> tuple[str | None, str | None]:
        text = (
            target_alias_or_id.strip()
            if isinstance(target_alias_or_id, str)
            else str(target_alias_or_id or "").strip()
        )
        if not text:
            return None, None
        if text in config.contact_aliases:
            return text, config.contact_aliases[text]
        lowered = text.casefold()
        for alias, target in config.contact_aliases.items():
            if alias.casefold() == lowered:
                return alias, target
        return None, text

    @staticmethod
    async def _resolve_user(
        client: Any,
        user_id: int,
    ) -> Any | None:
        get_user = getattr(client, "get_user", None)
        if callable(get_user):
            try:
                user = get_user(user_id)
            except Exception:
                user = None
            if user is not None:
                return user
        fetch_user = getattr(client, "fetch_user", None)
        if callable(fetch_user):
            try:
                result = fetch_user(user_id)
                if inspect.isawaitable(result):
                    result = await result
                return result
            except Exception as exc:
                logger.warning(
                    "Discord fetch_user failed: %s",
                    type(exc).__name__,
                )
        return None

    @staticmethod
    async def _resolve_channel(
        client: Any,
        channel_id: int,
    ) -> Any | None:
        get_channel = getattr(client, "get_channel", None)
        if callable(get_channel):
            try:
                channel = get_channel(channel_id)
            except Exception:
                channel = None
            if channel is not None:
                return channel
        fetch_channel = getattr(client, "fetch_channel", None)
        if callable(fetch_channel):
            try:
                result = fetch_channel(channel_id)
                if inspect.isawaitable(result):
                    result = await result
                return result
            except Exception as exc:
                logger.warning(
                    "Discord fetch_channel failed: %s",
                    type(exc).__name__,
                )
        return None

    @staticmethod
    def _build_embed(
        title: str,
        fields: list[dict[str, Any]],
        color: int,
    ) -> Any | None:
        try:
            import discord
        except ImportError:
            logger.warning(
                "discord.py 未安装，无法构建 Discord Embed。"
            )
            return None
        embed = discord.Embed(title=title, color=color)
        for field_item in fields:
            embed.add_field(
                name=field_item["name"],
                value=field_item["value"],
                inline=field_item["inline"],
            )
        return embed

    async def discord_send_message(
        self,
        target_alias_or_id: str,
        content: str,
    ) -> dict[str, Any]:
        config, client = await self._active_context()
        if config is None:
            return _tool_error(
                "DISCORD_DISABLED",
                "Discord 插件未启用。",
            )
        if client is None:
            return _tool_error(
                "DISCORD_NOT_CONNECTED",
                "Discord Bot 尚未连接。",
            )
        text = content.strip() if isinstance(content, str) else ""
        if not text:
            return _tool_error(
                "EMPTY_CONTENT",
                "消息内容不能为空。",
            )
        alias, target = self._resolve_target(
            config,
            target_alias_or_id,
        )
        if target is None:
            return _tool_error(
                "INVALID_TARGET",
                "目标必须是联系人别名或 Discord 用户 ID。",
            )
        target_id = _coerce_snowflake(target)
        if target_id is None:
            return _tool_error(
                "INVALID_TARGET",
                "目标必须是联系人别名或 Discord 用户 ID。",
            )
        user = await self._resolve_user(client, target_id)
        if user is None:
            return _tool_error(
                "USER_NOT_FOUND",
                f"未找到 Discord 用户 {target_id}。",
            )
        chunks = split_discord_message(text, self._message_limit)
        sent = 0
        for chunk in chunks:
            try:
                await user.send(chunk)
                sent += 1
            except Exception as exc:
                logger.warning(
                    "Discord outbound send failed: %s",
                    type(exc).__name__,
                )
                return _tool_error(
                    "DISCORD_SEND_FAILED",
                    "发送 Discord 消息失败。",
                )
        return {
            "status": "ok",
            "target_id": str(target_id),
            "alias": alias,
            "sent": sent,
            "chunks": len(chunks),
        }

    async def discord_send_status_card(
        self,
        title: str,
        fields: Any,
        channel_id: Any = None,
        color: Any = None,
    ) -> dict[str, Any]:
        config, client = await self._active_context()
        if config is None:
            return _tool_error(
                "DISCORD_DISABLED",
                "Discord 插件未启用。",
            )
        if client is None:
            return _tool_error(
                "DISCORD_NOT_CONNECTED",
                "Discord Bot 尚未连接。",
            )
        clean_title = title.strip() if isinstance(title, str) else ""
        if not clean_title:
            return _tool_error(
                "EMPTY_TITLE",
                "卡片标题不能为空。",
            )
        normalised_fields, field_error = _normalise_embed_fields(
            fields
        )
        if field_error is not None:
            return _tool_error("INVALID_FIELDS", field_error)
        raw_channel = (
            channel_id
            if channel_id is not None
            else config.default_channel_id
        )
        resolved_channel = _coerce_snowflake(raw_channel)
        if resolved_channel is None:
            return _tool_error(
                "CHANNEL_REQUIRED",
                "未提供 channel_id，且未配置默认频道。",
            )
        channel = await self._resolve_channel(
            client,
            resolved_channel,
        )
        if channel is None:
            return _tool_error(
                "CHANNEL_NOT_FOUND",
                f"未找到 Discord 频道 {resolved_channel}。",
            )
        embed = self._build_embed(
            clean_title,
            normalised_fields,
            _parse_color(color),
        )
        if embed is None:
            return _tool_error(
                "DISCORD_UNAVAILABLE",
                "Discord Embed 构建失败。",
            )
        try:
            await channel.send(embed=embed)
        except Exception as exc:
            logger.warning(
                "Discord status card send failed: %s",
                type(exc).__name__,
            )
            return _tool_error(
                "DISCORD_SEND_FAILED",
                "发送 Discord 状态卡片失败。",
            )
        return {
            "status": "ok",
            "channel_id": str(resolved_channel),
            "title": clean_title,
            "fields": len(normalised_fields),
        }

    async def discord_read_recent_messages(
        self,
        channel_id: Any = None,
        limit: Any = DEFAULT_HISTORY_LIMIT,
    ) -> dict[str, Any]:
        config, client = await self._active_context()
        if config is None:
            return _tool_error(
                "DISCORD_DISABLED",
                "Discord 插件未启用。",
            )
        if client is None:
            return _tool_error(
                "DISCORD_NOT_CONNECTED",
                "Discord Bot 尚未连接。",
            )
        raw_channel = (
            channel_id
            if channel_id is not None
            else config.default_channel_id
        )
        resolved_channel = _coerce_snowflake(raw_channel)
        if resolved_channel is None:
            return _tool_error(
                "CHANNEL_REQUIRED",
                "未提供 channel_id，且未配置默认频道。",
            )
        try:
            limit_value = int(limit)
        except (TypeError, ValueError):
            limit_value = DEFAULT_HISTORY_LIMIT
        limit_value = max(1, min(limit_value, MAX_HISTORY_LIMIT))
        channel = await self._resolve_channel(
            client,
            resolved_channel,
        )
        if channel is None:
            return _tool_error(
                "CHANNEL_NOT_FOUND",
                f"未找到 Discord 频道 {resolved_channel}。",
            )
        history_method = getattr(channel, "history", None)
        if not callable(history_method):
            return _tool_error(
                "DISCORD_UNAVAILABLE",
                "Discord 频道不支持历史消息读取。",
            )
        try:
            history = history_method(limit=limit_value)
            if inspect.isawaitable(history):
                history = await history
            messages: list[dict[str, Any]] = []
            if hasattr(history, "__aiter__"):
                async for message in history:
                    messages.append(_message_to_dict(message))
            else:
                for message in history:
                    messages.append(_message_to_dict(message))
        except Exception as exc:
            logger.warning(
                "Discord history read failed: %s",
                type(exc).__name__,
            )
            return _tool_error(
                "DISCORD_HISTORY_FAILED",
                "读取 Discord 历史消息失败。",
            )
        return {
            "status": "ok",
            "channel_id": str(resolved_channel),
            "filter": {"limit": limit_value},
            "count": len(messages),
            "messages": messages,
        }

    # ------------------------------------------------------------------
    # Token validation
    # ------------------------------------------------------------------
    async def test_connection(self) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            config = await self.refresh_config()
        except Exception as exc:
            logger.warning(
                "Discord 配置读取失败：%s",
                type(exc).__name__,
            )
            config = None
        if config is None or not config.configured:
            return {
                "ok": False,
                "latency_ms": None,
                "summary": (
                    "Discord Bot Token 尚未配置，请先在插件设置中保存。"
                ),
            }
        headers = {
            "Authorization": f"Bot {config.bot_token}",
            "Accept": "application/json",
        }
        factory = self._http_client_factory or httpx.AsyncClient
        try:
            async with factory(
                timeout=DISCORD_HTTP_TIMEOUT_S,
                follow_redirects=False,
            ) as client:
                response = await client.get(
                    DISCORD_API_ME,
                    headers=headers,
                )
        except Exception as exc:
            latency = round(
                (time.perf_counter() - started) * 1000
            )
            logger.warning(
                "Discord API probe failed: %s",
                type(exc).__name__,
            )
            return {
                "ok": False,
                "latency_ms": latency,
                "summary": (
                    "无法连接 Discord API，请检查网络与 Bot Token。"
                ),
            }
        latency = round((time.perf_counter() - started) * 1000)
        if response.status_code == 401:
            return {
                "ok": False,
                "latency_ms": latency,
                "summary": "Discord Token 无效（HTTP 401）。",
            }
        if response.status_code < 200 or response.status_code >= 400:
            return {
                "ok": False,
                "latency_ms": latency,
                "summary": (
                    f"Discord Token 校验失败"
                    f"（HTTP {response.status_code}）。"
                ),
            }
        try:
            payload = response.json()
        except Exception:
            payload = None
        username = None
        if isinstance(payload, Mapping):
            raw_username = payload.get("username")
            if isinstance(raw_username, str):
                username = raw_username.strip() or None
        summary = (
            f"连接成功，Bot 用户名：{username}"
            if username
            else "连接成功"
        )
        return {
            "ok": True,
            "latency_ms": latency,
            "summary": summary,
        }

    # ------------------------------------------------------------------
    # Registry integration
    # ------------------------------------------------------------------
    def tool_definitions(self) -> list[ToolDefinition]:
        async def send_message(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.discord_send_message(
                str(arguments["target_alias_or_id"]),
                str(arguments["content"]),
            )

        async def send_status_card(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.discord_send_status_card(
                str(arguments["title"]),
                arguments.get("fields"),
                arguments.get("channel_id"),
                arguments.get("color"),
            )

        async def read_recent_messages(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.discord_read_recent_messages(
                arguments.get("channel_id"),
                arguments.get("limit", DEFAULT_HISTORY_LIMIT),
            )

        return [
            ToolDefinition(
                name="discord_send_message",
                plugin_id=PLUGIN_ID,
                description=(
                    "向联系人别名或 Discord 用户 ID 发送私聊消息。"
                    "属于 L3 外发操作，必须经过用户二次确认。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "target_alias_or_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "联系人别名或 Discord 用户 ID。"
                            ),
                        },
                        "content": {
                            "type": "string",
                            "minLength": 1,
                            "description": "要发送的消息文本。",
                        },
                    },
                    "required": [
                        "target_alias_or_id",
                        "content",
                    ],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L3,
                handler=send_message,
                display_label="正在给 Discord 联系人发送消息...",
            ),
            ToolDefinition(
                name="discord_send_status_card",
                plugin_id=PLUGIN_ID,
                description=(
                    "向 Discord 频道发送 Embed 状态卡片；未传 channel_id"
                    " 时使用默认频道。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "minLength": 1,
                            "description": "卡片标题。",
                        },
                        "fields": {
                            "type": "array",
                            "minItems": 1,
                            "maxItems": 25,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "value": {"type": "string"},
                                    "inline": {"type": "boolean"},
                                },
                                "required": ["name", "value"],
                                "additionalProperties": False,
                            },
                            "description": "Embed 字段列表。",
                        },
                        "channel_id": {
                            "type": "string",
                            "description": (
                                "可选目标频道 ID，省略时使用默认频道。"
                            ),
                        },
                        "color": {
                            "type": ["integer", "string"],
                            "description": (
                                "可选颜色值，默认暖金色 0xD4AF6A。"
                            ),
                        },
                    },
                    "required": ["title", "fields"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L2,
                handler=send_status_card,
                display_label="正在发送 Discord 状态卡片...",
            ),
            ToolDefinition(
                name="discord_read_recent_messages",
                plugin_id=PLUGIN_ID,
                description=(
                    "读取 Discord 频道最近的消息，limit 最大 30。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "channel_id": {
                            "type": "string",
                            "description": (
                                "可选目标频道 ID，省略时使用默认频道。"
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_HISTORY_LIMIT,
                            "default": DEFAULT_HISTORY_LIMIT,
                            "description": "读取条数，默认 10，最大 30。",
                        },
                    },
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L1,
                handler=read_recent_messages,
                display_label="正在读取 Discord 最近消息...",
            ),
        ]

    def register(
        self,
        registry: ToolRegistry,
        *,
        enabled: bool = True,
    ) -> list[ToolDefinition]:
        definitions = self.tool_definitions()
        for definition in definitions:
            registry.register(definition, enabled=enabled)
        return definitions


def register_discord_plugin(
    registry: ToolRegistry,
    **kwargs: Any,
) -> DiscordPlugin:
    """Create and register the Discord plugin."""
    plugin = DiscordPlugin(**kwargs)
    plugin.register(registry)
    return plugin
