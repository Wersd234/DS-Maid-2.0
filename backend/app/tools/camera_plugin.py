"""LLM-facing EZVIZ camera tools.

``camera_status`` is read-only (L1).  PTZ movement and preset navigation are
reversible local actions (L2); the orchestrator still records every invocation
in ``tool_audit_logs``.  No tool ever returns the RTSP verification code or the
bridge token.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
from collections.abc import Callable, Mapping
from typing import Any, Final

from app.media.auto_tracker import TRACKING_TARGETS
from app.media.ezviz_stream import EzvizStreamService
from app.media.hik_camera import HikCameraController
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

PLUGIN_ID: Final[str] = "ezviz"
DEFAULT_LOOK_QUESTION: Final[str] = (
    "请客观描述当前画面里的人、宠物、物体和环境状态"
)

_TARGET_VISIBLE_VALUES: Final[frozenset[str]] = frozenset(
    {"full", "partial", "none"}
)
_TARGET_POSITION_VALUES: Final[frozenset[str]] = frozenset(
    {
        "center",
        "top",
        "bottom",
        "left",
        "right",
        "top_left",
        "top_right",
        "bottom_left",
        "bottom_right",
        "unknown",
    }
)
_OFFSET_LEVEL_VALUES: Final[frozenset[str]] = frozenset(
    {"none", "slight", "medium", "large"}
)
_POSITION_DIRECTIONS: Final[dict[str, str]] = {
    "top": "up",
    "bottom": "down",
    "left": "left",
    "right": "right",
    "top_left": "up_left",
    "top_right": "up_right",
    "bottom_left": "down_left",
    "bottom_right": "down_right",
}
_OFFSET_MOVES: Final[dict[str, tuple[int, int]]] = {
    "slight": (350, 3),
    "medium": (650, 4),
    "large": (1100, 5),
}
_PTZ_SETTLE_BUFFER_S: Final[float] = 0.6
_FRAME_REFRESH_TIMEOUT_S: Final[float] = 0.8
_FRAME_REFRESH_POLL_S: Final[float] = 0.1
_async_sleep = asyncio.sleep

_STATUS_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}

_PTZ_MOVE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "direction": {
            "type": "string",
            "enum": [
                "up",
                "down",
                "left",
                "right",
                "up_left",
                "up_right",
                "down_left",
                "down_right",
            ],
            "description": "PTZ direction.",
        },
        "duration_ms": {
            "type": "integer",
            "minimum": 100,
            "maximum": 3000,
            "default": 800,
            "description": "Movement duration in milliseconds.",
        },
        "speed": {
            "type": "integer",
            "minimum": 1,
            "maximum": 7,
            "default": 4,
            "description": "PTZ speed level (1 slow, 7 fast).",
        },
    },
    "required": ["direction"],
    "additionalProperties": False,
}

_GOTO_PRESET_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "preset_index": {
            "type": "integer",
            "minimum": 1,
            "maximum": 256,
            "description": "Preset point number (1-256).",
        },
    },
    "required": ["preset_index"],
    "additionalProperties": False,
}

_START_TRACKING_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "target": {
            "type": "string",
            "enum": ["person", "dog", "face", "color"],
            "default": "person",
            "description": "追踪目标：人 / 狗 / 人脸 / 颜色物体。",
        },
        "home_preset": {
            "type": "integer",
            "minimum": 1,
            "maximum": 256,
            "default": 1,
            "description": "丢目标巡航超时后回守护位的预置点编号。",
        },
        "color": {
            "type": "string",
            "enum": [
                "red",
                "orange",
                "yellow",
                "green",
                "cyan",
                "blue",
                "purple",
            ],
            "default": "red",
            "description": "target=color 时追踪的颜色。",
        },
    },
    "additionalProperties": False,
}

_STOP_TRACKING_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "return_home": {
            "type": "boolean",
            "default": False,
            "description": "停止后是否回到守护预置点。",
        },
    },
    "additionalProperties": False,
}

_CAMERA_LOOK_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "question": {
            "type": "string",
            "maxLength": 500,
            "default": DEFAULT_LOOK_QUESTION,
            "description": "关于当前画面的观察问题。",
        },
        "target": {
            "type": "string",
            "maxLength": 100,
            "default": "",
            "description": (
                "可选：要寻找并居中的目标（如桌面、水杯、狗狗、床）。"
                "传入后会返回目标可见性、九宫格位置、偏移等级和 suggested_move。"
            ),
        },
    },
    "additionalProperties": False,
}


class CameraPlugin:
    """Expose EZVIZ status and PTZ controls to the orchestrator."""

    PLUGIN_ID = PLUGIN_ID

    def __init__(
        self,
        stream_service: EzvizStreamService,
        hik_controller: HikCameraController,
        auto_tracker: Any | None = None,
        *,
        settings_store: Any | None = None,
        llm_client: Any | None = None,
        llm_client_getter: Callable[[], Any] | None = None,
        vision_pipeline: Any | None = None,
        settle_delay_s: float | None = None,
    ) -> None:
        self.stream = stream_service
        self.hik = hik_controller
        self.auto_tracker = auto_tracker
        self.settings_store = settings_store
        self.llm_client = llm_client
        self.llm_client_getter = llm_client_getter
        self.vision_pipeline = vision_pipeline
        self.settle_delay_s = (
            None
            if settle_delay_s is None
            else max(0.0, float(settle_delay_s))
        )

    def register(
        self,
        registry: ToolRegistry,
        *,
        enabled: bool = True,
    ) -> None:
        registry.register_tool(
            ToolDefinition(
                name="camera_status",
                plugin_id=PLUGIN_ID,
                description=(
                    "Read the EZVIZ RTSP stream state (connected, fps, latest "
                    "frame age) and the current PTZ transport mode."
                ),
                parameters_schema=_STATUS_SCHEMA,
                default_risk=RiskLevel.L1,
                handler=self.camera_status,
                display_label="正在查看摄像头状态…",
            ),
            enabled=enabled,
        )
        registry.register_tool(
            ToolDefinition(
                name="camera_ptz_move",
                plugin_id=PLUGIN_ID,
                description=(
                    "Move the EZVIZ PTZ camera in one direction for a bounded "
                    "duration. The controller sends STOP automatically."
                ),
                parameters_schema=_PTZ_MOVE_SCHEMA,
                default_risk=RiskLevel.L2,
                handler=self.camera_ptz_move,
                display_label="正在转动摄像头…",
            ),
            enabled=enabled,
        )
        registry.register_tool(
            ToolDefinition(
                name="camera_goto_preset",
                plugin_id=PLUGIN_ID,
                description="Move the EZVIZ camera to a stored preset point.",
                parameters_schema=_GOTO_PRESET_SCHEMA,
                default_risk=RiskLevel.L2,
                handler=self.camera_goto_preset,
                display_label="正在切换摄像头预置点…",
            ),
            enabled=enabled,
        )
        registry.register_tool(
            ToolDefinition(
                name="camera_set_preset",
                plugin_id=PLUGIN_ID,
                description=(
                    "Store the current EZVIZ camera view as a preset point."
                ),
                parameters_schema=_GOTO_PRESET_SCHEMA,
                default_risk=RiskLevel.L2,
                handler=self.camera_set_preset,
                display_label="正在保存摄像头预置点…",
            ),
            enabled=enabled,
        )
        registry.register_tool(
            ToolDefinition(
                name="camera_start_tracking",
                plugin_id=PLUGIN_ID,
                description=(
                    "Start silky CPU auto PTZ tracking of a person, dog, face "
                    "or color object. The tracker stops safely on loss, "
                    "switch, stale stream and shutdown."
                ),
                parameters_schema=_START_TRACKING_SCHEMA,
                default_risk=RiskLevel.L2,
                handler=self.camera_start_tracking,
                display_label="正在启动自动云台追踪…",
            ),
            enabled=enabled,
        )
        registry.register_tool(
            ToolDefinition(
                name="camera_stop_tracking",
                plugin_id=PLUGIN_ID,
                description=(
                    "Stop auto PTZ tracking immediately, send STOP to the "
                    "camera and optionally return to the home preset."
                ),
                parameters_schema=_STOP_TRACKING_SCHEMA,
                default_risk=RiskLevel.L2,
                handler=self.camera_stop_tracking,
                display_label="正在停止自动云台追踪…",
            ),
            enabled=enabled,
        )
        registry.register_tool(
            ToolDefinition(
                name="camera_look",
                plugin_id=PLUGIN_ID,
                description=(
                    "Look at the newest in-memory EZVIZ frame with a single "
                    "CPU-safe vision request. Read-only; never writes images "
                    "to disk and never changes the main chat model. With "
                    "target set, also returns spatial target visibility and "
                    "a suggested PTZ move to center it."
                ),
                parameters_schema=_CAMERA_LOOK_SCHEMA,
                default_risk=RiskLevel.L1,
                handler=self.camera_look,
                display_label="正在看看摄像头画面…",
            ),
            enabled=enabled,
        )

    async def camera_status(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        del arguments
        try:
            stream = self.stream.get_status()
        except Exception:  # noqa: BLE001 - status must stay read-only
            stream = {}
        try:
            ptz = self.hik.status()
        except Exception:  # noqa: BLE001 - degrade to rtsp_only
            ptz = {"mode": "rtsp_only", "available": False}
        return {
            "enabled": bool(stream.get("enabled", False)),
            "connected": bool(stream.get("connected", False)),
            "fps": stream.get("fps", 0.0),
            "last_frame_age_s": stream.get("last_frame_age_s"),
            "last_frame_ts": stream.get("last_frame_ts"),
            "ptz_mode": ptz.get("mode", "rtsp_only"),
            "ptz_available": bool(ptz.get("available", False)),
            "rtsp_url": stream.get("rtsp_url"),
            "tracking": self._tracking_status(),
        }

    def _tracking_status(self) -> dict[str, Any]:
        tracker = self.auto_tracker
        if tracker is None:
            return {
                "active": False,
                "target": "",
                "phase": "IDLE_LOST",
                "last_speed": 0,
                "model_ready": False,
            }
        try:
            status = tracker.get_status()
        except Exception:  # noqa: BLE001 - status must stay read-only
            status = {}
        return {
            "active": bool(status.get("active", False)),
            "target": str(status.get("target", "")),
            "phase": str(status.get("phase", "IDLE_LOST")),
            "last_speed": int(status.get("last_speed", 0) or 0),
            "model_ready": bool(status.get("model_ready", False)),
        }

    async def camera_ptz_move(
        self,
        arguments: dict[str, Any],
        *,
        settle_delay_s: float | None = None,
    ) -> dict[str, Any]:
        direction = str(arguments.get("direction") or "").strip().lower()
        duration_ms = arguments.get("duration_ms", 800)
        speed = arguments.get("speed", 4)
        before_ts = self._current_frame_ts()
        result = await self.hik.move(
            direction,
            duration_ms=duration_ms,
            speed=speed,
        )
        payload = {
            **result,
            "ptz_mode": self.hik.mode,
        }
        if result.get("status") == "ok":
            try:
                effective_duration_ms = int(
                    result.get("duration_ms", duration_ms)
                )
            except (TypeError, ValueError):
                effective_duration_ms = 800
            wait_s, refreshed = await self._wait_for_ptz_settle(
                effective_duration_ms,
                before_ts=before_ts,
                settle_delay_s=settle_delay_s,
            )
            payload["settle_wait_s"] = round(wait_s, 3)
            payload["frame_refreshed"] = refreshed
        return payload

    def _current_frame_ts(self) -> Any | None:
        try:
            status = self.stream.get_status()
        except Exception:  # noqa: BLE001 - settle wait is best effort
            return None
        if not isinstance(status, Mapping):
            return None
        return status.get("last_frame_ts")

    def _frame_refreshed(self, before_ts: Any | None) -> bool:
        if before_ts is None:
            return False
        current_ts = self._current_frame_ts()
        return current_ts is not None and current_ts != before_ts

    async def _wait_for_ptz_settle(
        self,
        duration_ms: int,
        *,
        before_ts: Any | None,
        settle_delay_s: float | None,
    ) -> tuple[float, bool]:
        """Wait non-blockingly until the PTZ move and fresh frame settle."""
        override = (
            settle_delay_s if settle_delay_s is not None else self.settle_delay_s
        )
        delay_s = (
            max(0.0, float(override))
            if override is not None
            else max(0.0, duration_ms / 1000.0) + _PTZ_SETTLE_BUFFER_S
        )
        if delay_s <= 0.0:
            return 0.0, False
        await _async_sleep(delay_s)
        waited_s = delay_s
        if before_ts is None:
            return waited_s, False
        if self._frame_refreshed(before_ts):
            return waited_s, True
        refresh_deadline = waited_s + _FRAME_REFRESH_TIMEOUT_S
        while waited_s < refresh_deadline:
            step_s = min(_FRAME_REFRESH_POLL_S, refresh_deadline - waited_s)
            await _async_sleep(step_s)
            waited_s += step_s
            if self._frame_refreshed(before_ts):
                return waited_s, True
        return waited_s, False

    async def camera_set_preset(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            preset_index = int(arguments.get("preset_index", 0))
        except (TypeError, ValueError):
            preset_index = 0
        result = await self.hik.set_preset(preset_index)
        return {
            **result,
            "ptz_mode": self.hik.mode,
        }

    async def camera_goto_preset(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            preset_index = int(arguments.get("preset_index", 0))
        except (TypeError, ValueError):
            preset_index = 0
        result = await self.hik.goto_preset(preset_index)
        return {
            **result,
            "ptz_mode": self.hik.mode,
        }

    async def camera_start_tracking(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        tracker = self.auto_tracker
        if tracker is None:
            return {
                "ok": False,
                "status": "error",
                "message": "自动追踪引擎尚未初始化",
            }
        target = str(arguments.get("target") or "person").strip().lower()
        if target not in TRACKING_TARGETS:
            target = "person"
        try:
            home_preset = int(arguments.get("home_preset", 1))
        except (TypeError, ValueError):
            home_preset = 1
        color = str(arguments.get("color") or "red").strip().lower()
        result = await tracker.start(
            target,
            home_preset=home_preset,
            color=color,
        )
        return {
            **result,
            "status": "ok" if result.get("ok") else "error",
            "ptz_mode": self.hik.mode,
        }

    async def camera_stop_tracking(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        tracker = self.auto_tracker
        if tracker is None:
            return {
                "ok": False,
                "status": "error",
                "message": "自动追踪引擎尚未初始化",
            }
        return_home = bool(arguments.get("return_home", False))
        result = await tracker.stop(return_home=return_home)
        return {
            **result,
            "status": "ok" if result.get("ok") else "error",
            "ptz_mode": self.hik.mode,
        }

    async def camera_look(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        question = str(
            arguments.get("question") or DEFAULT_LOOK_QUESTION
        ).strip() or DEFAULT_LOOK_QUESTION
        target = str(arguments.get("target") or "").strip()[:100]
        try:
            stream = self.stream.get_status()
        except Exception:  # noqa: BLE001 - status must stay read-only
            stream = {}
        enabled = bool(
            getattr(self.stream, "is_enabled", stream.get("enabled", False))
        )
        connected = bool(
            getattr(
                self.stream,
                "is_connected",
                stream.get("connected", False),
            )
        )
        if not enabled or not connected:
            return {
                "status": "error",
                "ok": False,
                "message": "当前未获取到摄像头画面（萤石未启用或断流）",
            }
        try:
            jpeg = self.stream.get_latest_jpeg()
        except Exception:  # noqa: BLE001 - stream errors are non-fatal
            jpeg = None
        if not jpeg:
            return {
                "status": "error",
                "ok": False,
                "message": "当前未获取到摄像头画面（暂无最新帧）",
            }
        try:
            data_uri, width, height = _jpeg_data_uri(jpeg)
        except Exception as exc:  # noqa: BLE001 - bad frame is non-fatal
            return {
                "status": "error",
                "ok": False,
                "message": f"当前摄像头帧无法编码（{type(exc).__name__}）",
            }
        client = (
            self.llm_client_getter()
            if self.llm_client_getter is not None
            else self.llm_client
        )
        if client is None:
            return {
                "status": "error",
                "ok": False,
                "message": "当前未配置可用的视觉语言模型",
            }
        try:
            llm_config = (
                await self.settings_store.get_llm_runtime()
                if self.settings_store is not None
                else {}
            )
        except Exception:  # noqa: BLE001 - fall back to client model
            llm_config = {}
        if not isinstance(llm_config, Mapping):
            llm_config = {}
        vision_model = str(
            llm_config.get("vision_model") or "follow_active"
        ).strip()
        current_model = str(
            llm_config.get("chat_model")
            or getattr(client, "model", "")
            or ""
        ).strip()
        target_model = (
            current_model
            if vision_model.lower() in {"", "follow_active"}
            else vision_model
        ).strip()
        if not target_model or target_model.lower() == "follow_active":
            return {
                "status": "error",
                "ok": False,
                "message": "当前聊天模型未配置，无法看图",
            }
        prompt = (
            _build_target_prompt(question, target)
            if target
            else question
        )
        try:
            result = await client.complete(
                [
                    {
                        "role": "system",
                        "content": (
                            "你是客观的画面观察助手。只描述画面中可见的人、"
                            "宠物、物体和环境，不猜测身份、不编造画面外的内容。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {
                                "type": "image_url",
                                "image_url": {"url": data_uri},
                            },
                        ],
                    },
                ],
                model=target_model,
                max_tokens=300 if target else 200,
                timeout=20.0,
            )
            raw_text = str(
                getattr(result, "text", "") or ""
            ).strip()
        except Exception as exc:  # noqa: BLE001 - VLM failure is readable
            return {
                "status": "error",
                "ok": False,
                "message": (
                    "当前画面识别失败"
                    f"（{type(exc).__name__}），可能是当前模型不支持视觉"
                    "或请求超时"
                ),
            }
        if not raw_text:
            return {
                "status": "error",
                "ok": False,
                "message": "视觉模型没有返回画面描述",
            }
        description = raw_text
        target_info: dict[str, Any] = {
            "target": target,
            "suggested_move": None,
        }
        if target:
            parsed = _parse_target_analysis(raw_text)
            if parsed is None:
                target_info.update(
                    {
                        "target_visible": None,
                        "target_position": None,
                        "offset_level": None,
                        "target_parse_degraded": True,
                    }
                )
            else:
                description = parsed["description"]
                target_info.update(
                    {
                        "target_visible": parsed["target_visible"],
                        "target_position": parsed["target_position"],
                        "offset_level": parsed["offset_level"],
                        "suggested_move": _suggested_move(
                            parsed["target_visible"],
                            parsed["target_position"],
                            parsed["offset_level"],
                        ),
                        "target_parse_degraded": False,
                    }
                )
        vision_status: dict[str, Any] = {}
        if self.vision_pipeline is not None:
            try:
                raw_status = self.vision_pipeline.get_status()
                if isinstance(raw_status, Mapping):
                    vision_status = dict(raw_status)
            except Exception:  # noqa: BLE001 - optional night flag
                vision_status = {}
        frame_age = stream.get("last_frame_age_s")
        payload = {
            "status": "ok",
            "ok": True,
            "description": description,
            "text": description,
            "is_infrared_night": bool(
                vision_status.get("is_infrared_night", False)
            ),
            "frame_age_s": frame_age,
            "model": target_model,
            "image_width": width,
            "image_height": height,
        }
        payload.update(target_info)
        return payload


def _build_target_prompt(question: str, target: str) -> str:
    return (
        f"{question}\n\n"
        f"请只观察目标「{target}」，并且只输出一个简洁的 JSON 对象，"
        "不要输出 Markdown 代码块或任何额外解释。格式：\n"
        '{"description": "客观画面描述", '
        '"target_visible": "full|partial|none", '
        '"target_position": "center|top|bottom|left|right|top_left|'
        'top_right|bottom_left|bottom_right|unknown", '
        '"offset_level": "none|slight|medium|large"}\n'
        "target_visible: full=目标已在画面中央清晰看全；"
        "partial=只露出一角或位于边缘，需要转动居中；"
        "none=当前视野完全没看到目标。"
        "target_position 为目标在当前画面中的九宫格位置；"
        "offset_level 为目标偏离画面中心的程度，"
        "目标居中或完整看清时填 none。"
    )


def _strip_code_fence(text: str) -> str:
    stripped = text.strip()
    if not stripped.startswith("```"):
        return stripped
    newline = stripped.find("\n")
    if newline == -1:
        return stripped
    body = stripped[newline + 1 :]
    if body.rstrip().endswith("```"):
        body = body.rstrip()[:-3]
    return body.strip()


def _load_json_object(raw_text: str) -> dict[str, Any] | None:
    text = raw_text.strip()
    if not text:
        return None
    candidates = [_strip_code_fence(text)]
    if candidates[0] != text:
        candidates.append(text)
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            payload = json.loads(candidate)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            return payload
    return None


def _parse_target_analysis(raw_text: str) -> dict[str, str] | None:
    payload = _load_json_object(raw_text)
    if payload is None:
        return None
    description = payload.get("description")
    if not isinstance(description, str) or not description.strip():
        return None
    target_visible = str(
        payload.get("target_visible") or ""
    ).strip().lower()
    if target_visible not in _TARGET_VISIBLE_VALUES:
        return None
    target_position = str(
        payload.get("target_position") or "unknown"
    ).strip().lower()
    if target_position not in _TARGET_POSITION_VALUES:
        target_position = "unknown"
    offset_level = str(
        payload.get("offset_level") or "none"
    ).strip().lower()
    if offset_level not in _OFFSET_LEVEL_VALUES:
        offset_level = "none"
    return {
        "description": description.strip(),
        "target_visible": target_visible,
        "target_position": target_position,
        "offset_level": offset_level,
    }


def _suggested_move(
    target_visible: str,
    target_position: str,
    offset_level: str,
) -> dict[str, Any] | None:
    if target_visible in {"full", "none"}:
        return None
    direction = _POSITION_DIRECTIONS.get(target_position)
    if direction is None:
        return None
    move = _OFFSET_MOVES.get(offset_level)
    if move is None:
        return None
    duration_ms, speed = move
    return {
        "direction": direction,
        "duration_ms": duration_ms,
        "speed": speed,
    }


def _jpeg_data_uri(jpeg: bytes) -> tuple[str, int, int]:
    """Resize a >1280px JPEG in memory with Pillow and return a Data URI."""
    from PIL import Image

    with Image.open(io.BytesIO(jpeg)) as image:
        width, height = image.size
        if width > 1280:
            target_height = max(1, int(round(height * 1280 / width)))
            image = image.resize(
                (1280, target_height),
                Image.Resampling.LANCZOS,
            )
        if image.mode != "RGB":
            image = image.convert("RGB")
        width, height = image.size
        buffer = io.BytesIO()
        image.save(buffer, format="JPEG", quality=85)
        payload = buffer.getvalue()
    encoded = base64.b64encode(payload).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}", width, height
