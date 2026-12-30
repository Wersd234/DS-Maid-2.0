"""T16 tests: L2 vision guard, proactive triggers, DND and persistent cooldown."""

from __future__ import annotations

import builtins
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.agent.llm_client import LLMClient
from app.agent.proactive_engine import ProactiveEngine
from app.config import Settings
from app.core.database import Database
from app.main import create_app
from app.tools.proactive_plugin import ProactivePlugin
from app.tools.registry import RiskLevel, ToolRegistry

SYDNEY = ZoneInfo("Australia/Sydney")


class _FakeLLM:
    def __init__(
        self,
        *,
        text: str = "坐在书桌前专注看屏幕，屋里已关灯。",
        error: Exception | None = None,
    ) -> None:
        self.text = text
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def complete(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        max_tokens: int | None = None,
        timeout: float | None = None,
    ) -> Any:
        self.calls.append(
            {
                "model": model,
                "max_tokens": max_tokens,
                "timeout": timeout,
                "messages": messages,
            }
        )
        if self.error is not None:
            raise self.error
        return SimpleNamespace(text=self.text)


class _FakeVision:
    def __init__(
        self,
        *,
        present: bool | None = True,
        infrared: bool = False,
        jpeg: bytes | None = b"\xff\xd8\xff\xe0fake-jpeg",
        enabled: bool = True,
    ) -> None:
        self.present = present
        self.infrared = infrared
        self.jpeg = jpeg
        self.enabled = enabled

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "user_present": self.present,
            "is_infrared_night": self.infrared,
        }

    def get_latest_frame_jpeg(self) -> bytes | None:
        return self.jpeg


class _FakeStore:
    def __init__(
        self,
        *,
        chat_model: str = "glm-5.3-flash",
        vision_model: str = "follow_active",
        cooldown: int = 60,
    ) -> None:
        self.llm = {
            "chat_model": chat_model,
            "vision_model": vision_model,
        }
        self.vision = {"cooldown_minutes": cooldown}

    async def get_llm_runtime(self) -> dict[str, Any]:
        return dict(self.llm)

    async def get_vision_runtime(self) -> dict[str, Any]:
        return dict(self.vision)


class _FakeWs:
    def __init__(self, active: int = 1) -> None:
        self.active_visual_clients = active


class _FakeOrchestrator:
    def __init__(self, text: str = "别一直坐着啦，起来活动一下嘛。") -> None:
        self.vision_context: str | None = None
        self.llm_client: Any = None
        self.text = text
        self.calls: list[dict[str, Any]] = []

    async def handle_user_message(
        self,
        text: str,
        channel: str,
        *,
        session_id: str = "main",
        enable_tts: bool = False,
    ) -> Any:
        self.calls.append(
            {
                "text": text,
                "channel": channel,
                "session_id": session_id,
                "enable_tts": enable_tts,
                "vision_context": self.vision_context,
            }
        )
        return SimpleNamespace(clean_text=self.text)


class _MutableNow:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs: Any) -> None:
        self.value = self.value + timedelta(**kwargs)


async def _make_db(tmp_path: Path) -> Database:
    db = Database(tmp_path / "proactive.db")
    await db.initialize()
    return db


def _engine(
    db: Database,
    *,
    llm: Any | None = None,
    vision: Any | None = None,
    ws: Any | None = None,
    orchestrator: Any | None = None,
    store: Any | None = None,
    now_fn: Any | None = None,
    tz: str = "Australia/Sydney",
    app_state: Any | None = None,
    cooldown_minutes: int | None = 60,
) -> ProactiveEngine:
    return ProactiveEngine(
        db=db,
        settings=Settings(_env_file=None, tz=tz),
        vision_pipeline=vision or _FakeVision(),
        llm_client=llm or _FakeLLM(),
        orchestrator=orchestrator,
        ws_manager=ws or _FakeWs(),
        settings_store=store or _FakeStore(),
        app_state=app_state,
        now_fn=now_fn,
        tz=tz,
        cooldown_minutes=cooldown_minutes,
    )


@pytest.mark.asyncio
async def test_follow_active_uses_current_chat_model(tmp_path: Path) -> None:
    db = await _make_db(tmp_path)
    try:
        llm = _FakeLLM()
        store = _FakeStore(
            chat_model="glm-5.3-flash",
            vision_model="follow_active",
        )
        engine = _engine(db, llm=llm, store=store)
        text = await engine.describe_current_scene()
        assert text == "坐在书桌前专注看屏幕，屋里已关灯。"
        call = llm.calls[0]
        assert call["model"] == "glm-5.3-flash"
        assert call["model"] != "follow_active"
        assert call["max_tokens"] == 80
        assert call["timeout"] == 15.0
        content = call["messages"][0]["content"]
        assert any(
            item.get("type") == "image_url"
            and item["image_url"]["url"].startswith("data:image/jpeg;base64,")
            for item in content
        )

        store.llm["vision_model"] = "qwen-vl"
        await engine.describe_current_scene()
        assert llm.calls[1]["model"] == "qwen-vl"

        store.llm["vision_model"] = "follow_active"
        store.llm["chat_model"] = "deepseek-v4.1-1214"
        await engine.describe_current_scene()
        assert llm.calls[2]["model"] == "deepseek-v4.1-1214"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_llm_client_complete_per_request_model_override() -> None:
    class _Completions:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        async def create(self, **kwargs: Any) -> Any:
            self.calls.append(kwargs)
            message = SimpleNamespace(content="ok", tool_calls=None)
            choice = SimpleNamespace(message=message, finish_reason="stop")
            return SimpleNamespace(choices=[choice])

    completions = _Completions()
    fake_openai = SimpleNamespace(
        chat=SimpleNamespace(completions=completions)
    )
    client = LLMClient(
        base_url="",
        api_key="",
        model="glm-5.3-flash",
        client=fake_openai,
    )
    result = await client.complete(
        [{"role": "user", "content": "hi"}],
        model="vision-model-x",
        max_tokens=80,
        timeout=15.0,
    )
    assert result.text == "ok"
    request = completions.calls[0]
    assert request["model"] == "vision-model-x"
    assert request["max_tokens"] == 80
    assert request["timeout"] == 15.0


@pytest.mark.asyncio
async def test_vlm_failure_still_generates_pure_text_without_disk_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = await _make_db(tmp_path)
    try:
        vision = _FakeVision()
        llm = _FakeLLM(error=RuntimeError("vlm unavailable"))
        orchestrator = _FakeOrchestrator("别一直坐着啦，起来活动一下嘛。")
        engine = _engine(
            db,
            llm=llm,
            vision=vision,
            orchestrator=orchestrator,
        )

        def _forbid_write(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("unexpected disk write")

        original_open = builtins.open

        def guarded_open(
            file: Any,
            mode: str = "r",
            *args: Any,
            **kwargs: Any,
        ) -> Any:
            if any(flag in mode for flag in ("w", "a", "x", "+")):
                raise AssertionError("unexpected disk write")
            return original_open(file, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "write_bytes", _forbid_write)
        monkeypatch.setattr(builtins, "open", guarded_open)
        result = await engine.trigger(
            "sedentary",
            context={"continuous_sit_minutes": 60},
        )
        assert result.triggered is True
        assert result.text == "别一直坐着啦，起来活动一下嘛。"
        assert orchestrator.calls
        assert orchestrator.calls[0]["channel"] == "proactive_alert"
        assert "画面观察" not in orchestrator.calls[0]["vision_context"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_cooldown_persists_for_60_minutes_and_is_per_event(
    tmp_path: Path,
) -> None:
    db = await _make_db(tmp_path)
    try:
        now = _MutableNow(
            datetime(2026, 1, 1, 10, 0, tzinfo=SYDNEY)
        )
        orchestrator = _FakeOrchestrator()
        engine = _engine(
            db,
            orchestrator=orchestrator,
            now_fn=now,
        )
        first = await engine.trigger("sedentary", context={})
        assert first.triggered is True
        second = await engine.trigger("sedentary", context={})
        assert second.triggered is False
        assert second.reason == "cooldown"

        other = await engine.trigger(
            "hardware_alert",
            context={"alerts": ["GPU 86°C"]},
        )
        assert other.triggered is True

        restarted = _engine(
            db,
            orchestrator=orchestrator,
            now_fn=now,
        )
        still_cooling = await restarted.trigger("sedentary", context={})
        assert still_cooling.triggered is False
        assert still_cooling.reason == "cooldown"

        now.advance(minutes=61)
        after_cooldown = await restarted.trigger("sedentary", context={})
        assert after_cooldown.triggered is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_dnd_tool_silences_all_triggers_and_minutes_zero_clears(
    tmp_path: Path,
) -> None:
    db = await _make_db(tmp_path)
    try:
        now = _MutableNow(
            datetime(2026, 1, 1, 1, 0, tzinfo=SYDNEY)
        )
        vision = _FakeVision(present=True, infrared=True)
        orchestrator = _FakeOrchestrator()
        app_state = SimpleNamespace(dnd_until=None)
        engine = _engine(
            db,
            vision=vision,
            orchestrator=orchestrator,
            now_fn=now,
            app_state=app_state,
        )
        registry = ToolRegistry()
        ProactivePlugin(engine).register(registry)
        tool = registry.get("proactive_set_dnd")
        assert tool is not None
        assert tool.default_risk == RiskLevel.L2

        set_result = await tool.handler(
            {"minutes": 120, "reason": "focus"}
        )
        assert set_result["ok"] is True
        assert app_state.dnd_until is not None
        assert await engine.is_dnd_active() is True

        for event_type in (
            "sedentary",
            "user_returned",
            "late_night",
            "hardware_alert",
        ):
            result = await engine.trigger(event_type, context={})
            assert result.triggered is False
            assert result.reason == "dnd"
        late = await engine.check_late_night()
        assert late.reason == "dnd"
        metrics = await engine.handle_system_metrics(
            {"gpu_temp_c": 99.0}
        )
        assert metrics.reason == "dnd"
        returned = await engine.handle_user_returned(
            {"returned_after_minutes": 45}
        )
        assert returned.reason == "dnd"
        assert orchestrator.calls == []

        clear_result = await tool.handler({"minutes": 0})
        assert clear_result["ok"] is True
        assert clear_result["dnd_until"] is None
        assert app_state.dnd_until is None
        assert await engine.is_dnd_active() is False
        resumed = await engine.trigger("sedentary", context={})
        assert resumed.triggered is True
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_late_night_uses_sydney_timezone_and_infrared_context(
    tmp_path: Path,
) -> None:
    db = await _make_db(tmp_path)
    try:
        now = _MutableNow(
            datetime(2026, 1, 1, 1, 0, tzinfo=SYDNEY)
        )
        vision = _FakeVision(present=True, infrared=True)
        orchestrator = _FakeOrchestrator()
        engine = _engine(
            db,
            vision=vision,
            orchestrator=orchestrator,
            now_fn=now,
        )
        result = await engine.check_late_night()
        assert result.triggered is True
        assert result.event_type == "late_night"
        assert "01:00" in result.vision_context
        assert "屋里已关灯" in result.vision_context

        now.value = datetime(2026, 1, 1, 14, 0, tzinfo=SYDNEY)
        outside = await engine.check_late_night()
        assert outside.triggered is False
        assert outside.reason == "outside_window"
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_user_returned_threshold_and_gpu_hardware_alert(
    tmp_path: Path,
) -> None:
    db = await _make_db(tmp_path)
    try:
        orchestrator = _FakeOrchestrator()
        engine = _engine(db, orchestrator=orchestrator)
        short = await engine.handle_user_returned(
            {"returned_after_minutes": 29}
        )
        assert short.triggered is False
        assert short.reason == "return_too_short"

        long = await engine.handle_user_returned(
            {"returned_after_minutes": 30}
        )
        assert long.triggered is True
        assert long.event_type == "user_returned"

        cool = await engine.handle_system_metrics(
            {"gpu_temp_c": 84.9}
        )
        assert cool.triggered is False
        hot = await engine.handle_system_metrics(
            {"gpu_temp_c": 85.0}
        )
        assert hot.triggered is True
        assert hot.event_type == "hardware_alert"
    finally:
        await db.close()


def test_dnd_route_and_health_are_synchronised(tmp_path: Path) -> None:
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        character_cards_dir=tmp_path / "character_cards",
        assets_dir=tmp_path / "assets",
        models_cache_dir=tmp_path / "models_cache",
        default_llm_base_url="",
        default_llm_api_key="",
        default_llm_model="",
        enable_audio_wake=False,
        enable_vision=False,
    )
    app = create_app(settings)
    with TestClient(app) as client:
        assert app.state.proactive_engine is not None
        response = client.post(
            "/api/proactive/dnd",
            json={"minutes": 120},
        )
        assert response.status_code == 200
        deadline = response.json()["dnd_until"]
        assert deadline is not None
        assert app.state.dnd_until is not None
        health = client.get("/api/health")
        assert health.status_code == 200
        health_deadline = health.json()["dnd_until"]
        assert health_deadline is not None
        health_value = datetime.fromisoformat(
            health_deadline.replace("Z", "+00:00")
        )
        route_value = datetime.fromisoformat(deadline)
        assert health_value == route_value

        cleared = client.post(
            "/api/proactive/dnd",
            json={"minutes": 0},
        )
        assert cleared.status_code == 200
        assert cleared.json()["dnd_until"] is None
        assert app.state.dnd_until is None
        health = client.get("/api/health")
        assert health.json()["dnd_until"] is None
