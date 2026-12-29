"""L1 avatar appearance tool for the Live2D maid.

The tool only changes visual presentation. It is safe to execute automatically
and keeps the latest appearance snapshot in memory so a newly connected client
can receive it after ``client.hello``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Final

from app.core.ws_manager import WSManager
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

PLUGIN_ID: Final[str] = "avatar"
TOOL_NAME: Final[str] = "avatar_set_appearance"

ACCESSORY_NAMES: Final[tuple[str, ...]] = (
    "黑框眼镜",
    "单片眼镜",
    "尾巴",
    "裙子切换",
    "胸口衣服",
    "脱鞋",
    "钢盆",
    "前倾",
)
GLASSES: Final[frozenset[str]] = frozenset({"黑框眼镜", "单片眼镜"})
BODY_TYPES: Final[tuple[str, ...]] = ("默认体型", "体型1", "体型2")
EXPRESSIONS: Final[tuple[str, ...]] = (
    "屑屑眼",
    "黑脸",
    "加载",
    "爱心眼",
    "> <",
    "脸红",
    "流泪",
    "流冷汗",
    "圈圈眼",
    "兔牙",
)
MOTIONS: Final[tuple[str, ...]] = (
    "举手",
    "竖手指",
    "狗尾草",
    "脱袖",
    "待机",
)

APPEARANCE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "accessories": {
            "type": "object",
            "description": (
                "穿搭/配件开关。尾巴为 true=显示、false=隐藏；"
                "黑框眼镜与单片眼镜互斥；前倾为 true/false。"
            ),
            "properties": {
                name: {"type": "boolean"}
                for name in ACCESSORY_NAMES
            },
            "additionalProperties": False,
        },
        "body_type": {
            "type": "string",
            "enum": list(BODY_TYPES),
            "description": "体型三选一：默认体型 / 体型1 / 体型2。",
        },
        "expression": {
            "type": "string",
            "enum": list(EXPRESSIONS),
            "description": "要切换的表情。",
        },
        "motion": {
            "type": "string",
            "enum": list(MOTIONS),
            "description": "要播放的动作；“待机”恢复待机动作。",
        },
        "reset_expression": {
            "type": "boolean",
            "description": "为 true 时清除当前特殊表情并恢复自然表情。",
        },
    },
    "additionalProperties": False,
}


class AvatarPlugin:
    """In-memory avatar appearance state and L1 tool registration."""

    PLUGIN_ID = PLUGIN_ID

    def __init__(self, ws_manager: WSManager) -> None:
        self._ws_manager = ws_manager
        self._accessories: dict[str, bool] = {}
        self._body_type: str | None = None
        self._expression: str | None = None
        self._motion: str | None = None

    def register(self, registry: ToolRegistry) -> None:
        registry.register_tool(
            ToolDefinition(
                name=TOOL_NAME,
                plugin_id=PLUGIN_ID,
                description=(
                    "调整 Live2D 鲸鱼娘的外观：戴/摘眼镜、显示/隐藏尾巴、"
                    "切换体型、表情与动作。用户要求换装、露尾巴、做表情或"
                    "动作时应直接调用；也可在合适氛围下自主使用。"
                ),
                parameters_schema=APPEARANCE_SCHEMA,
                default_risk=RiskLevel.L1,
                handler=self.handle,
                display_label="正在调整鲸鱼娘外观…",
            ),
            enabled=True,
        )

    def snapshot(self) -> dict[str, Any]:
        """Return the current explicit appearance snapshot."""
        return {
            "accessories": dict(self._accessories),
            "body_type": self._body_type,
            "expression": self._expression,
            "motion": self._motion,
            "reset_expression": False,
        }

    def has_custom_state(self) -> bool:
        return bool(
            self._accessories
            or self._body_type is not None
            or self._expression is not None
            or self._motion is not None
        )

    def _apply_accessories(
        self,
        incoming: Mapping[str, Any],
    ) -> None:
        for name, raw_enabled in incoming.items():
            if name not in ACCESSORY_NAMES:
                continue
            enabled = bool(raw_enabled)
            if name in GLASSES and enabled:
                for other in GLASSES:
                    if (
                        other != name
                        and self._accessories.get(other) is True
                    ):
                        self._accessories[other] = False
            self._accessories[name] = enabled

    async def handle(
        self,
        arguments: Mapping[str, Any],
    ) -> dict[str, Any]:
        accessories = arguments.get("accessories")
        if isinstance(accessories, Mapping):
            self._apply_accessories(accessories)

        body_type = arguments.get("body_type")
        if body_type is not None:
            self._body_type = str(body_type)

        reset_expression = bool(
            arguments.get("reset_expression", False)
        )
        expression = arguments.get("expression")
        if reset_expression:
            self._expression = None
        elif expression is not None:
            self._expression = str(expression)

        motion = arguments.get("motion")
        if motion is not None:
            self._motion = str(motion)

        payload = {
            "accessories": dict(self._accessories),
            "body_type": self._body_type,
            "expression": self._expression,
            "motion": self._motion,
            "reset_expression": reset_expression,
        }
        sent = await self._ws_manager.broadcast(
            "avatar.appearance",
            payload,
        )
        return {
            "ok": True,
            "appearance": payload,
            "broadcast": sent,
        }
