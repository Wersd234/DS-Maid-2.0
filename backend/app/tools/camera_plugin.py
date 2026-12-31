"""LLM-facing EZVIZ camera tools.

``camera_status`` is read-only (L1).  PTZ movement and preset navigation are
reversible local actions (L2); the orchestrator still records every invocation
in ``tool_audit_logs``.  No tool ever returns the RTSP verification code or the
bridge token.
"""

from __future__ import annotations

import base64
import io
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
    ) -> None:
        self.stream = stream_service
        self.hik = hik_controller
        self.auto_tracker = auto_tracker
        self.settings_store = settings_store
        self.llm_client = llm_client
        self.llm_client_getter = llm_client_getter
        self.vision_pipeline = vision_pipeline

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
                    "to disk and never changes the main chat model."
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
    ) -> dict[str, Any]:
        direction = str(arguments.get("direction") or "").strip().lower()
        duration_ms = arguments.get("duration_ms", 800)
        speed = arguments.get("speed", 4)
        result = await self.hik.move(
            direction,
            duration_ms=duration_ms,
            speed=speed,
        )
        return {
            **result,
            "ptz_mode": self.hik.mode,
        }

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
                            {"type": "text", "text": question},
                            {
                                "type": "image_url",
                                "image_url": {"url": data_uri},
                            },
                        ],
                    },
                ],
                model=target_model,
                max_tokens=200,
                timeout=20.0,
            )
            description = str(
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
        if not description:
            return {
                "status": "error",
                "ok": False,
                "message": "视觉模型没有返回画面描述",
            }
        vision_status: dict[str, Any] = {}
        if self.vision_pipeline is not None:
            try:
                raw_status = self.vision_pipeline.get_status()
                if isinstance(raw_status, Mapping):
                    vision_status = dict(raw_status)
            except Exception:  # noqa: BLE001 - optional night flag
                vision_status = {}
        frame_age = stream.get("last_frame_age_s")
        return {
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
