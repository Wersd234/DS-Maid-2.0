"""T11 tests: Discord Bot and generic MCP bridge with mocked clients."""

from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.core.crypto import CredentialCipher
from app.core.database import Database
from app.core.settings_store import SettingsStore
from app.main import create_app
from app.tools.discord_plugin import (
    DiscordBotConfig,
    DiscordPlugin,
)
from app.tools.mcp_bridge import MCPBridge, McpServerConfig
from app.tools.registry import (
    RiskLevel,
    ToolArgumentError,
    ToolRegistry,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CARD_PATH = REPO_ROOT / "data" / "character_cards" / "deepseek_maid.yaml"
CARD_TEXT = CARD_PATH.read_text(encoding="utf-8")


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "data_dir": tmp_path / "data",
        "character_cards_dir": tmp_path / "character_cards",
        "assets_dir": tmp_path / "assets",
        "models_cache_dir": tmp_path / "models_cache",
        "host_proc": tmp_path / "host_proc",
        "host_sys": tmp_path / "host_sys",
        "host_rootfs": tmp_path / "host_rootfs",
        "docker_proxy_url": "",
        "maid_master_key": "",
        "default_llm_base_url": "http://llm.invalid/v1",
        "default_llm_api_key": "test-key",
        "default_llm_model": "test-model",
        "ezviz_ip": "",
        "ezviz_verification_code": "",
        "ezviz_user": "admin",
        "enable_audio_wake": False,
        "enable_vision": False,
    }
    values.update(overrides)
    for key in ("host_proc", "host_sys", "host_rootfs"):
        values[key] = str(values[key])
    settings = Settings(**values)
    settings.character_cards_dir.mkdir(parents=True, exist_ok=True)
    (settings.character_cards_dir / "deepseek_maid.yaml").write_text(
        CARD_TEXT,
        encoding="utf-8",
    )
    return settings


def _discord_config(**overrides: Any) -> DiscordBotConfig:
    values: dict[str, Any] = {
        "bot_token": "discord-secret-token",
        "allowed_user_ids": ("111",),
        "default_channel_id": "900",
        "contact_aliases": {"老王": "222"},
        "enabled": True,
    }
    values.update(overrides)
    return DiscordBotConfig(**values)


class FakeDiscordUser:
    def __init__(
        self,
        user_id: int,
        *,
        name: str = "user",
        bot: bool = False,
    ) -> None:
        self.id = user_id
        self.name = name
        self.display_name = name
        self.bot = bot
        self.sent: list[str] = []

    async def send(self, content: str) -> None:
        self.sent.append(content)


class FakeAsyncIterator:
    def __init__(self, items: list[Any]) -> None:
        self._items = list(items)

    def __aiter__(self) -> FakeAsyncIterator:
        return self

    async def __anext__(self) -> Any:
        if not self._items:
            raise StopAsyncIteration
        return self._items.pop(0)


class FakeDiscordChannel:
    def __init__(
        self,
        channel_id: int,
        *,
        history_messages: list[Any] | None = None,
    ) -> None:
        self.id = channel_id
        self.sent: list[Any] = []
        self.embeds: list[Any] = []
        self.history_messages = list(history_messages or [])
        self.history_limits: list[int] = []

    async def send(
        self,
        content: Any = None,
        *,
        embed: Any = None,
    ) -> Any:
        if embed is not None:
            self.embeds.append(embed)
        else:
            self.sent.append(content)
        return SimpleNamespace(id=len(self.sent) + len(self.embeds))

    def history(self, *, limit: int = 10) -> FakeAsyncIterator:
        self.history_limits.append(limit)
        return FakeAsyncIterator(self.history_messages[:limit])


class FakeDiscordMessage:
    def __init__(
        self,
        author: Any,
        content: str,
        *,
        channel: Any = None,
        guild: Any = None,
        mentions: list[Any] | None = None,
        message_id: int = 1,
        created_at: datetime | None = None,
    ) -> None:
        self.author = author
        self.content = content
        self.channel = channel or FakeDiscordChannel(999)
        self.guild = guild
        self.mentions = mentions or []
        self.id = message_id
        self.created_at = created_at or datetime(
            2026,
            1,
            1,
            tzinfo=UTC,
        )


class FakeDiscordClient:
    def __init__(self, *, ready: bool = True) -> None:
        self.user = FakeDiscordUser(42, name="maid-bot")
        self.ready = ready
        self.started_tokens: list[str] = []
        self.closed = False
        self.event_handlers: dict[str, Any] = {}
        self.users: dict[int, FakeDiscordUser] = {}
        self.channels: dict[int, FakeDiscordChannel] = {}

    def event(self, coro: Any) -> Any:
        self.event_handlers[coro.__name__] = coro
        return coro

    async def start(self, token: str) -> None:
        self.started_tokens.append(token)

    async def close(self) -> None:
        self.closed = True

    def is_ready(self) -> bool:
        return self.ready

    def get_user(self, user_id: int) -> FakeDiscordUser | None:
        return self.users.get(user_id)

    async def fetch_user(self, user_id: int) -> FakeDiscordUser | None:
        return self.users.get(user_id)

    def get_channel(
        self,
        channel_id: int,
    ) -> FakeDiscordChannel | None:
        return self.channels.get(channel_id)

    async def fetch_channel(
        self,
        channel_id: int,
    ) -> FakeDiscordChannel | None:
        return self.channels.get(channel_id)


class FakeWsManager:
    def __init__(self) -> None:
        self.frames: list[tuple[str, Any, Any]] = []

    async def broadcast(
        self,
        event_type: str,
        payload: Any = None,
        **kwargs: Any,
    ) -> int:
        self.frames.append((event_type, payload, kwargs))
        return 1


@dataclass
class FakeTurn:
    clean_text: str
    raw_text: str = ""


class FakeOrchestrator:
    def __init__(
        self,
        reply: str = "[mood:happy][action:bow]好的，主人。",
    ) -> None:
        self.reply = reply
        self.calls: list[dict[str, Any]] = []

    async def handle_user_message(
        self,
        text: str,
        channel: str,
        session_id: str = "main",
        stream: bool = True,
        **kwargs: Any,
    ) -> FakeTurn:
        self.calls.append(
            {
                "text": text,
                "channel": channel,
                "session_id": session_id,
                "stream": stream,
                **kwargs,
            }
        )
        return FakeTurn(clean_text=self.reply)


@pytest.mark.asyncio
async def test_discord_whitelist_and_inbound_flow() -> None:
    config = _discord_config()
    client = FakeDiscordClient()
    orchestrator = FakeOrchestrator()
    ws_manager = FakeWsManager()
    plugin = DiscordPlugin(
        config=config,
        ws_manager=ws_manager,
        orchestrator=orchestrator,
        client_factory=lambda _config: client,
    )
    await plugin.start()
    assert "on_message" in client.event_handlers

    denied_channel = FakeDiscordChannel(1001)
    denied = FakeDiscordMessage(
        FakeDiscordUser(999, name="stranger"),
        "帮我看看服务器",
        channel=denied_channel,
    )
    denied_result = await plugin.handle_message(denied)
    assert denied_result == {
        "status": "ignored",
        "reason": "not_whitelisted",
    }
    assert orchestrator.calls == []
    assert ws_manager.frames == []
    assert denied_channel.sent == []

    guild = SimpleNamespace(id=77)
    no_mention_channel = FakeDiscordChannel(1002)
    no_mention = FakeDiscordMessage(
        FakeDiscordUser(111, name="master"),
        "频道里没点名",
        channel=no_mention_channel,
        guild=guild,
    )
    assert (
        await plugin.handle_message(no_mention)
    )["reason"] == "not_dm_or_mentioned"
    assert no_mention_channel.sent == []

    allowed_channel = FakeDiscordChannel(1003)
    allowed = FakeDiscordMessage(
        FakeDiscordUser(111, name="master"),
        "  帮我查一下日程  ",
        channel=allowed_channel,
    )
    result = await plugin.handle_message(allowed)
    assert result["status"] == "ok"
    assert len(orchestrator.calls) == 1
    call = orchestrator.calls[0]
    assert call["text"] == "帮我查一下日程"
    assert call["channel"] == "im_discord"
    assert call["session_id"] == "main"
    assert call["stream"] is False
    assert call["echo_user_message"] is False
    assert len(ws_manager.frames) == 1
    event_type, payload, _ = ws_manager.frames[0]
    assert event_type == "chat.user_echo"
    assert payload["channel"] == "im_discord"
    assert payload["text"] == "帮我查一下日程"
    assert allowed_channel.sent == ["好的，主人。"]
    assert "[mood:" not in allowed_channel.sent[0]
    assert "[action:" not in allowed_channel.sent[0]

    mentioned_channel = FakeDiscordChannel(1004)
    mentioned = FakeDiscordMessage(
        FakeDiscordUser(111, name="master"),
        "<@42> 再看看待办",
        channel=mentioned_channel,
        guild=guild,
        mentions=[client.user],
    )
    mentioned_result = await plugin.handle_message(mentioned)
    assert mentioned_result["status"] == "ok"
    assert orchestrator.calls[-1]["text"] == "再看看待办"

    bot_message = FakeDiscordMessage(
        FakeDiscordUser(111, name="master", bot=True),
        "I am a bot",
        channel=FakeDiscordChannel(1005),
    )
    assert (
        await plugin.handle_message(bot_message)
    )["reason"] == "bot_author"

    self_message = FakeDiscordMessage(
        FakeDiscordUser(42, name="maid-bot"),
        "self message",
        channel=FakeDiscordChannel(1008),
    )
    assert (
        await plugin.handle_message(self_message)
    )["reason"] == "self"

    long_channel = FakeDiscordChannel(1006)
    orchestrator.reply = "x" * 4500
    long_message = FakeDiscordMessage(
        FakeDiscordUser(111, name="master"),
        "说长一点",
        channel=long_channel,
    )
    long_result = await plugin.handle_message(long_message)
    assert long_result["status"] == "ok"
    assert long_result["chunks"] == 3
    assert len(long_channel.sent) == 3
    assert all(len(chunk) <= 2000 for chunk in long_channel.sent)
    assert "".join(long_channel.sent) == "x" * 4500

    empty_client = FakeDiscordClient()
    empty_plugin = DiscordPlugin(
        config=_discord_config(allowed_user_ids=()),
        client_factory=lambda _config: empty_client,
        orchestrator=FakeOrchestrator(),
        ws_manager=FakeWsManager(),
    )
    await empty_plugin.start()
    empty_channel = FakeDiscordChannel(1007)
    empty_message = FakeDiscordMessage(
        FakeDiscordUser(111, name="master"),
        "hi",
        channel=empty_channel,
    )
    assert (
        await empty_plugin.handle_message(empty_message)
    )["reason"] == "not_whitelisted"
    assert empty_channel.sent == []


@pytest.mark.asyncio
async def test_discord_outbound_tools_and_risks() -> None:
    config = _discord_config()
    client = FakeDiscordClient()
    user = FakeDiscordUser(222, name="Lao Wang")
    client.users[222] = user
    history_messages = [
        FakeDiscordMessage(
            FakeDiscordUser(222, name="Lao Wang"),
            f"message-{index}",
            message_id=index,
        )
        for index in range(40)
    ]
    channel = FakeDiscordChannel(
        900,
        history_messages=history_messages,
    )
    client.channels[900] = channel
    plugin = DiscordPlugin(
        config=config,
        client_factory=lambda _config: client,
    )
    await plugin.start()
    registry = ToolRegistry()
    plugin.register(registry)

    assert (
        registry.effective_risk("discord_send_message")
        == RiskLevel.L3
    )
    assert (
        registry.effective_risk("discord_send_status_card")
        == RiskLevel.L2
    )
    assert (
        registry.effective_risk("discord_read_recent_messages")
        == RiskLevel.L1
    )

    sent = await registry.call_tool(
        "discord_send_message",
        {
            "target_alias_or_id": "老王",
            "content": "今晚八点开黑",
        },
    )
    assert sent["status"] == "ok"
    assert sent["target_id"] == "222"
    assert sent["alias"] == "老王"
    assert user.sent == ["今晚八点开黑"]

    card = await registry.call_tool(
        "discord_send_status_card",
        {
            "title": "服务器状态",
            "fields": [
                {
                    "name": "CPU",
                    "value": "30%",
                    "inline": True,
                }
            ],
            "color": "#ff0000",
        },
    )
    assert card["status"] == "ok"
    assert len(channel.embeds) == 1
    embed = channel.embeds[0]
    assert embed.title == "服务器状态"
    assert embed.fields[0].name == "CPU"
    assert embed.color.value == 0xFF0000

    recent = await registry.call_tool(
        "discord_read_recent_messages",
        {"limit": 30},
    )
    assert recent["status"] == "ok"
    assert recent["count"] == 30
    assert channel.history_limits[-1] == 30

    clamped = await plugin.discord_read_recent_messages(limit=99)
    assert clamped["count"] == 30
    assert channel.history_limits[-1] == 30

    with pytest.raises(ToolArgumentError):
        await registry.call_tool(
            "discord_read_recent_messages",
            {"limit": 31},
        )


class FakeHttpResponse:
    def __init__(
        self,
        status_code: int,
        payload: dict[str, Any] | None = None,
    ) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict[str, Any]:
        return self._payload


class FakeAsyncHttpClient:
    def __init__(self, response: FakeHttpResponse) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []

    async def __aenter__(self) -> FakeAsyncHttpClient:
        return self

    async def __aexit__(
        self,
        exc_type: Any,
        exc: Any,
        traceback: Any,
    ) -> bool:
        del exc_type, exc, traceback
        return False

    async def get(
        self,
        url: str,
        headers: dict[str, str] | None = None,
    ) -> FakeHttpResponse:
        self.calls.append({"url": url, "headers": headers})
        return self.response


def _http_factory(
    response: FakeHttpResponse,
) -> tuple[Any, list[FakeAsyncHttpClient]]:
    created: list[FakeAsyncHttpClient] = []

    def factory(**kwargs: Any) -> FakeAsyncHttpClient:
        del kwargs
        client = FakeAsyncHttpClient(response)
        created.append(client)
        return client

    return factory, created


def test_discord_token_validation_route(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        success_http, success_clients = _http_factory(
            FakeHttpResponse(
                200,
                {"id": "1", "username": "maid-bot"},
            )
        )
        app.state.discord_plugin = DiscordPlugin(
            config=_discord_config(),
            http_client_factory=success_http,
        )
        response = client.post("/api/settings/test/discord")
        assert response.status_code == 200
        body = response.json()
        assert body["ok"] is True
        assert "maid-bot" in body["summary"]
        assert isinstance(body["latency_ms"], int)
        assert success_clients
        call = success_clients[0].calls[0]
        assert (
            call["url"]
            == "https://discord.com/api/v10/users/@me"
        )
        assert call["headers"]["Authorization"] == (
            "Bot discord-secret-token"
        )

        failure_http, _ = _http_factory(
            FakeHttpResponse(401, {"message": "Unauthorized"})
        )
        app.state.discord_plugin = DiscordPlugin(
            config=_discord_config(),
            http_client_factory=failure_http,
        )
        failed = client.post("/api/settings/test/discord")
        assert failed.status_code == 200
        failed_body = failed.json()
        assert failed_body["ok"] is False
        assert "401" in failed_body["summary"]


@pytest.mark.asyncio
async def test_discord_reload_restarts_client_and_degrades() -> None:
    created: list[FakeDiscordClient] = []

    def factory(_config: DiscordBotConfig) -> FakeDiscordClient:
        client = FakeDiscordClient()
        created.append(client)
        return client

    plugin = DiscordPlugin(
        config=_discord_config(),
        client_factory=factory,
    )
    await plugin.start()
    assert len(created) == 1
    first = created[0]
    assert plugin.is_connected is True

    await plugin.reload()
    assert len(created) == 2
    assert first.closed is True
    assert created[1].closed is False

    await plugin.stop()
    assert created[1].closed is True
    assert plugin.is_connected is False

    no_token_created: list[FakeDiscordClient] = []

    def no_token_factory(_config: DiscordBotConfig) -> FakeDiscordClient:
        client = FakeDiscordClient()
        no_token_created.append(client)
        return client

    no_token = DiscordPlugin(
        config=DiscordBotConfig(
            bot_token="",
            allowed_user_ids=("111",),
            enabled=True,
        ),
        client_factory=no_token_factory,
    )
    await no_token.start()
    assert no_token_created == []
    assert no_token.is_connected is False

    disabled_created: list[FakeDiscordClient] = []

    def disabled_factory(_config: DiscordBotConfig) -> FakeDiscordClient:
        client = FakeDiscordClient()
        disabled_created.append(client)
        return client

    disabled = DiscordPlugin(
        config=_discord_config(enabled=False),
        client_factory=disabled_factory,
    )
    await disabled.start()
    assert disabled_created == []
    assert disabled.is_connected is False


def test_discord_plugin_update_reload_and_health(
    tmp_path: Path,
) -> None:
    settings = _settings(
        tmp_path,
        default_llm_base_url="",
        default_llm_api_key="",
        default_llm_model="",
    )
    app = create_app(settings)

    class ReloadRecorder:
        def __init__(self) -> None:
            self.reload_calls = 0

        async def reload(self) -> None:
            self.reload_calls += 1

    with TestClient(app) as client:
        recorder = ReloadRecorder()
        app.state.discord_plugin = recorder
        response = client.put(
            "/api/plugins/discord",
            json={"enabled": True},
        )
        assert response.status_code == 200
        assert recorder.reload_calls == 1

        class DiscordStatus:
            is_enabled = True
            is_connected = True

        app.state.discord_plugin = DiscordStatus()
        health = client.get("/api/health").json()
        assert health["components"]["discord"] == {
            "enabled": True,
            "connected": True,
        }


class FakeMcpTool:
    def __init__(
        self,
        name: str,
        *,
        description: str = "remote tool",
        schema: dict[str, Any] | None = None,
    ) -> None:
        self.name = name
        self.description = description
        self.input_schema = schema or {
            "type": "object",
            "properties": {},
        }


class FakeMcpSession:
    def __init__(
        self,
        tools: list[Any],
        *,
        result: Any = None,
        list_error: Exception | None = None,
        call_error: Exception | None = None,
    ) -> None:
        self.tools = tools
        self.result = (
            result
            if result is not None
            else {
                "content": [
                    {"type": "text", "text": "ok"}
                ]
            }
        )
        self.list_error = list_error
        self.call_error = call_error
        self.list_calls = 0
        self.call_calls: list[tuple[str, Any]] = []
        self.closed = False

    async def list_tools(self) -> Any:
        self.list_calls += 1
        if self.list_error is not None:
            raise self.list_error
        return SimpleNamespace(tools=self.tools)

    async def call_tool(
        self,
        name: str,
        arguments: Any = None,
    ) -> Any:
        self.call_calls.append((name, arguments))
        if self.call_error is not None:
            raise self.call_error
        return self.result


class FakeMcpSessionFactory:
    def __init__(
        self,
        sessions: dict[str, FakeMcpSession | Exception],
    ) -> None:
        self.sessions = sessions
        self.configs: list[McpServerConfig] = []

    def __call__(self, config: McpServerConfig) -> Any:
        self.configs.append(config)
        session = self.sessions.get(config.plugin_id)
        if isinstance(session, Exception):
            raise session
        if session is None:
            raise RuntimeError("missing fake session")

        @asynccontextmanager
        async def context_manager():
            try:
                yield session
            finally:
                session.closed = True

        return context_manager()


@pytest.mark.asyncio
async def test_mcp_bridge_discovers_registers_risk_and_unregisters() -> None:
    registry = ToolRegistry()
    session = FakeMcpSession(
        [
            FakeMcpTool("read_file"),
            FakeMcpTool("write_file"),
            FakeMcpTool("delete_file"),
        ]
    )
    config = McpServerConfig(
        plugin_id="mcp:files",
        transport="stdio",
        command="npx",
        args=("-y", "example-mcp"),
        risk_overrides={
            "mcp_files_write_file": "L3",
            "delete_file": "L3",
        },
    )
    configs: list[McpServerConfig] = [config]

    async def loader() -> list[McpServerConfig]:
        return list(configs)

    factory = FakeMcpSessionFactory({"mcp:files": session})
    bridge = MCPBridge(
        registry,
        session_factory=factory,
        server_loader=loader,
    )
    await bridge.initialize()

    assert registry.get("mcp_files_read_file") is not None
    assert registry.get("mcp_files_write_file") is not None
    assert registry.get("mcp_files_delete_file") is not None
    assert (
        registry.effective_risk("mcp_files_read_file")
        == RiskLevel.L2
    )
    assert (
        registry.effective_risk("mcp_files_write_file")
        == RiskLevel.L3
    )
    assert (
        registry.effective_risk("mcp_files_delete_file")
        == RiskLevel.L3
    )
    assert session.list_calls == 1

    result = await registry.call_tool(
        "mcp_files_read_file",
        {"path": "notes.md"},
    )
    assert result["status"] == "ok"
    assert result["content"][0]["text"] == "ok"
    assert session.call_calls == [
        ("read_file", {"path": "notes.md"})
    ]

    configs.clear()
    await bridge.reload()
    assert registry.get("mcp_files_read_file") is None
    assert registry.get("mcp_files_write_file") is None
    assert registry.get("mcp_files_delete_file") is None
    assert registry.is_plugin_enabled("mcp:files") is False
    assert session.closed is True


@pytest.mark.asyncio
async def test_mcp_bridge_isolates_connection_and_call_failures() -> None:
    registry = ToolRegistry()
    good = FakeMcpSession([FakeMcpTool("ping")])
    other = FakeMcpSession([FakeMcpTool("pong")])
    list_bad = FakeMcpSession(
        [FakeMcpTool("never")],
        list_error=RuntimeError("list failed"),
    )
    connect_bad = RuntimeError("connect failed")
    configs = [
        McpServerConfig(
            plugin_id="mcp:good",
            transport="sse",
            url="http://good.invalid/sse",
        ),
        McpServerConfig(
            plugin_id="mcp:other",
            transport="sse",
            url="http://other.invalid/sse",
        ),
        McpServerConfig(
            plugin_id="mcp:list-bad",
            transport="sse",
            url="http://list.invalid/sse",
        ),
        McpServerConfig(
            plugin_id="mcp:connect-bad",
            transport="stdio",
            command="missing-command",
        ),
    ]

    async def loader() -> list[McpServerConfig]:
        return configs

    factory = FakeMcpSessionFactory(
        {
            "mcp:good": good,
            "mcp:other": other,
            "mcp:list-bad": list_bad,
            "mcp:connect-bad": connect_bad,
        }
    )
    bridge = MCPBridge(
        registry,
        session_factory=factory,
        server_loader=loader,
    )
    await bridge.initialize()

    assert registry.get("mcp_good_ping") is not None
    assert registry.get("mcp_other_pong") is not None
    assert registry.get("mcp_list-bad_never") is None
    assert registry.get("mcp_connect-bad_never") is None

    good.call_error = RuntimeError("call failed")
    failed = await registry.call_tool("mcp_good_ping", {})
    assert failed["status"] == "error"
    assert failed["error"]["code"] == "MCP_CALL_FAILED"

    still_ok = await registry.call_tool("mcp_other_pong", {})
    assert still_ok["status"] == "ok"
    assert still_ok["content"][0]["text"] == "ok"

    await bridge.shutdown()
    assert registry.get("mcp_good_ping") is None
    assert registry.get("mcp_other_pong") is None


@pytest.mark.asyncio
async def test_mcp_bridge_connection_timeout_is_isolated() -> None:
    registry = ToolRegistry()

    @asynccontextmanager
    async def slow_context():
        await asyncio.sleep(1)
        session = FakeMcpSession([])
        try:
            yield session
        finally:
            session.closed = True

    def slow_factory(_config: McpServerConfig) -> Any:
        return slow_context()

    config = McpServerConfig(
        plugin_id="mcp:slow",
        transport="sse",
        url="http://slow.invalid/sse",
    )

    async def loader() -> list[McpServerConfig]:
        return [config]

    bridge = MCPBridge(
        registry,
        session_factory=slow_factory,
        server_loader=loader,
        connect_timeout=0.05,
    )
    started = time.monotonic()
    await bridge.initialize()
    elapsed = time.monotonic() - started
    assert elapsed < 0.8
    assert registry.list_tools() == []


@pytest.mark.asyncio
async def test_mcp_bridge_loads_enabled_servers_from_settings_store(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    db = Database(tmp_path / "db" / "mcp.db")
    await db.initialize()
    try:
        cipher = CredentialCipher.from_settings(settings)
        store = SettingsStore(db, cipher, settings)
        await store.create_mcp_server(
            "mcp:files",
            enabled=True,
            config={
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "example-mcp"],
            },
        )
        await store.create_mcp_server(
            "mcp:off",
            enabled=False,
            config={
                "transport": "sse",
                "url": "http://off.invalid/sse",
            },
        )
        registry = ToolRegistry()
        session = FakeMcpSession([FakeMcpTool("ping")])
        factory = FakeMcpSessionFactory({"mcp:files": session})
        bridge = MCPBridge(
            registry,
            store,
            session_factory=factory,
        )
        await bridge.initialize()

        assert registry.get("mcp_files_ping") is not None
        assert [config.plugin_id for config in factory.configs] == [
            "mcp:files"
        ]
        await bridge.shutdown()
        assert registry.get("mcp_files_ping") is None
        assert session.closed is True
    finally:
        await db.close()


def test_mcp_routes_trigger_bridge_reload(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)

    class ReloadRecorder:
        def __init__(self) -> None:
            self.reload_calls = 0

        async def reload(self) -> None:
            self.reload_calls += 1

    with TestClient(app) as client:
        recorder = ReloadRecorder()
        app.state.mcp_bridge = recorder

        created = client.post(
            "/api/plugins/mcp",
            json={
                "name": "files",
                "transport": "sse",
                "url": "http://mcp.invalid/sse",
                "enabled": True,
            },
        )
        assert created.status_code == 200
        assert recorder.reload_calls == 1

        updated = client.put(
            "/api/plugins/mcp:files",
            json={"enabled": False},
        )
        assert updated.status_code == 200
        assert recorder.reload_calls == 2

        deleted = client.delete("/api/plugins/mcp/mcp:files")
        assert deleted.status_code == 200
        assert recorder.reload_calls == 3
