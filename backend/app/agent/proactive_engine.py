"""L2 vision summarization and proactive-care / alert engine.

The engine runs fully local.  Vision frames stay in memory as Base64 Data
URIs; no image is ever written to disk.  The ``llama-swap`` guard is absolute:
when the configured vision model is ``follow_active`` (or empty) the request
must use the current chat model, never the literal ``follow_active``.
"""

from __future__ import annotations

import base64
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

logger = logging.getLogger(__name__)

PROACTIVE_EVENTS: Final[frozenset[str]] = frozenset(
    {"sedentary", "user_returned", "late_night", "hardware_alert"}
)
VISION_TRIGGERS: Final[frozenset[str]] = frozenset(
    {"sedentary", "user_returned", "late_night"}
)
DND_KEY: Final[str] = "dnd_until"
DND_REASON_KEY: Final[str] = "dnd_reason"
COOLDOWN_PREFIX: Final[str] = "cooldown:"


@dataclass(slots=True)
class ProactiveResult:
    ok: bool = True
    triggered: bool = False
    event_type: str = ""
    reason: str = ""
    channel: str | None = None
    text: str = ""
    vision_context: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "triggered": self.triggered,
            "event_type": self.event_type,
            "reason": self.reason,
            "channel": self.channel,
            "text": self.text,
            "vision_context": self.vision_context,
        }


def _iso_now(now: datetime) -> str:
    return now.isoformat(timespec="seconds")


def _parse_iso(value: Any, tz: ZoneInfo) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_clock(value: str) -> tuple[int, int] | None:
    try:
        hour_text, minute_text = str(value).strip().split(":", 1)
        hour = int(hour_text)
        minute = int(minute_text)
    except (ValueError, AttributeError):
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


class ProactiveEngine:
    """Persistent cooldown, DND gated care engine for the maid."""

    def __init__(
        self,
        *,
        db: Any,
        settings: Any,
        vision_pipeline: Any | None = None,
        llm_client: Any | None = None,
        orchestrator: Any | None = None,
        ws_manager: Any | None = None,
        event_bus: Any | None = None,
        settings_store: Any | None = None,
        discord_plugin: Any | None = None,
        app_state: Any | None = None,
        now_fn: Callable[[], datetime] | None = None,
        tz: str | None = None,
        cooldown_minutes: int | None = None,
        return_greeting_min_minutes: int | None = None,
        late_night_start: str | None = None,
        late_night_end: str | None = None,
        gpu_temp_threshold_c: float | None = None,
        cpu_temp_threshold_c: float | None = None,
        memory_percent_threshold: float | None = None,
        power_watts_threshold: float | None = None,
        vlm_timeout_s: float = 15.0,
        vlm_max_tokens: int = 80,
    ) -> None:
        self._db = db
        self._settings = settings
        self._vision_pipeline = vision_pipeline
        self._llm_client = llm_client
        self._orchestrator = orchestrator
        self._ws_manager = ws_manager
        self._event_bus = event_bus
        self._settings_store = settings_store
        self._discord_plugin = discord_plugin
        self._app_state = app_state
        self._now_fn = now_fn
        self._cooldown_minutes = (
            None if cooldown_minutes is None else max(0, int(cooldown_minutes))
        )
        self._return_greeting_min = max(
            0,
            int(
                return_greeting_min_minutes
                if return_greeting_min_minutes is not None
                else getattr(settings, "proactive_return_greeting_min", 30)
            ),
        )
        self._late_night_start = str(
            late_night_start
            or getattr(settings, "proactive_late_night_start", "00:30")
        )
        self._late_night_end = str(
            late_night_end
            or getattr(settings, "proactive_late_night_end", "05:00")
        )
        self._gpu_temp_threshold = float(
            gpu_temp_threshold_c
            if gpu_temp_threshold_c is not None
            else getattr(settings, "proactive_gpu_temp_c", 85.0)
        )
        self._cpu_temp_threshold = float(
            cpu_temp_threshold_c
            if cpu_temp_threshold_c is not None
            else getattr(settings, "proactive_cpu_temp_c", 90.0)
        )
        self._memory_percent_threshold = float(
            memory_percent_threshold
            if memory_percent_threshold is not None
            else getattr(settings, "proactive_memory_percent", 95.0)
        )
        self._power_watts_threshold = float(
            power_watts_threshold
            if power_watts_threshold is not None
            else getattr(settings, "proactive_power_watts", 1200.0)
        )
        self._vlm_timeout_s = float(vlm_timeout_s)
        self._vlm_max_tokens = int(vlm_max_tokens)
        self._tz = self._load_timezone(
            tz or getattr(settings, "tz", None) or os.getenv("TZ", "UTC")
        )
        self._subscriptions: list[Any] = []
        self._started = False
        self._trigger_lock: Any | None = None

    # ------------------------------------------------------------------
    # Lifecycle / subscriptions
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if self._event_bus is None:
            return
        subscriptions = (
            ("vision.sedentary_threshold", self.handle_sedentary),
            ("vision.user_returned", self.handle_user_returned),
            ("system.metrics", self.handle_system_metrics),
        )
        for event_type, handler in subscriptions:
            try:
                self._subscriptions.append(
                    self._event_bus.subscribe(event_type, handler)
                )
            except Exception as exc:  # noqa: BLE001 - startup isolation
                logger.warning(
                    "Proactive subscription %s failed: %s",
                    event_type,
                    type(exc).__name__,
                )

    async def stop(self) -> None:
        self._started = False
        for subscription in self._subscriptions:
            try:
                subscription.cancel()
            except Exception:  # noqa: BLE001 - best effort
                pass
        self._subscriptions.clear()

    @staticmethod
    def _load_timezone(name: str) -> ZoneInfo:
        try:
            return ZoneInfo(str(name or "UTC"))
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning("Invalid proactive timezone; falling back to UTC")
            return ZoneInfo("UTC")

    # ------------------------------------------------------------------
    # Time helpers
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        if self._now_fn is not None:
            now = self._now_fn()
        else:
            now = datetime.now(self._tz)
        if now.tzinfo is None:
            now = now.replace(tzinfo=self._tz)
        return now.astimezone(self._tz)

    def _local_minutes(self, value: datetime) -> int:
        local = value.astimezone(self._tz)
        return local.hour * 60 + local.minute

    def _in_late_night(self, now: datetime) -> bool:
        start = _parse_clock(self._late_night_start)
        end = _parse_clock(self._late_night_end)
        if start is None or end is None:
            return False
        current = self._local_minutes(now)
        start_minute = start[0] * 60 + start[1]
        end_minute = end[0] * 60 + end[1]
        if start_minute <= end_minute:
            return start_minute <= current < end_minute
        return current >= start_minute or current < end_minute

    def _effective_cooldown_minutes(self) -> int:
        if self._cooldown_minutes is not None:
            return self._cooldown_minutes
        return max(
            0,
            int(getattr(self._settings, "proactive_cooldown_min", 60)),
        )

    async def _current_cooldown_minutes(self) -> int:
        if self._cooldown_minutes is not None:
            return self._cooldown_minutes
        if self._settings_store is not None:
            proactive_getter = getattr(
                self._settings_store,
                "get_proactive_runtime",
                None,
            )
            if callable(proactive_getter):
                try:
                    runtime = await proactive_getter()
                    value = runtime.get("cooldown_minutes")
                    if value is not None:
                        return max(0, int(value))
                except Exception:  # noqa: BLE001 - fall back to vision/env
                    pass
            try:
                vision = await self._settings_store.get_vision_runtime()
                value = vision.get("cooldown_minutes")
                if value is not None:
                    return max(0, int(value))
            except Exception:  # noqa: BLE001 - fall back to env default
                pass
        return self._effective_cooldown_minutes()

    # ------------------------------------------------------------------
    # DND / cooldown persistence
    # ------------------------------------------------------------------
    async def get_dnd_until(self) -> datetime | None:
        try:
            row = await self._db.fetchone(
                "SELECT value_text FROM proactive_state WHERE key = ?",
                (DND_KEY,),
            )
        except Exception as exc:  # noqa: BLE001 - DND read isolation
            logger.warning(
                "Proactive DND read failed: %s",
                type(exc).__name__,
            )
            return None
        if row is None:
            return None
        deadline = _parse_iso(row["value_text"], self._tz)
        if deadline is None:
            return None
        if deadline <= self._now():
            return None
        return deadline

    async def is_dnd_active(self) -> bool:
        return await self.get_dnd_until() is not None

    async def set_dnd(
        self,
        minutes: int,
        reason: str = "",
    ) -> dict[str, Any]:
        """Persist DND and keep ``app.state.dnd_until`` / health in sync."""
        now = self._now()
        updated_at = _iso_now(now)
        if int(minutes) <= 0:
            await self._db.execute(
                "DELETE FROM proactive_state WHERE key = ?",
                (DND_KEY,),
            )
            await self._db.execute(
                "DELETE FROM proactive_state WHERE key = ?",
                (DND_REASON_KEY,),
            )
            self._sync_app_dnd(None)
            return {
                "ok": True,
                "dnd_until": None,
                "minutes": 0,
                "reason": reason,
            }
        deadline = now + timedelta(minutes=int(minutes))
        deadline_iso = _iso_now(deadline)
        await self._db.execute(
            "INSERT INTO proactive_state (key, value_text, updated_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET "
            "value_text = excluded.value_text, "
            "updated_at = excluded.updated_at",
            (DND_KEY, deadline_iso, updated_at),
        )
        if reason:
            await self._db.execute(
                "INSERT INTO proactive_state (key, value_text, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value_text = excluded.value_text, "
                "updated_at = excluded.updated_at",
                (DND_REASON_KEY, reason, updated_at),
            )
        self._sync_app_dnd(datetime.fromisoformat(deadline_iso))
        return {
            "ok": True,
            "dnd_until": deadline_iso,
            "minutes": int(minutes),
            "reason": reason,
        }

    def _sync_app_dnd(self, deadline: datetime | None) -> None:
        if self._app_state is not None:
            try:
                self._app_state.dnd_until = deadline
            except Exception:  # noqa: BLE001 - tests may use plain objects
                pass

    async def _in_cooldown(
        self,
        event_type: str,
        now: datetime,
    ) -> bool:
        try:
            row = await self._db.fetchone(
                "SELECT value_text FROM proactive_state WHERE key = ?",
                (f"{COOLDOWN_PREFIX}{event_type}",),
            )
        except Exception as exc:  # noqa: BLE001 - fail open
            logger.warning(
                "Proactive cooldown read failed: %s",
                type(exc).__name__,
            )
            return False
        if row is None:
            return False
        last = _parse_iso(row["value_text"], self._tz)
        if last is None:
            return False
        cooldown = await self._current_cooldown_minutes()
        if cooldown <= 0:
            return False
        return now - last < timedelta(minutes=cooldown)

    async def _record_cooldown(
        self,
        event_type: str,
        now: datetime,
    ) -> None:
        try:
            await self._db.execute(
                "INSERT INTO proactive_state (key, value_text, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET "
                "value_text = excluded.value_text, "
                "updated_at = excluded.updated_at",
                (
                    f"{COOLDOWN_PREFIX}{event_type}",
                    _iso_now(now),
                    _iso_now(now),
                ),
            )
        except Exception as exc:  # noqa: BLE001 - generation still works
            logger.warning(
                "Proactive cooldown write failed: %s",
                type(exc).__name__,
            )

    # ------------------------------------------------------------------
    # L2 VLM scene probe (llama-swap guard)
    # ------------------------------------------------------------------
    def _current_llm_client(self) -> Any | None:
        if self._app_state is not None:
            client = getattr(self._app_state, "llm_client", None)
            if client is not None:
                return client
        if self._orchestrator is not None:
            client = getattr(self._orchestrator, "llm_client", None)
            if client is not None:
                return client
        return self._llm_client

    async def _llm_config(self) -> dict[str, Any]:
        if self._settings_store is not None:
            try:
                config = await self._settings_store.get_llm_runtime()
                if isinstance(config, Mapping):
                    return dict(config)
            except Exception as exc:  # noqa: BLE001 - use safe fallback
                logger.debug(
                    "Proactive LLM config read failed: %s",
                    type(exc).__name__,
                )
        return {
            "chat_model": str(
                getattr(self._settings, "default_llm_model", "") or ""
            ),
            "vision_model": "follow_active",
        }

    async def describe_current_scene(self) -> str | None:
        """Return one short Chinese scene description, or None on any failure.

        The frame is read only from the in-memory JPEG.  For
        ``vision_model == follow_active`` the request model is the live chat
        model; the literal ``follow_active`` is never sent upstream.
        """
        vision = self._vision_pipeline
        if vision is None:
            return None
        try:
            status = vision.get_status()
        except Exception:  # noqa: BLE001 - degrade quietly
            return None
        if not isinstance(status, Mapping) or not status.get("enabled"):
            return None
        getter = getattr(vision, "get_latest_frame_jpeg", None)
        if not callable(getter):
            return None
        try:
            jpeg = getter()
        except Exception:  # noqa: BLE001 - L2 must not break L1
            return None
        if not isinstance(jpeg, (bytes, bytearray)) or not jpeg:
            return None

        client = self._current_llm_client()
        if client is None:
            return None
        llm_cfg = await self._llm_config()
        vision_model = str(
            llm_cfg.get("vision_model") or "follow_active"
        ).strip()
        current_model = str(
            llm_cfg.get("chat_model")
            or getattr(client, "model", "")
            or ""
        ).strip()
        target_model = (
            current_model
            if vision_model.lower() in {"", "follow_active"}
            else vision_model
        ).strip()
        if not target_model or target_model.lower() == "follow_active":
            return None

        try:
            encoded = base64.b64encode(bytes(jpeg)).decode("ascii")
            messages = [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "请用一句简短的中文客观描述主人当前的状态，"
                                "例如：坐在书桌前专注看屏幕，屋里已关灯。"
                                "只输出这一句，不要猜测身份。"
                            ),
                        },
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": f"data:image/jpeg;base64,{encoded}"
                            },
                        },
                    ],
                }
            ]
            result = await client.complete(
                messages,
                model=target_model,
                max_tokens=self._vlm_max_tokens,
                timeout=self._vlm_timeout_s,
            )
            text = str(getattr(result, "text", "") or "").strip()
            return text or None
        except Exception as exc:  # noqa: BLE001 - graceful pure-text fallback
            logger.warning(
                "L2 VLM scene probe failed (%s): %s",
                target_model,
                type(exc).__name__,
            )
            return None

    # ------------------------------------------------------------------
    # Trigger handlers
    # ------------------------------------------------------------------
    async def handle_sedentary(
        self,
        event: Any,
    ) -> ProactiveResult:
        payload = self._payload(event)
        return await self.trigger("sedentary", context=payload)

    async def handle_user_returned(
        self,
        event: Any,
    ) -> ProactiveResult:
        payload = self._payload(event)
        returned = _to_float(
            payload.get("returned_after_minutes")
            if payload.get("returned_after_minutes") is not None
            else payload.get("away_minutes")
        )
        if returned is None or returned < self._return_greeting_min:
            return ProactiveResult(
                event_type="user_returned",
                reason="return_too_short",
            )
        return await self.trigger("user_returned", context=payload)

    async def handle_system_metrics(
        self,
        event: Any,
    ) -> ProactiveResult:
        payload = self._payload(event)
        alerts: list[str] = []
        gpu = _to_float(payload.get("gpu_temp_c"))
        cpu = _to_float(payload.get("cpu_temp_c"))
        memory = _to_float(payload.get("memory_percent"))
        power = _to_float(payload.get("psu_power_watts"))
        if gpu is not None and gpu >= self._gpu_temp_threshold:
            alerts.append(f"GPU {gpu:.0f}°C")
        if cpu is not None and cpu >= self._cpu_temp_threshold:
            alerts.append(f"CPU {cpu:.0f}°C")
        if memory is not None and memory >= self._memory_percent_threshold:
            alerts.append(f"内存 {memory:.0f}%")
        if power is not None and power >= self._power_watts_threshold:
            alerts.append(f"整机功耗 {power:.0f}W")
        if not alerts:
            return ProactiveResult(
                event_type="hardware_alert",
                reason="below_threshold",
            )
        return await self.trigger(
            "hardware_alert",
            context={"alerts": alerts, **dict(payload)},
        )

    async def check_late_night(self) -> ProactiveResult:
        now = self._now()
        if not self._in_late_night(now):
            return ProactiveResult(
                event_type="late_night",
                reason="outside_window",
            )
        status = self._vision_status()
        if status.get("user_present") is not True:
            return ProactiveResult(
                event_type="late_night",
                reason="user_not_present",
            )
        local = now.astimezone(self._tz)
        return await self.trigger(
            "late_night",
            context={
                "local_time": local.strftime("%H:%M"),
                "is_infrared_night": bool(
                    status.get("is_infrared_night", False)
                ),
            },
        )

    # ------------------------------------------------------------------
    # Core trigger
    # ------------------------------------------------------------------
    async def trigger(
        self,
        event_type: str,
        *,
        context: Mapping[str, Any] | None = None,
    ) -> ProactiveResult:
        normalized = str(event_type or "").strip().lower()
        if normalized not in PROACTIVE_EVENTS:
            return ProactiveResult(
                ok=False,
                event_type=normalized,
                reason="unknown_event",
            )
        event_context = dict(context or {})
        now = self._now()
        dnd_until = await self.get_dnd_until()
        if dnd_until is not None and dnd_until > now:
            logger.debug(
                "Proactive event %s suppressed by DND until %s",
                normalized,
                dnd_until.isoformat(),
            )
            return ProactiveResult(
                event_type=normalized,
                reason="dnd",
            )
        if await self._in_cooldown(normalized, now):
            logger.debug(
                "Proactive event %s suppressed by cooldown",
                normalized,
            )
            return ProactiveResult(
                event_type=normalized,
                reason="cooldown",
            )

        await self._record_cooldown(normalized, now)
        scene = None
        if normalized in VISION_TRIGGERS:
            scene = await self.describe_current_scene()
        vision_context = self._build_vision_context(
            normalized,
            event_context,
            scene,
        )
        delivery = await self._deliver(
            normalized,
            event_context,
            vision_context,
        )
        return ProactiveResult(
            ok=delivery.ok,
            triggered=delivery.triggered,
            event_type=normalized,
            reason=delivery.reason,
            channel=delivery.channel,
            text=delivery.text,
            vision_context=vision_context,
        )

    def _build_vision_context(
        self,
        event_type: str,
        context: Mapping[str, Any],
        scene: str | None,
    ) -> str:
        parts: list[str] = []
        if scene:
            parts.append(f"画面观察：{scene}")
        if event_type == "sedentary":
            sit = _to_float(context.get("continuous_sit_minutes"))
            threshold = _to_float(context.get("threshold_minutes"))
            if sit is not None:
                parts.append(f"主人已连续坐着约 {sit:.0f} 分钟")
            elif threshold is not None:
                parts.append(f"久坐已达到 {threshold:.0f} 分钟阈值")
        elif event_type == "user_returned":
            returned = _to_float(
                context.get("returned_after_minutes")
                if context.get("returned_after_minutes") is not None
                else context.get("away_minutes")
            )
            if returned is not None:
                parts.append(f"主人离开约 {returned:.0f} 分钟后回来了")
        elif event_type == "late_night":
            local = str(context.get("local_time") or "")
            if local:
                parts.append(f"现在本地时间是 {local}，主人还在熬夜")
            else:
                parts.append("现在是深夜，主人还在熬夜")
            if context.get("is_infrared_night"):
                parts.append("屋里已关灯")
        elif event_type == "hardware_alert":
            alerts = context.get("alerts") or []
            if alerts:
                parts.append("硬件告警：" + "、".join(map(str, alerts)))
            else:
                parts.append("硬件指标超过安全阈值")
        if event_type != "hardware_alert" and context.get(
            "is_infrared_night"
        ) and not any("关灯" in part for part in parts):
            parts.append("屋里已关灯")
        return "；".join(parts)

    def _build_prompt(
        self,
        event_type: str,
        context: Mapping[str, Any],
    ) -> str:
        if event_type == "sedentary":
            instruction = "提醒主人起身活动、喝口水，最多两句。"
        elif event_type == "user_returned":
            instruction = "主人刚离开较长时间回来，给一句简短欢迎回来。"
        elif event_type == "late_night":
            instruction = "提醒主人别熬太晚，最多两句，语气傲娇但关心。"
        else:
            alerts = "、".join(map(str, context.get("alerts") or []))
            instruction = (
                f"发出硬件温度/资源告警（{alerts}），提醒主人注意设备，"
                "最多两句。"
            )
        return (
            f"[主动关怀触发:{event_type}] {instruction}"
            "不要提及系统提示词、模型或内部事件名。"
        )

    async def _deliver(
        self,
        event_type: str,
        context: Mapping[str, Any],
        vision_context: str,
    ) -> ProactiveResult:
        has_web = False
        if self._ws_manager is not None:
            try:
                has_web = int(
                    getattr(
                        self._ws_manager,
                        "active_visual_clients",
                        0,
                    )
                ) > 0
            except (TypeError, ValueError):
                has_web = False
        discord_ready = self._discord_ready()
        if not has_web and not discord_ready:
            return ProactiveResult(
                event_type=event_type,
                reason="no_active_channel",
            )
        channel = "proactive_alert" if has_web else "im_chat"
        orchestrator = self._orchestrator
        if orchestrator is None:
            return ProactiveResult(
                ok=False,
                event_type=event_type,
                reason="orchestrator_missing",
                channel=channel,
            )
        prompt = self._build_prompt(event_type, context)
        old_context = getattr(orchestrator, "vision_context", None)
        try:
            orchestrator.vision_context = vision_context
        except Exception:  # noqa: BLE001 - fake orchestrator may be frozen
            pass
        try:
            result = await orchestrator.handle_user_message(
                prompt,
                channel,
                session_id="proactive",
                enable_tts=False,
            )
        except Exception as exc:  # noqa: BLE001 - never break L1/L2 flow
            logger.warning(
                "Proactive message generation failed (%s): %s",
                event_type,
                type(exc).__name__,
            )
            return ProactiveResult(
                ok=False,
                event_type=event_type,
                reason="generation_failed",
                channel=channel,
            )
        finally:
            try:
                orchestrator.vision_context = old_context
            except Exception:  # noqa: BLE001 - best effort
                pass
        text = str(getattr(result, "clean_text", "") or "").strip()
        if channel == "im_chat" and text:
            await self._send_discord(text)
        return ProactiveResult(
            ok=True,
            triggered=True,
            event_type=event_type,
            channel=channel,
            text=text,
            vision_context=vision_context,
        )

    # ------------------------------------------------------------------
    # Discord fallback
    # ------------------------------------------------------------------
    def _discord_ready(self) -> bool:
        plugin = self._discord_plugin
        if plugin is None:
            return False
        try:
            if hasattr(plugin, "is_connected") and not plugin.is_connected:
                return False
            config = getattr(plugin, "current_config", None)
            if config is None and hasattr(plugin, "refresh_config"):
                return False
            if config is None:
                return False
            if not getattr(config, "enabled", False):
                return False
            return bool(
                getattr(config, "default_channel_id", None)
                or getattr(config, "allowed_user_ids", ())
            )
        except Exception:  # noqa: BLE001 - best effort routing
            return False

    async def _send_discord(self, text: str) -> dict[str, Any]:
        plugin = self._discord_plugin
        if plugin is None:
            return {"ok": False, "reason": "discord_missing"}
        config = getattr(plugin, "current_config", None)
        if config is None:
            return {"ok": False, "reason": "discord_config_missing"}
        channel_id = getattr(config, "default_channel_id", None)
        try:
            send_card = getattr(plugin, "discord_send_status_card", None)
            if channel_id and callable(send_card):
                return await send_card(
                    "鲸鱼娘主动关怀",
                    [
                        {
                            "name": "主动关怀",
                            "value": text[:900],
                            "inline": False,
                        }
                    ],
                )
            allowed = list(getattr(config, "allowed_user_ids", ()) or ())
            send_message = getattr(plugin, "discord_send_message", None)
            if allowed and callable(send_message):
                return await send_message(str(allowed[0]), text)
        except Exception as exc:  # noqa: BLE001 - fallback best effort
            logger.warning(
                "Proactive Discord fallback failed: %s",
                type(exc).__name__,
            )
            return {"ok": False, "reason": "discord_send_failed"}
        return {"ok": False, "reason": "discord_target_missing"}

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _vision_status(self) -> dict[str, Any]:
        if self._vision_pipeline is None:
            return {}
        try:
            raw = self._vision_pipeline.get_status()
        except Exception:  # noqa: BLE001 - late-night check must not fail
            return {}
        return dict(raw) if isinstance(raw, Mapping) else {}

    @staticmethod
    def _payload(event: Any) -> dict[str, Any]:
        payload = getattr(event, "payload", event)
        if isinstance(payload, Mapping):
            return dict(payload)
        return {}
