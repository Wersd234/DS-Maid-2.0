"""LLM-facing EZVIZ camera tools.

``camera_status`` is read-only (L1).  PTZ movement and preset navigation are
reversible local actions (L2); the orchestrator still records every invocation
in ``tool_audit_logs``.  No tool ever returns the RTSP verification code or the
bridge token.
"""

from __future__ import annotations

from typing import Any, Final

from app.media.ezviz_stream import EzvizStreamService
from app.media.hik_camera import HikCameraController
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

PLUGIN_ID: Final[str] = "ezviz"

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


class CameraPlugin:
    """Expose EZVIZ status and PTZ controls to the orchestrator."""

    PLUGIN_ID = PLUGIN_ID

    def __init__(
        self,
        stream_service: EzvizStreamService,
        hik_controller: HikCameraController,
    ) -> None:
        self.stream = stream_service
        self.hik = hik_controller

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
