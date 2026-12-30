"""Built-in long-term memory tools for the agent.

The three tools let the maid manage memories autonomously:

* ``memory_save`` (L2) - persist a preference, habit, fact or schedule note.
* ``memory_search`` (L1) - keyword-search enabled memories.
* ``memory_forget`` (L2) - delete an exact memory id or disable keyword matches.
"""

from __future__ import annotations

import logging
from typing import Any, Final

from app.agent.memory_service import (
    DEFAULT_IMPORTANCE,
    MEMORY_CATEGORIES,
    MemoryService,
)
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

logger = logging.getLogger(__name__)

PLUGIN_ID: Final[str] = "memory"

_SAVE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "category": {
            "type": "string",
            "enum": list(MEMORY_CATEGORIES),
            "description": (
                "Memory category: preference, habit, fact or schedule_note."
            ),
        },
        "content": {
            "type": "string",
            "minLength": 1,
            "description": "The durable fact or preference to remember.",
        },
        "importance": {
            "type": "integer",
            "minimum": 1,
            "maximum": 5,
            "default": DEFAULT_IMPORTANCE,
            "description": "Importance from 1 (low) to 5 (high).",
        },
    },
    "required": ["category", "content"],
    "additionalProperties": False,
}

_SEARCH_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "query": {
            "type": "string",
            "minLength": 1,
            "description": "Keyword to search in memory content or category.",
        },
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": 50,
            "default": 10,
            "description": "Maximum number of memories to return.",
        },
    },
    "required": ["query"],
    "additionalProperties": False,
}

_FORGET_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "memory_id_or_keyword": {
            "type": "string",
            "minLength": 1,
            "description": (
                "An exact memory id to delete, or a keyword whose matching "
                "memories should be disabled."
            ),
        },
    },
    "required": ["memory_id_or_keyword"],
    "additionalProperties": False,
}


class MemoryPlugin:
    """Expose long-term memory operations as agent tools."""

    PLUGIN_ID = PLUGIN_ID

    def __init__(
        self,
        memory_service: MemoryService,
        *,
        source_channel: str = "agent",
    ) -> None:
        self.memory_service = memory_service
        self.source_channel = source_channel

    def tool_definitions(self) -> list[ToolDefinition]:
        async def save(arguments: dict[str, Any]) -> dict[str, Any]:
            memory = await self.memory_service.save_memory(
                category=arguments["category"],
                content=arguments["content"],
                importance=arguments.get("importance", DEFAULT_IMPORTANCE),
                source_channel=self.source_channel,
            )
            return {"status": "saved", "memory": memory}

        async def search(arguments: dict[str, Any]) -> dict[str, Any]:
            memories = await self.memory_service.search_memories(
                arguments["query"],
                limit=arguments.get("limit", 10),
            )
            return {
                "status": "ok",
                "query": arguments["query"],
                "count": len(memories),
                "memories": memories,
            }

        async def forget(arguments: dict[str, Any]) -> dict[str, Any]:
            result = await self.memory_service.forget_memory(
                arguments["memory_id_or_keyword"]
            )
            return result

        return [
            ToolDefinition(
                name="memory_save",
                plugin_id=PLUGIN_ID,
                description=(
                    "保存一条长期记忆。适用于主人明确表达的偏好、习惯、"
                    "重要事实或日程备注。"
                ),
                parameters_schema=_SAVE_SCHEMA,
                default_risk=RiskLevel.L2,
                handler=save,
                display_label="正在记住这件事...",
            ),
            ToolDefinition(
                name="memory_search",
                plugin_id=PLUGIN_ID,
                description=(
                    "按关键词搜索已启用的长期记忆，用于回忆主人以前说过的话。"
                ),
                parameters_schema=_SEARCH_SCHEMA,
                default_risk=RiskLevel.L1,
                handler=search,
                display_label="正在翻看长期记忆...",
            ),
            ToolDefinition(
                name="memory_forget",
                plugin_id=PLUGIN_ID,
                description=(
                    "忘记一条记忆：传入精确 memory_id 会删除该条记忆；"
                    "传入关键词则会禁用所有匹配的记忆。"
                ),
                parameters_schema=_FORGET_SCHEMA,
                default_risk=RiskLevel.L2,
                handler=forget,
                display_label="正在遗忘这条记忆...",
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


def register_memory_plugin(
    registry: ToolRegistry,
    memory_service: MemoryService,
    *,
    source_channel: str = "agent",
) -> MemoryPlugin:
    """Create and register the built-in memory plugin."""
    plugin = MemoryPlugin(memory_service, source_channel=source_channel)
    plugin.register(registry)
    return plugin
