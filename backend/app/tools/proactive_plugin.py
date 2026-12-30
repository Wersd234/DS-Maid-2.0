"""L2 DND tool: let the user say "don't disturb me for two hours"."""

from __future__ import annotations

from typing import Any, Final

from app.agent.proactive_engine import ProactiveEngine
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

PLUGIN_ID: Final[str] = "proactive"


class ProactivePlugin:
    """Expose ``proactive_set_dnd`` to the chat orchestrator."""

    PLUGIN_ID = PLUGIN_ID

    def __init__(self, engine: ProactiveEngine) -> None:
        self._engine = engine

    def register(
        self,
        registry: ToolRegistry,
        *,
        enabled: bool = True,
    ) -> None:
        async def set_dnd(arguments: dict[str, Any]) -> dict[str, Any]:
            minutes = int(arguments.get("minutes", 0))
            reason = str(arguments.get("reason") or "")
            return await self._engine.set_dnd(minutes, reason)

        registry.register_tool(
            ToolDefinition(
                name="proactive_set_dnd",
                plugin_id=PLUGIN_ID,
                description=(
                    "设置或解除主动关怀勿扰时段。用户说“两小时别管我”等时"
                    "自动调用；minutes=0 提前解除。属于 L2 可逆操作。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "minutes": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": 10080,
                            "description": "勿扰分钟数；0 表示立即解除。",
                        },
                        "reason": {
                            "type": "string",
                            "maxLength": 200,
                            "description": "可选：勿扰原因，仅用于记录。",
                        },
                    },
                    "required": ["minutes"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L2,
                display_label="设置/解除主动关怀勿扰",
                handler=set_dnd,
            ),
            enabled=enabled,
        )
