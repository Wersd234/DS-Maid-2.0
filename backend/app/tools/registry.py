"""Tool registry with risk levels and OpenAI function-calling schemas.

Risk levels follow ``docs/02_BACKEND_SPEC.md`` section 5.1:

* ``L1`` - read-only, executed automatically.
* ``L2`` - reversible write, executed automatically unless overridden.
* ``L3`` - outward-facing / destructive / sensitive, requires confirmation.

The registry is intentionally independent of FastAPI and the database so it can
be exercised directly by tests and reused by later plugin tasks.
"""

from __future__ import annotations

import copy
import inspect
import logging
import re
from collections.abc import Awaitable, Callable, Mapping
from enum import StrEnum
from typing import Any, Final

from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

TOOL_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-zA-Z0-9_-]+$")


class RiskLevel(StrEnum):
    """Risk level attached to a tool definition."""

    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class ToolRegistryError(RuntimeError):
    """Base class for registry failures."""


class ToolNotFoundError(ToolRegistryError, KeyError):
    """Raised when a tool name is unknown."""


class ToolDisabledError(ToolRegistryError):
    """Raised when a tool's plugin is disabled."""


class ToolArgumentError(ToolRegistryError, ValueError):
    """Raised when arguments do not satisfy the tool's JSON Schema."""


class ToolDefinition(BaseModel):
    """Declarative tool definition consumed by the orchestrator."""

    model_config = ConfigDict(
        arbitrary_types_allowed=True,
        extra="forbid",
    )

    name: str
    plugin_id: str
    description: str
    parameters_schema: dict[str, Any] = Field(
        default_factory=lambda: {"type": "object", "properties": {}},
    )
    default_risk: RiskLevel = RiskLevel.L1
    handler: Callable[
        [dict[str, Any]],
        Awaitable[dict[str, Any]] | dict[str, Any],
    ]
    display_label: str | None = None


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    return {}


def _validate_value(
    name: str,
    value: Any,
    schema: Mapping[str, Any],
) -> None:
    enum = schema.get("enum")
    if enum is not None and value not in enum:
        raise ToolArgumentError(
            f"argument {name!r} must be one of {list(enum)!r}"
        )

    expected_type = schema.get("type")
    if isinstance(expected_type, (list, tuple)):
        allowed = tuple(expected_type)
    elif expected_type is None:
        allowed = ()
    else:
        allowed = (expected_type,)

    if allowed and not any(_matches_type(value, item) for item in allowed):
        raise ToolArgumentError(
            f"argument {name!r} must be of type {expected_type!r}"
        )

    if isinstance(value, bool):
        return

    if isinstance(value, int):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if minimum is not None and value < minimum:
            raise ToolArgumentError(
                f"argument {name!r} must be >= {minimum}"
            )
        if maximum is not None and value > maximum:
            raise ToolArgumentError(
                f"argument {name!r} must be <= {maximum}"
            )
    elif isinstance(value, float):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if minimum is not None and value < minimum:
            raise ToolArgumentError(
                f"argument {name!r} must be >= {minimum}"
            )
        if maximum is not None and value > maximum:
            raise ToolArgumentError(
                f"argument {name!r} must be <= {maximum}"
            )

    if isinstance(value, str):
        min_length = schema.get("minLength")
        max_length = schema.get("maxLength")
        if min_length is not None and len(value) < min_length:
            raise ToolArgumentError(
                f"argument {name!r} must have length >= {min_length}"
            )
        if max_length is not None and len(value) > max_length:
            raise ToolArgumentError(
                f"argument {name!r} must have length <= {max_length}"
            )

    if isinstance(value, list):
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if min_items is not None and len(value) < min_items:
            raise ToolArgumentError(
                f"argument {name!r} must contain at least {min_items} items"
            )
        if max_items is not None and len(value) > max_items:
            raise ToolArgumentError(
                f"argument {name!r} must contain at most {max_items} items"
            )
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for index, item in enumerate(value):
                _validate_value(f"{name}[{index}]", item, item_schema)

    if isinstance(value, Mapping):
        _validate_object(schema, value, path=name)


def _validate_object(
    schema: Mapping[str, Any],
    arguments: Mapping[str, Any],
    *,
    path: str = "",
) -> None:
    properties = schema.get("properties")
    properties_dict = _as_dict(properties)
    required = schema.get("required") or ()
    for key in required:
        if key not in arguments:
            prefix = f"{path}." if path else ""
            raise ToolArgumentError(
                f"missing required argument {prefix}{key!r}"
            )

    additional = schema.get("additionalProperties")
    for key, value in arguments.items():
        property_schema = properties_dict.get(key)
        display_name = f"{path}.{key}" if path else key
        if property_schema is None:
            if additional is False:
                raise ToolArgumentError(
                    f"unexpected argument {display_name!r}"
                )
            continue
        if isinstance(property_schema, Mapping):
            _validate_value(display_name, value, property_schema)


def _matches_type(value: Any, expected: str) -> bool:
    if expected == "null":
        return value is None
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "string":
        return isinstance(value, str)
    if expected == "array":
        return isinstance(value, list)
    if expected == "object":
        return isinstance(value, Mapping)
    return True


def validate_arguments(
    schema: Mapping[str, Any],
    arguments: Mapping[str, Any],
) -> None:
    """Validate arguments against the subset of JSON Schema used by tools."""
    if not isinstance(arguments, Mapping):
        raise ToolArgumentError("tool arguments must be a JSON object")
    _validate_object(schema, arguments)


class ToolRegistry:
    """In-process registry of executable tools."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolDefinition] = {}
        self._plugin_enabled: dict[str, bool] = {}
        self._risk_overrides: dict[str, RiskLevel] = {}

    def register(
        self,
        definition: ToolDefinition,
        *,
        enabled: bool = True,
        replace: bool = False,
    ) -> ToolDefinition:
        """Register a tool definition.

        The first registration for a plugin establishes whether the plugin is
        enabled.  Subsequent tools from the same plugin inherit that state until
        :meth:`set_plugin_enabled` changes it.
        """
        if not isinstance(definition, ToolDefinition):
            raise TypeError("definition must be a ToolDefinition")
        name = definition.name.strip()
        if not TOOL_NAME_PATTERN.fullmatch(name):
            raise ValueError(f"invalid tool name {definition.name!r}")
        plugin_id = definition.plugin_id.strip()
        if not plugin_id:
            raise ValueError("plugin_id must be a non-empty string")
        if name in self._tools and not replace:
            raise ValueError(f"tool {name!r} is already registered")

        normalized = definition.model_copy(
            update={
                "name": name,
                "plugin_id": plugin_id,
                "description": definition.description.strip(),
            }
        )
        self._tools[name] = normalized
        self._plugin_enabled.setdefault(plugin_id, bool(enabled))
        return normalized

    def register_tool(
        self,
        definition: ToolDefinition,
        *,
        enabled: bool = True,
        replace: bool = False,
    ) -> ToolDefinition:
        """Alias for :meth:`register`."""
        return self.register(
            definition,
            enabled=enabled,
            replace=replace,
        )

    def unregister(self, name: str) -> bool:
        """Remove a tool and any risk override attached to it."""
        removed = self._tools.pop(name, None)
        self._risk_overrides.pop(name, None)
        return removed is not None

    def get(self, name: str) -> ToolDefinition | None:
        return self._tools.get(name)

    def get_tool(self, name: str) -> ToolDefinition | None:
        """Alias for :meth:`get`."""
        return self.get(name)

    @property
    def tools(self) -> dict[str, ToolDefinition]:
        """Snapshot of registered tools (name -> definition)."""
        return dict(self._tools)

    @property
    def definitions(self) -> list[ToolDefinition]:
        return list(self._tools.values())

    def list_tools(self, *, plugin_id: str | None = None) -> list[ToolDefinition]:
        definitions = list(self._tools.values())
        if plugin_id is not None:
            definitions = [
                item for item in definitions if item.plugin_id == plugin_id
            ]
        return definitions

    def plugin_ids(self) -> set[str]:
        return {item.plugin_id for item in self._tools.values()}

    def set_plugin_enabled(self, plugin_id: str, enabled: bool) -> None:
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            raise ValueError("plugin_id must be a non-empty string")
        self._plugin_enabled[plugin_id.strip()] = bool(enabled)

    def enable_plugin(self, plugin_id: str) -> None:
        self.set_plugin_enabled(plugin_id, True)

    def disable_plugin(self, plugin_id: str) -> None:
        self.set_plugin_enabled(plugin_id, False)

    def is_plugin_enabled(self, plugin_id: str) -> bool:
        return self._plugin_enabled.get(plugin_id, True)

    def configure_plugin(
        self,
        plugin_id: str,
        *,
        enabled: bool | None = None,
        risk_overrides: Mapping[str, Any] | None = None,
    ) -> None:
        """Apply persisted plugin settings and per-tool risk overrides."""
        if enabled is not None:
            self.set_plugin_enabled(plugin_id, enabled)
        if not risk_overrides:
            return
        for tool_name, raw_level in risk_overrides.items():
            if tool_name not in self._tools:
                logger.warning(
                    "Ignoring risk override for unknown tool %r", tool_name
                )
                continue
            try:
                level = RiskLevel(str(raw_level))
            except ValueError:
                logger.warning(
                    "Ignoring invalid risk override %r for tool %r",
                    raw_level,
                    tool_name,
                )
                continue
            self._risk_overrides[tool_name] = level

    def set_risk_override(
        self,
        tool_name: str,
        risk: RiskLevel | str,
    ) -> RiskLevel:
        if tool_name not in self._tools:
            raise ToolNotFoundError(tool_name)
        level = RiskLevel(str(risk))
        self._risk_overrides[tool_name] = level
        return level

    def clear_risk_override(self, tool_name: str) -> None:
        self._risk_overrides.pop(tool_name, None)

    def effective_risk(self, tool_name: str) -> RiskLevel:
        definition = self._tools.get(tool_name)
        if definition is None:
            raise ToolNotFoundError(tool_name)
        override = self._risk_overrides.get(tool_name)
        return override if override is not None else definition.default_risk

    def display_label(self, tool_name: str) -> str:
        definition = self._tools.get(tool_name)
        if definition is not None and definition.display_label:
            return definition.display_label
        return f"正在执行 {tool_name}..."

    def openai_tools(self) -> list[dict[str, Any]]:
        """Return enabled tools as OpenAI ``tools`` JSON Schema entries."""
        result: list[dict[str, Any]] = []
        for definition in self._tools.values():
            if not self.is_plugin_enabled(definition.plugin_id):
                continue
            schema = copy.deepcopy(definition.parameters_schema)
            schema.setdefault("type", "object")
            schema.setdefault("properties", {})
            result.append(
                {
                    "type": "function",
                    "function": {
                        "name": definition.name,
                        "description": definition.description,
                        "parameters": schema,
                    },
                }
            )
        return result

    async def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        definition = self._tools.get(name)
        if definition is None:
            raise ToolNotFoundError(name)
        if not self.is_plugin_enabled(definition.plugin_id):
            raise ToolDisabledError(
                f"plugin {definition.plugin_id!r} is disabled"
            )
        payload = {} if arguments is None else dict(arguments)
        validate_arguments(definition.parameters_schema, payload)
        result = definition.handler(payload)
        if inspect.isawaitable(result):
            result = await result
        if result is None:
            return {}
        if isinstance(result, Mapping):
            return dict(result)
        return {"result": result}

    async def invoke(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Alias for :meth:`call_tool`."""
        return await self.call_tool(name, arguments)
