"""Generic MCP (Model Context Protocol) server bridge.

Enabled ``plugin_type='mcp'`` rows are connected through the official ``mcp``
Python SDK.  Every remote tool is registered into :class:`ToolRegistry` under
a namespaced name (``mcp_{server_id}_{tool_name}``) with a default risk of L2;
persisted ``risk_overrides`` are applied afterwards.  Connection or tool
failures are isolated per server and surfaced as structured tool errors.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
)
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Final

from app.core.crypto import decrypt_sensitive_config
from app.core.settings_store import SettingsStore
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

logger = logging.getLogger(__name__)

DEFAULT_CONNECT_TIMEOUT_S: Final[float] = 10.0
MCP_PLUGIN_PREFIX: Final[str] = "mcp:"
_UNSAFE_TOOL_NAME_CHARS = re.compile(r"[^A-Za-z0-9_-]")


class MCPBridgeError(RuntimeError):
    """Safe bridge error without server credentials."""


@dataclass(frozen=True, slots=True)
class McpServerConfig:
    """Normalised MCP server configuration read from plugin_configs."""

    plugin_id: str
    transport: str
    url: str | None = None
    command: str | None = None
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    headers: dict[str, str] = field(default_factory=dict)
    risk_overrides: dict[str, str] = field(default_factory=dict)
    enabled: bool = True

    @property
    def server_id(self) -> str:
        if self.plugin_id.startswith(MCP_PLUGIN_PREFIX):
            return self.plugin_id[len(MCP_PLUGIN_PREFIX):]
        return self.plugin_id

    @classmethod
    def from_mapping(
        cls,
        plugin_id: str,
        raw: Mapping[str, Any],
        *,
        enabled: bool = True,
        risk_overrides: Mapping[str, Any] | None = None,
    ) -> McpServerConfig:
        def _text(key: str) -> str | None:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            return None

        raw_transport = str(raw.get("transport") or "sse")
        transport = raw_transport.strip().lower().replace("-", "_")
        if transport == "streamablehttp":
            transport = "streamable_http"
        if transport not in {"sse", "streamable_http", "stdio"}:
            raise ValueError(
                f"unsupported MCP transport {raw_transport!r}"
            )
        url = _text("url")
        command = _text("command")
        if transport == "stdio":
            if not command:
                raise ValueError("stdio MCP server requires command")
            url = None
        else:
            if not url:
                raise ValueError(f"{transport} MCP server requires url")
            command = None
        return cls(
            plugin_id=plugin_id,
            transport=transport,
            url=url,
            command=command,
            args=_string_tuple(raw.get("args")),
            env=_string_dict(raw.get("env")),
            headers=_string_dict(raw.get("headers")),
            risk_overrides=_string_dict(risk_overrides),
            enabled=enabled,
        )


def _string_tuple(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(
        str(item)
        for item in value
        if item is not None and not isinstance(item, bool)
    )


def _string_dict(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    result: dict[str, str] = {}
    for key, item in value.items():
        if isinstance(key, str) and item is not None:
            result[key] = str(item)
    return result


def _sanitize_component(value: str, fallback: str) -> str:
    sanitized = _UNSAFE_TOOL_NAME_CHARS.sub("_", value.strip())
    sanitized = sanitized.strip("_")
    return sanitized or fallback


def _namespaced_tool_name(
    config: McpServerConfig,
    remote_name: str,
) -> str:
    server = _sanitize_component(config.server_id, "server")
    tool = _sanitize_component(remote_name, "tool")
    return f"mcp_{server}_{tool}"


def _tool_error(code: str, message: str) -> dict[str, Any]:
    return {
        "status": "error",
        "error": {"code": code, "message": message},
    }


def _extract_tools(result: Any) -> list[Any]:
    raw: Any
    if isinstance(result, Mapping):
        raw = result.get("tools", [])
    else:
        raw = getattr(result, "tools", result)
    if not isinstance(raw, (list, tuple)):
        return []
    return [item for item in raw if item is not None]


def _serialize_call_result(
    result: Any,
    plugin_id: str,
    remote_name: str,
) -> dict[str, Any]:
    if isinstance(result, Mapping):
        payload = dict(result)
        payload.setdefault("status", "ok")
        return payload
    is_error = bool(
        getattr(result, "is_error", False)
        or getattr(result, "isError", False)
    )
    raw_content = getattr(result, "content", None)
    content: list[Any] = []
    if isinstance(raw_content, (list, tuple)):
        for item in raw_content:
            model_dump = getattr(item, "model_dump", None)
            if callable(model_dump):
                try:
                    content.append(model_dump(mode="json"))
                    continue
                except Exception:
                    pass
            if isinstance(item, Mapping):
                content.append(dict(item))
                continue
            content.append(
                {
                    "type": getattr(item, "type", "text"),
                    "text": str(getattr(item, "text", item)),
                }
            )
    structured_content = getattr(
        result,
        "structured_content",
        None,
    )
    if structured_content is None:
        structured_content = getattr(
            result,
            "structuredContent",
            None,
        )
    payload: dict[str, Any] = {
        "status": "error" if is_error else "ok",
        "server_id": plugin_id,
        "tool_name": remote_name,
        "content": content,
        "is_error": is_error,
    }
    if structured_content is not None:
        payload["structured_content"] = structured_content
    if is_error:
        payload["error"] = {
            "code": "MCP_TOOL_ERROR",
            "message": "MCP 工具返回错误。",
        }
    return payload


@asynccontextmanager
async def _default_session_factory(
    config: McpServerConfig,
) -> AsyncIterator[Any]:
    """Open one long-lived MCP ClientSession using the official SDK."""
    try:
        from mcp.client.session import ClientSession
    except ImportError as exc:  # pragma: no cover - dependency installation
        raise MCPBridgeError("mcp SDK 未安装。") from exc

    async with AsyncExitStack() as stack:
        if config.transport == "stdio":
            from mcp.client.stdio import (
                StdioServerParameters,
                stdio_client,
            )

            server_params = StdioServerParameters(
                command=config.command or "",
                args=list(config.args),
                env=dict(config.env) or None,
            )
            streams = await stack.enter_async_context(
                stdio_client(server_params)
            )
        elif config.transport == "sse":
            from mcp.client.sse import sse_client

            streams = await stack.enter_async_context(
                sse_client(
                    config.url or "",
                    headers=dict(config.headers) or None,
                    timeout=DEFAULT_CONNECT_TIMEOUT_S,
                )
            )
        else:
            streams = await _open_streamable_http(
                stack,
                config,
            )
        read_stream, write_stream = streams
        session = await stack.enter_async_context(
            ClientSession(
                read_stream,
                write_stream,
                read_timeout_seconds=DEFAULT_CONNECT_TIMEOUT_S,
            )
        )
        await session.initialize()
        yield session


async def _open_streamable_http(
    stack: AsyncExitStack,
    config: McpServerConfig,
) -> Any:
    try:
        from mcp.client.streamable_http import (
            streamable_http_client,
        )
    except ImportError as exc:  # pragma: no cover - dependency installation
        try:
            from mcp.client.streamable_http import (
                streamablehttp_client as streamable_http_client,
            )
        except ImportError:
            raise MCPBridgeError(
                "mcp streamable_http 客户端不可用。"
            ) from exc

    parameters = inspect.signature(
        streamable_http_client
    ).parameters
    url = config.url or ""
    headers = dict(config.headers)
    if "http_client" in parameters:
        try:
            import httpx2
        except ImportError as exc:  # pragma: no cover
            raise MCPBridgeError(
                "mcp streamable_http 缺少 httpx2 依赖。"
            ) from exc
        http_client = httpx2.AsyncClient(
            headers=headers or None,
            timeout=DEFAULT_CONNECT_TIMEOUT_S,
        )
        await stack.enter_async_context(http_client)
        return await stack.enter_async_context(
            streamable_http_client(
                url,
                http_client=http_client,
            )
        )
    return await stack.enter_async_context(
        streamable_http_client(
            url,
            headers=headers or None,
            timeout=DEFAULT_CONNECT_TIMEOUT_S,
        )
    )


@dataclass(slots=True)
class _MCPConnection:
    config: McpServerConfig
    queue: asyncio.Queue[Any]
    task: asyncio.Task[None]
    tool_names: list[str]


class MCPBridge:
    """Connect enabled MCP servers and expose their tools in ToolRegistry."""

    def __init__(
        self,
        registry: ToolRegistry,
        settings_store: SettingsStore | None = None,
        *,
        session_factory: Callable[[McpServerConfig], Any] | None = None,
        server_loader: (
            Callable[[], Awaitable[list[McpServerConfig]]] | None
        ) = None,
        connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_S,
    ) -> None:
        self.registry = registry
        self._settings_store = settings_store
        self._session_factory = (
            session_factory or _default_session_factory
        )
        self._server_loader = server_loader
        self._connect_timeout = max(0.1, float(connect_timeout))
        self._connections: dict[str, _MCPConnection] = {}
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        await self.reload()

    async def reload(self) -> None:
        async with self._lock:
            await self._disconnect_all()
            try:
                configs = await self._load_server_configs()
            except Exception as exc:
                logger.warning(
                    "MCP server config load failed: %s",
                    type(exc).__name__,
                )
                return
            for config in configs:
                if not config.enabled:
                    continue
                try:
                    await self._connect_server(config)
                except Exception as exc:
                    logger.warning(
                        "MCP server connect failed for %s: %s",
                        config.plugin_id,
                        type(exc).__name__,
                    )

    async def shutdown(self) -> None:
        async with self._lock:
            await self._disconnect_all()

    async def _load_server_configs(
        self,
    ) -> list[McpServerConfig]:
        if self._server_loader is not None:
            return await self._server_loader()
        if self._settings_store is None:
            return []
        database = getattr(self._settings_store, "db", None)
        if database is None:
            return []
        rows = await database.fetchall(
            "SELECT plugin_id FROM plugin_configs "
            "WHERE plugin_type = 'mcp' AND enabled = 1 "
            "ORDER BY plugin_id"
        )
        configs: list[McpServerConfig] = []
        for row in rows:
            plugin_id = str(row["plugin_id"])
            try:
                record = await self._settings_store.get_plugin_raw(
                    plugin_id
                )
            except Exception as exc:
                logger.warning(
                    "MCP config read failed for %s: %s",
                    plugin_id,
                    type(exc).__name__,
                )
                continue
            if not isinstance(record, Mapping):
                continue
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
                    "MCP config decrypt failed for %s: %s",
                    plugin_id,
                    type(exc).__name__,
                )
                continue
            risk_overrides = record.get("risk_overrides")
            try:
                config = McpServerConfig.from_mapping(
                    plugin_id,
                    decrypted,
                    enabled=bool(record.get("enabled", True)),
                    risk_overrides=(
                        risk_overrides
                        if isinstance(risk_overrides, Mapping)
                        else {}
                    ),
                )
            except ValueError as exc:
                logger.warning(
                    "MCP config invalid for %s: %s",
                    plugin_id,
                    type(exc).__name__,
                )
                continue
            configs.append(config)
        return configs

    async def _connect_server(
        self,
        config: McpServerConfig,
    ) -> None:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[Any] = asyncio.Queue()
        ready: asyncio.Future[Any] = loop.create_future()
        task = asyncio.create_task(
            self._run_connection(config, queue, ready),
            name=f"mcp-{config.plugin_id}",
        )
        try:
            tools_result = await asyncio.wait_for(
                ready,
                timeout=self._connect_timeout,
            )
        except TimeoutError:
            logger.warning(
                "MCP server %s connect timed out",
                config.plugin_id,
            )
            task.cancel()
            await self._await_task(task)
            return
        except Exception as exc:
            logger.warning(
                "MCP server %s connection failed: %s",
                config.plugin_id,
                type(exc).__name__,
            )
            await self._await_task(task)
            return

        connection = _MCPConnection(
            config=config,
            queue=queue,
            task=task,
            tool_names=[],
        )
        self._connections[config.plugin_id] = connection
        remote_to_namespaced: dict[str, str] = {}
        for tool in _extract_tools(tools_result):
            remote_name = str(
                getattr(tool, "name", "") or ""
            ).strip()
            definition = self._build_tool_definition(
                config,
                tool,
            )
            if definition is None:
                continue
            try:
                self.registry.register(
                    definition,
                    enabled=True,
                )
            except Exception as exc:
                logger.warning(
                    "MCP tool registration failed for %s: %s",
                    definition.name,
                    type(exc).__name__,
                )
                continue
            connection.tool_names.append(definition.name)
            if remote_name:
                remote_to_namespaced[remote_name] = definition.name
        risk_overrides = self._risk_overrides_for(
            config,
            set(connection.tool_names),
            remote_to_namespaced,
        )
        try:
            self.registry.configure_plugin(
                config.plugin_id,
                enabled=True,
                risk_overrides=risk_overrides,
            )
        except Exception as exc:
            logger.warning(
                "MCP risk override apply failed for %s: %s",
                config.plugin_id,
                type(exc).__name__,
            )

    @staticmethod
    def _risk_overrides_for(
        config: McpServerConfig,
        registered: set[str],
        remote_to_namespaced: Mapping[str, str],
    ) -> dict[str, str]:
        overrides: dict[str, str] = {}
        for key, level in config.risk_overrides.items():
            if key in registered:
                overrides[key] = level
        for remote_name, namespaced in remote_to_namespaced.items():
            if namespaced in overrides:
                continue
            remote_level = config.risk_overrides.get(remote_name)
            if remote_level is not None:
                overrides[namespaced] = remote_level
        return overrides

    async def _run_connection(
        self,
        config: McpServerConfig,
        queue: asyncio.Queue[Any],
        ready: asyncio.Future[Any],
    ) -> None:
        stack = AsyncExitStack()
        try:
            session_cm = self._session_factory(config)
            session = await stack.enter_async_context(session_cm)
            list_result = session.list_tools()
            if inspect.isawaitable(list_result):
                tools_result = await list_result
            else:
                tools_result = list_result
            if not ready.done():
                ready.set_result(tools_result)
            while True:
                command = await queue.get()
                if command is None:
                    break
                tool_name, arguments, future = command
                try:
                    call_result = session.call_tool(
                        tool_name,
                        arguments,
                    )
                    if inspect.isawaitable(call_result):
                        call_result = await call_result
                except Exception as exc:
                    if not future.done():
                        future.set_exception(exc)
                else:
                    if not future.done():
                        future.set_result(call_result)
        except asyncio.CancelledError:
            if not ready.done():
                ready.cancel()
            raise
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            logger.warning(
                "MCP connection task failed for %s: %s",
                config.plugin_id,
                type(exc).__name__,
            )
        finally:
            try:
                await stack.aclose()
            except Exception as exc:
                logger.warning(
                    "MCP connection close failed for %s: %s",
                    config.plugin_id,
                    type(exc).__name__,
                )

    async def _await_task(
        self,
        task: asyncio.Task[None],
    ) -> None:
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.warning(
                "MCP connection task ended with error: %s",
                type(exc).__name__,
            )

    def _build_tool_definition(
        self,
        config: McpServerConfig,
        tool: Any,
    ) -> ToolDefinition | None:
        try:
            remote_name = str(
                getattr(tool, "name", "") or ""
            ).strip()
            if not remote_name:
                return None
            namespaced = _namespaced_tool_name(
                config,
                remote_name,
            )
            description = (
                str(getattr(tool, "description", "") or "").strip()
                or f"MCP {config.server_id} 工具 {remote_name}"
            )
            schema = getattr(tool, "input_schema", None)
            if schema is None:
                schema = getattr(tool, "inputSchema", None)
            if isinstance(schema, Mapping):
                parameters_schema = dict(schema)
            else:
                parameters_schema = {
                    "type": "object",
                    "properties": {},
                }
            plugin_id = config.plugin_id

            async def handler(
                arguments: dict[str, Any],
                *,
                _plugin_id: str = plugin_id,
                _remote_name: str = remote_name,
            ) -> dict[str, Any]:
                return await self._call_remote_tool(
                    _plugin_id,
                    _remote_name,
                    arguments,
                )

            return ToolDefinition(
                name=namespaced,
                plugin_id=plugin_id,
                description=description,
                parameters_schema=parameters_schema,
                default_risk=RiskLevel.L2,
                handler=handler,
                display_label=(
                    f"正在调用 {config.server_id} 的 "
                    f"{remote_name}..."
                ),
            )
        except Exception as exc:
            logger.warning(
                "MCP tool definition failed for %s: %s",
                config.plugin_id,
                type(exc).__name__,
            )
            return None

    async def _call_remote_tool(
        self,
        plugin_id: str,
        remote_name: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        connection = self._connections.get(plugin_id)
        if connection is None or connection.task.done():
            return _tool_error(
                "MCP_NOT_CONNECTED",
                f"MCP Server {plugin_id} 未连接。",
            )
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        await connection.queue.put(
            (remote_name, arguments, future)
        )
        try:
            result = await asyncio.wait_for(
                future,
                timeout=self._connect_timeout,
            )
        except TimeoutError:
            logger.warning(
                "MCP tool call timed out for %s",
                remote_name,
            )
            return _tool_error(
                "MCP_TIMEOUT",
                f"MCP Server {plugin_id} 调用超时。",
            )
        except Exception as exc:
            logger.warning(
                "MCP tool call failed for %s: %s",
                remote_name,
                type(exc).__name__,
            )
            return _tool_error(
                "MCP_CALL_FAILED",
                f"MCP Server {plugin_id} 调用失败。",
            )
        return _serialize_call_result(
            result,
            plugin_id,
            remote_name,
        )

    async def _disconnect_all(self) -> None:
        for plugin_id, connection in list(
            self._connections.items()
        ):
            for tool_name in connection.tool_names:
                try:
                    self.registry.unregister(tool_name)
                except Exception:
                    pass
            try:
                self.registry.set_plugin_enabled(
                    plugin_id,
                    False,
                )
            except Exception:
                pass
            await self._stop_connection(connection)
        self._connections.clear()

    async def _stop_connection(
        self,
        connection: _MCPConnection,
    ) -> None:
        if connection.task.done():
            await self._await_task(connection.task)
            return
        await connection.queue.put(None)
        try:
            await asyncio.wait_for(
                connection.task,
                timeout=self._connect_timeout,
            )
        except TimeoutError:
            connection.task.cancel()
            await self._await_task(connection.task)
        except Exception as exc:
            logger.warning(
                "MCP connection stop failed: %s",
                type(exc).__name__,
            )
