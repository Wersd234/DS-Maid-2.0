"""T03 tests: orchestration, prompt cache, memory tools, L3, IdleAI and WS."""

from __future__ import annotations

import asyncio
import copy
import json
import random
import re
import threading
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.agent.idle_ai import IdleAI
from app.agent.llm_client import LLMClient, LLMDelta
from app.agent.memory_service import MemoryService
from app.agent.orchestrator import MAX_TOOL_ROUNDS, AgentOrchestrator
from app.config import Settings
from app.core.database import Database
from app.core.persona import PersonaManager
from app.core.ws_manager import WSManager
from app.main import create_app
from app.tools import harness_plugin
from app.tools.harness_plugin import HarnessPlugin
from app.tools.memory_plugin import MemoryPlugin
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

REPO_ROOT = Path(__file__).resolve().parents[2]
CARDS_DIR = REPO_ROOT / "data" / "character_cards"

Turn = (
    list[LLMDelta]
    | BaseException
    | Callable[
        [list[dict[str, Any]], list[dict[str, Any]] | None],
        list[LLMDelta],
    ]
)


class FakeLLM:
    """Scripted streaming LLM; records every request for assertions."""

    def __init__(self, turns: list[Turn]) -> None:
        self.turns: deque[Turn] = deque(turns)
        self.calls: list[dict[str, Any]] = []

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[LLMDelta]:
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "tools": tools,
            }
        )
        if not self.turns:
            raise AssertionError("FakeLLM ran out of scripted turns")
        turn = self.turns.popleft()
        if isinstance(turn, BaseException):
            raise turn
        if callable(turn):
            turn = turn(messages, tools)
        for delta in turn:
            yield delta


class SlowFakeLLM:
    """Streams one chunk and then waits until cancelled."""

    def __init__(self, texts: list[str]) -> None:
        self._texts = deque(texts)
        self.started = threading.Event()
        self.closed = threading.Event()

    async def stream_chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[LLMDelta]:
        del messages, tools
        text = self._texts.popleft() if self._texts else "继续"
        self.started.set()
        try:
            yield LLMDelta(content=text)
            await asyncio.sleep(30)
        finally:
            self.closed.set()


class FakeWebSocket:
    """Minimal WebSocket double used by WSManager tests."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []
        self.closed = False

    async def send_text(self, text: str) -> None:
        self.frames.append(json.loads(text))

    async def close(
        self,
        code: int = 1000,
        reason: str | None = None,
    ) -> None:
        del code, reason
        self.closed = True

    async def send_json(self, data: Any) -> None:
        self.frames.append(data)


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "_env_file": None,
        "data_dir": tmp_path / "data",
        "character_cards_dir": CARDS_DIR,
        "assets_dir": tmp_path / "assets",
        "models_cache_dir": tmp_path / "models_cache",
        "host_proc": tmp_path / "host_proc",
        "host_sys": tmp_path / "host_sys",
        "host_rootfs": tmp_path / "host_rootfs",
        "docker_proxy_url": "",
        "tz": "Asia/Shanghai",
        "default_llm_base_url": "",
        "default_llm_api_key": "",
        "default_llm_model": "",
    }
    values.update(overrides)
    for key in ("host_proc", "host_sys", "host_rootfs"):
        values[key] = str(values[key])
    return Settings(**values)


async def _setup(
    tmp_path: Path,
    llm: FakeLLM | None,
    *,
    confirm_timeout_s: float = 120.0,
    now_fn: Callable[[], datetime] | None = None,
    max_context_messages: int = 20,
    extra_tools: Callable[[ToolRegistry], None] | None = None,
) -> tuple[
    AgentOrchestrator,
    Database,
    HarnessPlugin,
    MemoryService,
    WSManager,
    ToolRegistry,
]:
    settings = _settings(tmp_path)
    db = Database(tmp_path / "maid.db")
    await db.initialize()
    persona = PersonaManager(CARDS_DIR)
    await persona.load_default()

    registry = ToolRegistry()
    harness = HarnessPlugin(settings)
    harness.register(registry)
    memory_service = MemoryService(
        db,
        max_context_messages=max_context_messages,
        top_memories=10,
        timezone=settings.tz,
        now_fn=now_fn,
    )
    MemoryPlugin(memory_service).register(registry)
    if extra_tools is not None:
        extra_tools(registry)

    ws_manager = WSManager()
    orchestrator = AgentOrchestrator(
        db=db,
        persona=persona,
        llm_client=llm,
        tool_registry=registry,
        memory_service=memory_service,
        ws_manager=ws_manager,
        settings=settings,
        confirm_timeout_s=confirm_timeout_s,
        now_fn=now_fn,
        max_context_messages=max_context_messages,
    )
    return (
        orchestrator,
        db,
        harness,
        memory_service,
        ws_manager,
        registry,
    )


async def _wait_pending(
    orchestrator: AgentOrchestrator,
    timeout: float = 3.0,
) -> str:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        pending_ids = orchestrator.pending_confirmation_ids
        if pending_ids:
            return pending_ids[0]
        await asyncio.sleep(0.01)
    raise AssertionError("tool confirmation did not appear in time")


async def _wait_for_frame(
    frames: list[dict[str, Any]],
    frame_type: str,
    timeout: float = 3.0,
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        for frame in frames:
            if frame["type"] == frame_type:
                return frame
        await asyncio.sleep(0.01)
    raise AssertionError(f"{frame_type} frame did not appear in time")


def _wait_until(
    predicate: Callable[[], Any],
    timeout: float = 3.0,
) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.01)
    raise AssertionError("condition was not met before timeout")


@pytest.mark.asyncio
async def test_llm_client_normalizes_streaming_and_complete_responses() -> None:
    chunks = [
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content="你",
                        tool_calls=None,
                    ),
                    finish_reason=None,
                )
            ]
        ),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[
                            SimpleNamespace(
                                index=0,
                                id="call_1",
                                function=SimpleNamespace(
                                    name="memory_search",
                                    arguments='{"query":"红茶"}',
                                ),
                            )
                        ],
                    ),
                    finish_reason="tool_calls",
                )
            ]
        ),
    ]
    response = SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(
                    content="完成",
                    tool_calls=[
                        SimpleNamespace(
                            id="call_2",
                            function=SimpleNamespace(
                                name="memory_save",
                                arguments='{"category":"fact"}',
                            ),
                        )
                    ],
                ),
                finish_reason="stop",
            )
        ]
    )

    class FakeCompletions:
        async def create(self, **kwargs: Any) -> Any:
            if kwargs.get("stream"):
                async def generator() -> AsyncIterator[Any]:
                    for chunk in chunks:
                        yield chunk

                return generator()
            return response

    fake_client = SimpleNamespace(
        chat=SimpleNamespace(completions=FakeCompletions())
    )
    client = LLMClient(
        "http://llm.invalid/v1",
        "test-key",
        "test-model",
        client=fake_client,
    )
    deltas = [delta async for delta in client.stream_chat([])]
    assert deltas[0].content == "你"
    assert deltas[1].tool_name == "memory_search"
    assert deltas[1].tool_call_id == "call_1"
    assert deltas[1].arguments_delta == '{"query":"红茶"}'
    assert deltas[2].finish_reason == "tool_calls"

    result = await client.complete([])
    assert result.text == "完成"
    assert result.tool_calls[0].id == "call_2"
    assert result.tool_calls[0].name == "memory_save"
    assert result.finish_reason == "stop"


@pytest.mark.asyncio
async def test_streaming_reply_emits_state_deltas_done_and_persists(
    tmp_path: Path,
) -> None:
    fake_llm = FakeLLM(
        [
            [
                LLMDelta(content="[mood:hap"),
                LLMDelta(content="py][action:bow]欢迎回来，主人！"),
                LLMDelta(content=" 今天辛苦了。"),
            ],
        ]
    )
    orchestrator, db, _, _, ws_manager, _ = await _setup(
        tmp_path,
        fake_llm,
    )
    websocket = FakeWebSocket()
    await ws_manager.connect(websocket, client_id="c1")
    try:
        result = await orchestrator.handle_user_message(
            "我回来了",
            "web_voice",
        )
        assert result is not None
        assert result.clean_text == "欢迎回来，主人！ 今天辛苦了。"
        assert result.mood == "happy"
        assert result.action == "bow"
        assert result.user_message_id != result.message_id

        types = [frame["type"] for frame in websocket.frames]
        first_delta = types.index("chat.delta")
        assert types.index("avatar.state") < first_delta
        states_before_delta = [
            frame["payload"]
            for frame in websocket.frames[:first_delta]
            if frame["type"] == "avatar.state"
        ]
        assert any(
            payload["mood"] == "happy" and payload["action"] == "bow"
            for payload in states_before_delta
        )

        deltas = [
            frame["payload"]["delta"]
            for frame in websocket.frames
            if frame["type"] == "chat.delta"
        ]
        assert deltas == ["欢迎回来，主人！", " 今天辛苦了。"]
        assert all(
            frame["payload"]["message_id"] == result.message_id
            for frame in websocket.frames
            if frame["type"] == "chat.delta"
        )

        done_frames = [
            frame
            for frame in websocket.frames
            if frame["type"] == "chat.done"
        ]
        assert len(done_frames) == 1
        assert done_frames[0]["payload"] == {
            "message_id": result.message_id,
            "clean_text": result.clean_text,
            "mood": "happy",
            "action": "bow",
        }

        rows = await db.fetchall(
            "SELECT role, content, clean_text, mood, action "
            "FROM messages ORDER BY rowid"
        )
        assert [row["role"] for row in rows] == ["user", "assistant"]
        assert rows[0]["content"] == "我回来了"
        assert rows[0]["clean_text"] == "我回来了"
        assert rows[1]["content"] == (
            "[mood:happy][action:bow]欢迎回来，主人！ 今天辛苦了。"
        )
        assert rows[1]["clean_text"] == "欢迎回来，主人！ 今天辛苦了。"
        assert rows[1]["mood"] == "happy"
        assert rows[1]["action"] == "bow"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_cancel_current_stops_stream_and_persists_partial_text(
    tmp_path: Path,
) -> None:
    slow_llm = SlowFakeLLM(
        ["[mood:happy][action:none]第一段"],
    )
    orchestrator, db, _, _, ws_manager, _ = await _setup(
        tmp_path,
        slow_llm,
    )
    websocket = FakeWebSocket()
    await ws_manager.connect(websocket, client_id="c1")
    try:
        task = orchestrator.schedule_user_message(
            "讲个故事",
            "web_voice",
        )
        await _wait_for_frame(websocket.frames, "chat.delta")

        assert orchestrator.cancel_current("main") is True
        with pytest.raises(asyncio.CancelledError):
            await task

        assert slow_llm.closed.is_set()
        done_frame = await _wait_for_frame(
            websocket.frames,
            "chat.done",
        )
        done = done_frame["payload"]
        assert done["cancelled"] is True
        assert done["clean_text"] == "第一段"
        assert done["mood"] == "happy"
        assert done["action"] == "none"

        rows = await db.fetchall(
            "SELECT role, content, clean_text, mood, action "
            "FROM messages ORDER BY rowid"
        )
        assert [row["role"] for row in rows] == ["user", "assistant"]
        assert rows[1]["clean_text"] == "第一段"
        assert rows[1]["content"].endswith("第一段")
        assert rows[1]["mood"] == "happy"
        assert rows[1]["action"] == "none"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_system_prompt_cache_is_stable_and_time_is_on_user_message(
    tmp_path: Path,
) -> None:
    clock = [
        datetime(
            2026,
            12,
            29,
            16,
            9,
            tzinfo=timezone(timedelta(hours=8)),
        )
    ]
    fake_llm = FakeLLM(
        [
            [
                LLMDelta(
                    content="[mood:happy][action:wave]好的。"
                ),
            ],
            [
                LLMDelta(
                    content="[mood:normal][action:none]嗯。"
                ),
            ],
        ]
    )
    orchestrator, db, _, memory_service, _, _ = await _setup(
        tmp_path,
        fake_llm,
        now_fn=lambda: clock[0],
    )
    try:
        await memory_service.save_memory(
            "preference",
            "喜欢红茶",
            importance=5,
        )
        await memory_service.save_memory(
            "habit",
            "早上七点起床",
            importance=2,
        )
        await orchestrator.handle_user_message("第一句", "web_voice")
        clock[0] = clock[0] + timedelta(minutes=7)
        await orchestrator.handle_user_message("第二句", "web_voice")

        first_messages = fake_llm.calls[0]["messages"]
        second_messages = fake_llm.calls[1]["messages"]
        system_first = first_messages[0]["content"]
        system_second = second_messages[0]["content"]
        assert system_first == system_second
        assert (
            re.search(
                r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}",
                system_first,
            )
            is None
        )
        assert "当前时间" not in system_first
        assert "喜欢红茶" in system_first
        assert "早上七点起床" in system_first
        assert system_first.index("喜欢红茶") < system_first.index(
            "早上七点起床"
        )
        card = orchestrator.persona.card
        web_instruction = (
            card.channel_styles.web_voice.instruction.strip()
        )
        assert web_instruction not in system_first

        first_user = [
            message
            for message in first_messages
            if message["role"] == "user"
        ][-1]["content"]
        second_user = [
            message
            for message in second_messages
            if message["role"] == "user"
        ][-1]["content"]
        assert first_user.startswith(
            "[当前时间: 2026-12-29 周二 16:09 | 通道: web_voice]"
        )
        assert first_user.endswith("第一句")
        assert web_instruction in first_user
        assert "[通道指令]" in first_user
        assert second_user.startswith(
            "[当前时间: 2026-12-29 周二 16:16 | 通道: web_voice]"
        )
        assert second_user.endswith("第二句")

        rows = await db.fetchall(
            "SELECT content FROM messages "
            "WHERE role = 'user' ORDER BY rowid"
        )
        assert [row["content"] for row in rows] == ["第一句", "第二句"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_system_prompt_is_byte_stable_across_channels_with_vision(
    tmp_path: Path,
) -> None:
    fake_llm = FakeLLM(
        [
            [LLMDelta(content="[mood:normal][action:none]好的。")],
            [LLMDelta(content="[mood:pout][action:remind]起来活动一下。")],
        ]
    )
    orchestrator, db, _, memory_service, _, _ = await _setup(
        tmp_path,
        fake_llm,
    )
    try:
        await memory_service.save_memory(
            "preference",
            "喜欢红茶",
            importance=5,
        )
        await orchestrator.handle_user_message("第一句", "web_voice")
        orchestrator.vision_context = (
            "画面观察：桌上有一杯红茶，屋里已关灯。"
        )
        await orchestrator.handle_user_message(
            "主动提醒",
            "proactive_alert",
        )

        web_messages = fake_llm.calls[0]["messages"]
        proactive_messages = fake_llm.calls[1]["messages"]
        web_system = web_messages[0]["content"]
        proactive_system = proactive_messages[0]["content"]
        vision_text = "画面观察：桌上有一杯红茶，屋里已关灯。"
        assert web_system == proactive_system
        assert "通道指令" not in web_system
        assert vision_text not in web_system

        card = orchestrator.persona.card
        web_user = [
            message["content"]
            for message in web_messages
            if message["role"] == "user"
        ][-1]
        proactive_user = [
            message["content"]
            for message in proactive_messages
            if message["role"] == "user"
        ][-1]
        assert card.channel_styles.web_voice.instruction.strip() in web_user
        assert (
            card.channel_styles.proactive_alert.instruction.strip()
            in proactive_user
        )
        assert vision_text in proactive_user
        assert vision_text not in web_user
        assert web_user.startswith("[当前时间: ")
        assert proactive_user.startswith("[当前时间: ")
        assert "| 通道: web_voice]" in web_user
        assert "| 通道: proactive_alert]" in proactive_user
        assert web_user.endswith("第一句")
        assert proactive_user.endswith("主动提醒")
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_tool_loop_runs_harness_and_memory_tools(
    tmp_path: Path,
) -> None:
    fake_llm = FakeLLM(
        [
            [
                LLMDelta(
                    tool_call_id="call_save",
                    tool_name="memory_save",
                    arguments_delta='{"category":"preference",',
                    index=0,
                ),
                LLMDelta(
                    tool_call_id="call_save",
                    tool_name="memory_save",
                    arguments_delta=(
                        '"content":"主人喜欢红茶","importance":4}'
                    ),
                    index=0,
                ),
                LLMDelta(
                    tool_call_id="call_overview",
                    tool_name="system_get_overview",
                    arguments_delta="{}",
                    index=1,
                ),
            ],
            [
                LLMDelta(
                    tool_call_id="call_search",
                    tool_name="memory_search",
                    arguments_delta='{"query":"红茶"}',
                    index=0,
                ),
                LLMDelta(
                    tool_call_id="call_forget",
                    tool_name="memory_forget",
                    arguments_delta=(
                        '{"memory_id_or_keyword":"红茶"}'
                    ),
                    index=1,
                ),
            ],
            [
                LLMDelta(
                    content="[mood:happy][action:note]已经记好啦。"
                ),
            ],
        ]
    )
    orchestrator, db, _, _, ws_manager, registry = await _setup(
        tmp_path,
        fake_llm,
    )
    websocket = FakeWebSocket()
    await ws_manager.connect(websocket, client_id="c1")
    try:
        result = await orchestrator.handle_user_message(
            "记住我喜欢红茶",
            "web_text",
        )
        assert result is not None
        assert result.clean_text == "已经记好啦。"
        assert result.tool_rounds == 2

        tools = fake_llm.calls[0]["tools"] or []
        names = {tool["function"]["name"] for tool in tools}
        assert {
            "system_get_overview",
            "memory_save",
            "memory_search",
            "memory_forget",
        } <= names
        assert registry.effective_risk("memory_save") is RiskLevel.L2
        assert registry.effective_risk("memory_search") is RiskLevel.L1
        assert registry.effective_risk("memory_forget") is RiskLevel.L2

        memory_row = await db.fetchone(
            "SELECT content, enabled FROM memories WHERE content = ?",
            ("主人喜欢红茶",),
        )
        assert memory_row is not None
        assert memory_row["enabled"] == 0

        logs = await db.fetchall(
            "SELECT tool_name, plugin_id, risk_level, status "
            "FROM tool_audit_logs ORDER BY rowid"
        )
        assert [row["tool_name"] for row in logs] == [
            "memory_save",
            "system_get_overview",
            "memory_search",
            "memory_forget",
        ]
        assert all(row["status"] == "succeeded" for row in logs)
        assert logs[0]["risk_level"] == "L2"
        assert logs[1]["risk_level"] == "L1"

        status_payloads = [
            frame["payload"]
            for frame in websocket.frames
            if frame["type"] == "tool.status"
        ]
        assert sum(
            1
            for payload in status_payloads
            if payload["status"] == "running"
        ) == 4
        assert sum(
            1
            for payload in status_payloads
            if payload["status"] == "succeeded"
        ) == 4

        round_two_tools = [
            message
            for message in fake_llm.calls[1]["messages"]
            if message["role"] == "tool"
        ]
        assert len(round_two_tools) == 2
        assert "主人喜欢红茶" in round_two_tools[0]["content"]
        assert "cpu_percent" in round_two_tools[1]["content"]

        round_three_tools = [
            message
            for message in fake_llm.calls[2]["messages"]
            if message["role"] == "tool"
        ][-2:]
        search_result = json.loads(
            round_three_tools[0]["content"]
        )
        assert search_result["count"] == 1
        assert (
            search_result["memories"][0]["content"] == "主人喜欢红茶"
        )
        forget_result = json.loads(
            round_three_tools[1]["content"]
        )
        assert forget_result["disabled"] == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_memory_service_orders_searches_and_forgets(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "maid.db")
    await db.initialize()
    service = MemoryService(db, timezone="Asia/Shanghai")
    try:
        first = await service.save_memory(
            "preference",
            "喜欢红茶",
            importance=4,
        )
        second = await service.save_memory(
            "habit",
            "早上七点起床",
            importance=5,
        )
        memories = await service.get_enabled_memories()
        assert [memory["id"] for memory in memories] == [
            second["id"],
            first["id"],
        ]
        found = await service.search_memories("红茶")
        assert [memory["id"] for memory in found] == [first["id"]]

        deleted = await service.forget_memory(first["id"])
        assert deleted["deleted"] == 1
        assert await service.search_memories("红茶") == []

        disabled = await service.forget_memory("起床")
        assert disabled["disabled"] == 1
        row = await db.fetchone(
            "SELECT enabled FROM memories WHERE id = ?",
            (second["id"],),
        )
        assert row is not None
        assert row["enabled"] == 0
        assert await service.get_enabled_memories() == []
        lines = service.format_memory_context([second])
        assert "早上七点起床" in lines[0]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_harness_overview_reads_psu_and_stays_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sys_root = tmp_path / "sys"
    hwmon = sys_root / "class" / "hwmon" / "hwmon0"
    hwmon.mkdir(parents=True)
    (hwmon / "name").write_text("corsairpsu\n", encoding="ascii")
    (hwmon / "power1_input").write_text(
        "234500000\n",
        encoding="ascii",
    )
    rootfs = tmp_path / "rootfs"
    rootfs.mkdir()
    settings = _settings(
        tmp_path,
        host_sys=sys_root,
        host_rootfs=rootfs,
    )
    fake_psutil = SimpleNamespace(
        cpu_percent=lambda interval=None: 18.4,
        virtual_memory=lambda: SimpleNamespace(
            total=32 * 1024**3,
            used=14 * 1024**3,
            available=18 * 1024**3,
            percent=44.3,
        ),
        disk_usage=lambda path: SimpleNamespace(
            free=215 * 1024**3,
            total=500 * 1024**3,
            used=285 * 1024**3,
        ),
        boot_time=lambda: 1000.0,
        sensors_temperatures=lambda: {
            "coretemp": [SimpleNamespace(current=48.5)]
        },
    )
    monkeypatch.setattr(harness_plugin, "psutil", fake_psutil)

    plugin = HarnessPlugin(settings)
    overview = await plugin.system_get_overview()
    assert overview["cpu_percent"] == 18.4
    assert overview["cpu_temp_c"] == 48.5
    assert overview["memory_used_gb"] == 14.0
    assert overview["memory_total_gb"] == 32.0
    assert overview["memory_percent"] == 44.3
    assert overview["disk_free_gb"] == 215.0
    assert overview["psu_power_watts"] == 234.5
    assert overview["uptime_seconds"] > 0
    assert "sampled_at" in overview

    empty_sys = tmp_path / "empty_sys"
    (empty_sys / "class").mkdir(parents=True)
    empty_plugin = HarnessPlugin(
        _settings(tmp_path, host_sys=empty_sys)
    )
    empty_overview = await empty_plugin.system_get_overview()
    assert empty_overview["psu_power_watts"] is None

    registry = ToolRegistry()
    plugin.register(registry)
    for name in (
        "system_get_overview",
        "system_get_gpu_status",
        "system_check_services",
    ):
        assert registry.effective_risk(name) is RiskLevel.L1
        definition = registry.get(name)
        assert definition is not None
        assert definition.plugin_id == "harness"

    source = Path(harness_plugin.__file__).read_text(encoding="utf-8")
    assert "subprocess" not in source
    assert "os.system" not in source
    assert "shell=True" not in source
    assert "eval(" not in source


@pytest.mark.asyncio
async def test_harness_gpu_multi_card_and_graceful_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plugin = HarnessPlugin(_settings(tmp_path))

    class FakeNvml:
        NVML_TEMPERATURE_GPU = 0

        def __init__(self) -> None:
            self.initialized = False

        def nvmlInit(self) -> None:
            self.initialized = True

        def nvmlShutdown(self) -> None:
            self.initialized = False

        def nvmlDeviceGetCount(self) -> int:
            return 2

        def nvmlDeviceGetHandleByIndex(self, index: int) -> str:
            return f"gpu-{index}"

        def nvmlDeviceGetName(self, handle: str) -> bytes:
            return handle.encode()

        def nvmlDeviceGetTemperature(
            self,
            handle: str,
            sensor: int,
        ) -> int:
            del sensor
            return 40 + int(handle[-1])

        def nvmlDeviceGetMemoryInfo(
            self,
            handle: str,
        ) -> SimpleNamespace:
            del handle
            return SimpleNamespace(
                total=24576 * 1024**2,
                used=8192 * 1024**2,
            )

        def nvmlDeviceGetUtilizationRates(
            self,
            handle: str,
        ) -> SimpleNamespace:
            return SimpleNamespace(gpu=10 + int(handle[-1]))

    monkeypatch.setattr(harness_plugin, "pynvml", FakeNvml())
    status = await plugin.system_get_gpu_status()
    assert status["available"] is True
    assert len(status["gpus"]) == 2
    assert status["gpus"][0]["name"] == "gpu-0"
    assert status["gpus"][1]["temp_c"] == 41
    assert status["gpus"][0]["vram_used_mb"] == 8192
    assert status["gpus"][0]["vram_total_mb"] == 24576
    assert status["gpus"][0]["utilization_pct"] == 10

    metrics = await plugin.collect_metrics()
    assert metrics["gpu"]["available"] is True
    assert metrics["gpu"]["name"] == "gpu-0"

    monkeypatch.setattr(harness_plugin, "pynvml", None)
    unavailable = await plugin.system_get_gpu_status()
    assert unavailable["available"] is False
    assert unavailable["gpus"] == []
    assert (
        unavailable["reason"]
        == "No NVIDIA GPU exposed to container"
    )


@pytest.mark.asyncio
async def test_harness_services_uses_read_only_docker_proxy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        status_code = 200

        def json(self) -> list[dict[str, Any]]:
            return [
                {
                    "Names": ["/maid-web"],
                    "State": "running",
                    "Status": "Up 2 hours (healthy)",
                    "Labels": {
                        "com.docker.compose.service": "maid-web"
                    },
                    "Env": ["SECRET=do-not-expose"],
                },
                {
                    "Names": ["/maid-db"],
                    "State": "exited",
                    "Status": "Exited (0)",
                    "Labels": {
                        "com.docker.compose.service": "db"
                    },
                },
            ]

    requests: list[tuple[Any, ...]] = []

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            requests.append(("init", kwargs))

        async def __aenter__(self) -> FakeClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            del args
            return False

        async def get(
            self,
            url: str,
            params: dict[str, Any] | None = None,
        ) -> FakeResponse:
            requests.append(("get", url, params))
            return FakeResponse()

    monkeypatch.setattr(
        harness_plugin.httpx,
        "AsyncClient",
        FakeClient,
    )
    plugin = HarnessPlugin(
        _settings(
            tmp_path,
            docker_proxy_url="http://docker-proxy:2375",
        )
    )
    result = await plugin.system_check_services(["maid-web"])
    assert result["available"] is True
    assert result["services"] == [
        {
            "name": "maid-web",
            "status": "running",
            "health": "healthy",
        }
    ]
    assert requests[-1] == (
        "get",
        "http://docker-proxy:2375/containers/json",
        {"all": 1},
    )

    all_services = await plugin.system_check_services()
    assert {
        item["name"] for item in all_services["services"]
    } == {"maid-web", "maid-db"}
    assert all(
        set(item) == {"name", "status", "health"}
        for item in all_services["services"]
    )

    unavailable = await HarnessPlugin(
        _settings(tmp_path, docker_proxy_url="")
    ).system_check_services()
    assert unavailable["available"] is False
    assert unavailable["services"] == []


@pytest.mark.asyncio
async def test_idle_ai_stops_for_eco_sleep_and_resumes(
    tmp_path: Path,
) -> None:
    del tmp_path
    ws_manager = WSManager()
    websocket = FakeWebSocket()
    await ws_manager.connect(
        websocket,
        client_id="web-1",
        eco_mode="active",
    )
    idle = IdleAI(ws_manager, rng=random.Random(0))

    first = await idle.run_once()
    assert first is not None
    assert first["speaking"] is False
    assert first["idle_target"] in {
        "window",
        "table",
        "cabinet",
        "bed",
    }
    assert len(websocket.frames) == 1
    assert websocket.frames[0]["type"] == "avatar.state"

    await ws_manager.set_eco_mode(
        "web-1",
        "eco_sleep",
        reason="tab_hidden",
    )
    assert ws_manager.has_active_visual_clients() is False
    assert ws_manager.active_visual_clients == 0
    frame_count = len(websocket.frames)
    assert await idle.run_once() is None
    assert len(websocket.frames) == frame_count
    assert idle.skipped_ticks == 1

    await ws_manager.set_eco_mode(
        "web-1",
        "active",
        reason="manual",
    )
    assert ws_manager.has_active_visual_clients() is True
    resumed = await idle.run_once()
    assert resumed is not None
    assert len(websocket.frames) == frame_count + 1
    assert websocket.frames[-1]["type"] == "avatar.state"
    assert idle.emitted_ticks == 2


@pytest.mark.asyncio
async def test_l3_tool_rejects_and_approves_and_times_out(
    tmp_path: Path,
) -> None:
    executed: list[dict[str, Any]] = []

    async def send_handler(
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        executed.append(dict(arguments))
        return {"sent": True, "text": arguments["text"]}

    def register_extra(registry: ToolRegistry) -> None:
        registry.register(
            ToolDefinition(
                name="test_send_message",
                plugin_id="test",
                description="Test L3 tool",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "text": {
                            "type": "string",
                            "minLength": 1,
                        }
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L3,
                handler=send_handler,
                display_label="正在发送消息...",
            )
        )

    tool_call = LLMDelta(
        tool_call_id="call_send",
        tool_name="test_send_message",
        arguments_delta='{"text":"hello"}',
        index=0,
    )
    fake_llm = FakeLLM(
        [
            [tool_call],
            [
                LLMDelta(
                    content="[mood:pout][action:none]好哒，已取消～"
                ),
            ],
        ]
    )
    orchestrator, db, _, _, ws_manager, _ = await _setup(
        tmp_path,
        fake_llm,
        extra_tools=register_extra,
    )
    websocket = FakeWebSocket()
    await ws_manager.connect(websocket, client_id="c1")
    try:
        task = asyncio.create_task(
            orchestrator.handle_user_message("发消息", "web_voice")
        )
        audit_id = await _wait_pending(orchestrator)
        confirm_frames = [
            frame["payload"]
            for frame in websocket.frames
            if frame["type"] == "tool.confirm_request"
        ]
        assert len(confirm_frames) == 1
        confirm_request = confirm_frames[0]
        assert confirm_request["audit_id"] == audit_id
        assert confirm_request["tool_name"] == "test_send_message"
        assert confirm_request["plugin_id"] == "test"
        assert confirm_request["arguments"] == {"text": "hello"}
        assert confirm_request["expires_in_sec"] == 120

        audit_row = await db.fetchone(
            "SELECT status, risk_level FROM tool_audit_logs "
            "WHERE id = ?",
            (audit_id,),
        )
        assert audit_row is not None
        assert audit_row["status"] == "pending_confirm"
        assert audit_row["risk_level"] == "L3"

        rejected_status = await orchestrator.resolve_tool_confirmation(
            audit_id,
            False,
        )
        assert rejected_status == "rejected"
        rejected_result = await task
        assert rejected_result is not None
        assert rejected_result.clean_text == "好哒，已取消～"
        assert executed == []
        audit_row = await db.fetchone(
            "SELECT status FROM tool_audit_logs WHERE id = ?",
            (audit_id,),
        )
        assert audit_row is not None
        assert audit_row["status"] == "rejected"
        rejection_tool_message = fake_llm.calls[1]["messages"][-1]
        assert rejection_tool_message["role"] == "tool"
        rejection_payload = json.loads(
            rejection_tool_message["content"]
        )
        assert rejection_payload["status"] == "rejected_by_user"

        fake_llm.turns.extend(
            [
                [tool_call],
                [
                    LLMDelta(
                        content=(
                            "[mood:happy][action:note]已经发送啦。"
                        )
                    ),
                ],
            ]
        )
        executed.clear()
        task = asyncio.create_task(
            orchestrator.handle_user_message("再发一次", "web_voice")
        )
        audit_id = await _wait_pending(orchestrator)
        approved_status = await orchestrator.resolve_tool_confirmation(
            audit_id,
            True,
        )
        assert approved_status == "approved"
        approved_result = await task
        assert approved_result is not None
        assert approved_result.clean_text == "已经发送啦。"
        assert executed == [{"text": "hello"}]
        audit_row = await db.fetchone(
            "SELECT status FROM tool_audit_logs WHERE id = ?",
            (audit_id,),
        )
        assert audit_row is not None
        assert audit_row["status"] == "succeeded"
        statuses = [
            frame["payload"]["status"]
            for frame in websocket.frames
            if frame["type"] == "tool.status"
            and frame["payload"]["audit_id"] == audit_id
        ]
        assert statuses == ["running", "succeeded"]

        # Timeout path: no confirmation arrives, the turn still finishes.
        timeout_llm = FakeLLM(
            [
                [tool_call],
                [
                    LLMDelta(
                        content=(
                            "[mood:pout][action:none]好哒，已取消～"
                        )
                    ),
                ],
            ]
        )
        timeout_orchestrator, timeout_db, _, _, _, _ = await _setup(
            tmp_path / "timeout",
            timeout_llm,
            confirm_timeout_s=0.05,
            extra_tools=register_extra,
        )
        try:
            timeout_result = await timeout_orchestrator.handle_user_message(
                "发消息",
                "web_voice",
            )
            assert timeout_result is not None
            assert timeout_result.clean_text == "好哒，已取消～"
            timeout_audit = await timeout_db.fetchone(
                "SELECT status, error_message FROM tool_audit_logs"
            )
            assert timeout_audit is not None
            assert timeout_audit["status"] == "rejected"
            assert timeout_audit["error_message"] == "approval timed out"
        finally:
            await timeout_db.close()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_cancel_current_releases_pending_l3_confirmation(
    tmp_path: Path,
) -> None:
    executed: list[dict[str, Any]] = []

    async def send_handler(
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        executed.append(dict(arguments))
        return {"sent": True}

    def register_extra(registry: ToolRegistry) -> None:
        registry.register(
            ToolDefinition(
                name="test_cancel_l3",
                plugin_id="test",
                description="Test cancellable L3 tool",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"}
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L3,
                handler=send_handler,
            )
        )

    tool_call = LLMDelta(
        tool_call_id="call_cancel_l3",
        tool_name="test_cancel_l3",
        arguments_delta='{"text":"hello"}',
        index=0,
    )
    fake_llm = FakeLLM([[tool_call]])
    orchestrator, db, _, _, ws_manager, _ = await _setup(
        tmp_path,
        fake_llm,
        extra_tools=register_extra,
    )
    websocket = FakeWebSocket()
    await ws_manager.connect(websocket, client_id="c1")
    try:
        task = orchestrator.schedule_user_message(
            "发消息",
            "web_voice",
        )
        audit_id = await _wait_pending(orchestrator)

        assert orchestrator.cancel_current("main") is True
        with pytest.raises(asyncio.CancelledError):
            await task

        assert orchestrator.pending_confirmation_ids == []
        assert executed == []
        audit_row = await db.fetchone(
            "SELECT status, error_message FROM tool_audit_logs "
            "WHERE id = ?",
            (audit_id,),
        )
        assert audit_row is not None
        assert audit_row["status"] == "cancelled"
        assert audit_row["error_message"] == "cancelled by user"

        done_frame = await _wait_for_frame(
            websocket.frames,
            "chat.done",
        )
        done = done_frame["payload"]
        assert done["cancelled"] is True
        assert done["clean_text"] == ""

        rows = await db.fetchall(
            "SELECT role FROM messages ORDER BY rowid"
        )
        assert [row["role"] for row in rows] == ["user"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_tool_loop_depth_limit(tmp_path: Path) -> None:
    executed: list[dict[str, Any]] = []

    async def ping_handler(
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        executed.append(dict(arguments))
        return {"ok": True}

    def register_extra(registry: ToolRegistry) -> None:
        registry.register(
            ToolDefinition(
                name="test_ping",
                plugin_id="test",
                description="Test L1 tool",
                parameters_schema={
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L1,
                handler=ping_handler,
            )
        )

    tool_call = LLMDelta(
        tool_call_id="call_ping",
        tool_name="test_ping",
        arguments_delta="{}",
        index=0,
    )
    fake_llm = FakeLLM(
        [[tool_call]] * (MAX_TOOL_ROUNDS + 1)
    )
    orchestrator, db, _, _, _, _ = await _setup(
        tmp_path,
        fake_llm,
        extra_tools=register_extra,
    )
    try:
        result = await orchestrator.handle_user_message(
            "ping",
            "web_voice",
        )
        assert result is not None
        assert len(executed) == MAX_TOOL_ROUNDS
        assert result.tool_rounds == MAX_TOOL_ROUNDS
        assert len(fake_llm.calls) == MAX_TOOL_ROUNDS
        audit_count = await db.fetchval(
            "SELECT COUNT(*) FROM tool_audit_logs"
        )
        assert audit_count == MAX_TOOL_ROUNDS
        assert result.clean_text != ""
    finally:
        await db.close()


def test_rest_end_to_end_contract(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    fake_llm = FakeLLM(
        [
            [
                LLMDelta(
                    content="[mood:happy][action:wave]你好呀。"
                ),
            ],
        ]
    )
    with TestClient(app) as client:
        app.state.orchestrator.llm_client = fake_llm
        response = client.post(
            "/api/chat/send",
            json={
                "text": "你好",
                "channel": "web_voice",
                "session_id": "main",
                "enable_tts": False,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "accepted"
        assert isinstance(body["message_id"], str)

        _wait_until(
            lambda: any(
                item["role"] == "assistant"
                for item in client.get(
                    "/api/chat/history"
                ).json()["items"]
            )
        )
        history = client.get(
            "/api/chat/history?session_id=main&limit=50"
        ).json()
        assert history["has_more"] is False
        items = history["items"]
        user_item = next(
            item for item in items
            if item["id"] == body["message_id"]
        )
        assert set(user_item) == {
            "id",
            "session_id",
            "channel",
            "role",
            "content",
            "clean_text",
            "mood",
            "action",
            "tool_name",
            "created_at",
        }
        assert user_item["role"] == "user"
        assert user_item["content"] == "你好"
        assert user_item["clean_text"] == "你好"
        assert user_item["channel"] == "web_voice"

        assistant = next(
            item for item in items if item["role"] == "assistant"
        )
        assert assistant["clean_text"] == "你好呀。"
        assert assistant["mood"] == "happy"
        assert assistant["action"] == "wave"
        assert assistant["content"].startswith(
            "[mood:happy][action:wave]"
        )

        metrics = client.get("/api/system/metrics")
        assert metrics.status_code == 200
        metric_body = metrics.json()
        assert {
            "cpu_percent",
            "cpu_temp_c",
            "memory_used_gb",
            "memory_total_gb",
            "memory_percent",
            "disk_free_gb",
            "gpu",
            "sampled_at",
        } <= set(metric_body)
        assert isinstance(metric_body["gpu"], dict)

        logs = client.get("/api/tools/logs?limit=50")
        assert logs.status_code == 200
        assert "items" in logs.json()

        missing = client.post(
            "/api/tools/confirm/not-a-real-audit",
            json={"approved": True},
        )
        assert missing.status_code == 404
        assert (
            missing.json()["error"]["code"]
            == "TOOL_CONFIRMATION_NOT_FOUND"
        )
        invalid = client.post(
            "/api/chat/send",
            json={"text": ""},
        )
        assert invalid.status_code == 422
        assert (
            invalid.json()["error"]["code"] == "VALIDATION_ERROR"
        )


def test_websocket_end_to_end_contract(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    fake_llm = FakeLLM(
        [
            [
                LLMDelta(
                    tool_call_id="call_overview",
                    tool_name="system_get_overview",
                    arguments_delta="{}",
                    index=0,
                ),
            ],
            [
                LLMDelta(
                    content=(
                        "[mood:happy][action:note]"
                        "内存很充裕，主人放心～"
                    )
                ),
            ],
        ]
    )
    with TestClient(app) as client:
        app.state.orchestrator.llm_client = fake_llm
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json(
                {
                    "type": "client.hello",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "client_id": "web-1",
                        "render_mode": "vrm",
                        "eco_mode": "active",
                    },
                }
            )
            websocket.send_json(
                {
                    "type": "ping",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {},
                }
            )
            assert websocket.receive_json()["type"] == "pong"
            assert app.state.ws_manager.get_client("web-1") is not None

            websocket.send_json(
                {
                    "type": "client.eco_state",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "eco_mode": "eco_sleep",
                        "reason": "tab_hidden",
                    },
                }
            )
            websocket.send_json(
                {
                    "type": "ping",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {},
                }
            )
            assert websocket.receive_json()["type"] == "pong"
            assert app.state.ws_manager.active_visual_clients == 0

            websocket.send_json(
                {
                    "type": "client.eco_state",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "eco_mode": "active",
                        "reason": "manual",
                    },
                }
            )
            websocket.send_json(
                {
                    "type": "ping",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {},
                }
            )
            assert websocket.receive_json()["type"] == "pong"
            assert app.state.ws_manager.active_visual_clients == 1

            websocket.send_json(
                {
                    "type": "chat.send",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "text": "看下服务器内存",
                        "channel": "web_voice",
                        "enable_tts": True,
                    },
                }
            )
            frames = []
            while True:
                frame = websocket.receive_json()
                frames.append(frame)
                if frame["type"] == "chat.done":
                    break

            types = [frame["type"] for frame in frames]
            assert "avatar.state" in types
            assert "tool.status" in types
            assert "chat.delta" in types
            assert types.index("avatar.state") < types.index("chat.delta")
            assert types.index("tool.status") < types.index("chat.delta")
            assert types.index("chat.delta") < types.index("chat.done")
            statuses = [
                frame["payload"]["status"]
                for frame in frames
                if frame["type"] == "tool.status"
            ]
            assert "running" in statuses
            assert "succeeded" in statuses
            done = frames[-1]["payload"]
            assert done["clean_text"] == "内存很充裕，主人放心～"
            assert done["mood"] == "happy"
            assert done["action"] == "note"
            deltas = [
                frame["payload"]["delta"]
                for frame in frames
                if frame["type"] == "chat.delta"
            ]
            assert "".join(deltas) == "内存很充裕，主人放心～"
            for frame in frames:
                assert {"type", "ts", "payload"} <= set(frame)
                assert isinstance(frame["ts"], str)


def test_rest_l3_confirmation_end_to_end(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    executed: list[dict[str, Any]] = []

    async def handler(
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        executed.append(dict(arguments))
        return {"sent": True, "text": arguments["text"]}

    with TestClient(app) as client:
        fake_llm = FakeLLM(
            [
                [
                    LLMDelta(
                        tool_call_id="call_l3",
                        tool_name="test_send_message",
                        arguments_delta='{"text":"hello"}',
                        index=0,
                    ),
                ],
                [
                    LLMDelta(
                        content=(
                            "[mood:happy][action:note]已经发送啦。"
                        )
                    ),
                ],
            ]
        )
        app.state.orchestrator.llm_client = fake_llm
        app.state.orchestrator.tool_registry.register(
            ToolDefinition(
                name="test_send_message",
                plugin_id="test",
                description="Test L3 tool",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"}
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L3,
                handler=handler,
            )
        )
        response = client.post(
            "/api/chat/send",
            json={
                "text": "发消息",
                "channel": "web_voice",
                "enable_tts": False,
            },
        )
        assert response.status_code == 200

        pending_ids = _wait_until(
            lambda: app.state.orchestrator.pending_confirmation_ids
        )
        audit_id = pending_ids[0]
        logs = client.get("/api/tools/logs?limit=10").json()["items"]
        pending = next(
            item for item in logs if item["id"] == audit_id
        )
        assert pending["status"] == "pending_confirm"
        assert pending["risk_level"] == "L3"

        confirm = client.post(
            f"/api/tools/confirm/{audit_id}",
            json={"approved": True},
        )
        assert confirm.status_code == 200
        assert confirm.json() == {
            "audit_id": audit_id,
            "status": "approved",
        }

        _wait_until(
            lambda: any(
                item["role"] == "assistant"
                for item in client.get(
                    "/api/chat/history"
                ).json()["items"]
            )
        )
        logs = client.get("/api/tools/logs?limit=10").json()["items"]
        finished = next(
            item for item in logs if item["id"] == audit_id
        )
        assert finished["status"] == "succeeded"
        assert executed == [{"text": "hello"}]
        assistant = next(
            item for item in client.get(
                "/api/chat/history"
            ).json()["items"]
            if item["role"] == "assistant"
        )
        assert assistant["clean_text"] == "已经发送啦。"


def test_websocket_tool_confirm_reply_end_to_end(
    tmp_path: Path,
) -> None:
    app = create_app(_settings(tmp_path))
    executed: list[dict[str, Any]] = []

    async def handler(
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        executed.append(dict(arguments))
        return {"sent": True, "text": arguments["text"]}

    with TestClient(app) as client:
        fake_llm = FakeLLM(
            [
                [
                    LLMDelta(
                        tool_call_id="call_l3",
                        tool_name="test_send_message",
                        arguments_delta='{"text":"hello"}',
                        index=0,
                    ),
                ],
                [
                    LLMDelta(
                        content=(
                            "[mood:happy][action:note]已经发送啦。"
                        )
                    ),
                ],
            ]
        )
        app.state.orchestrator.llm_client = fake_llm
        app.state.orchestrator.tool_registry.register(
            ToolDefinition(
                name="test_send_message",
                plugin_id="test",
                description="Test L3 tool",
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "text": {"type": "string"}
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L3,
                handler=handler,
            )
        )
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json(
                {
                    "type": "client.hello",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "client_id": "web-1",
                        "render_mode": "vrm",
                        "eco_mode": "active",
                    },
                }
            )
            websocket.send_json(
                {
                    "type": "chat.send",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "text": "发消息",
                        "channel": "web_voice",
                        "enable_tts": False,
                    },
                }
            )
            audit_id = _wait_until(
                lambda: app.state.orchestrator.pending_confirmation_ids
            )[0]
            websocket.send_json(
                {
                    "type": "tool.confirm_reply",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "audit_id": audit_id,
                        "approved": True,
                    },
                }
            )
            frames = []
            while True:
                frame = websocket.receive_json()
                frames.append(frame)
                if frame["type"] == "chat.done":
                    break
            assert executed == [{"text": "hello"}]
            assert any(
                frame["type"] == "tool.status"
                and frame["payload"]["audit_id"] == audit_id
                and frame["payload"]["status"] == "succeeded"
                for frame in frames
            )
            done = frames[-1]["payload"]
            assert done["clean_text"] == "已经发送啦。"


def test_websocket_chat_cancel_and_ping_during_generation(
    tmp_path: Path,
) -> None:
    app = create_app(_settings(tmp_path))
    slow_llm = SlowFakeLLM(
        [
            "[mood:happy][action:none]第一段",
            "[mood:happy][action:none]第二段",
        ]
    )
    with TestClient(app) as client:
        app.state.orchestrator.llm_client = slow_llm
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json(
                {
                    "type": "client.hello",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "client_id": "web-cancel-1",
                        "render_mode": "live2d",
                        "eco_mode": "active",
                    },
                }
            )
            websocket.send_json(
                {
                    "type": "chat.send",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "text": "讲个故事",
                        "channel": "web_voice",
                        "enable_tts": False,
                    },
                }
            )
            while True:
                frame = websocket.receive_json()
                if frame["type"] == "chat.delta":
                    break

            websocket.send_json(
                {
                    "type": "ping",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {},
                }
            )
            while True:
                frame = websocket.receive_json()
                if frame["type"] == "pong":
                    break

            websocket.send_json(
                {
                    "type": "chat.cancel",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {},
                }
            )
            while True:
                frame = websocket.receive_json()
                if frame["type"] == "chat.done":
                    done = frame["payload"]
                    break
            assert done["cancelled"] is True
            assert done["clean_text"] == "第一段"
            assert slow_llm.closed.is_set()
            _wait_until(
                lambda: app.state.orchestrator.background_task_count == 0
            )

            websocket.send_json(
                {
                    "type": "chat.send",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "text": "再讲一个",
                        "channel": "web_voice",
                        "enable_tts": False,
                    },
                }
            )
            while True:
                frame = websocket.receive_json()
                if frame["type"] == "chat.delta":
                    break

            response = client.post(
                "/api/chat/cancel",
                json={"session_id": "main"},
            )
            assert response.status_code == 200
            assert response.json()["status"] == "cancelled"

            while True:
                frame = websocket.receive_json()
                if frame["type"] == "chat.done":
                    done = frame["payload"]
                    break
            assert done["cancelled"] is True
            assert done["clean_text"] == "第二段"
