"""T13 tests: echo gate, wake words, VAD/STT and follow-up state machine."""

from __future__ import annotations

import json
import struct
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.core.crypto import CredentialCipher
from app.core.database import Database
from app.core.settings_store import SettingsStore
from app.main import create_app
from app.media.audio_pipeline import (
    AudioPipeline,
    AudioPipelineConfig,
    match_wake_word,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class MockSTT:
    name = "mock"
    model_ready = True

    def __init__(self, texts: list[str]) -> None:
        self._texts = list(texts)
        self._lock = threading.Lock()
        self.call_count = 0

    def transcribe(self, pcm: bytes) -> str:
        del pcm
        with self._lock:
            self.call_count += 1
            if self._texts:
                return self._texts.pop(0)
            return ""


class FakeOrchestrator:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, dict[str, Any]]] = []

    def schedule_user_message(
        self,
        text: str,
        channel: str,
        session_id: str = "main",
        **kwargs: Any,
    ) -> None:
        self.calls.append((text, channel, session_id, kwargs))
        return None


def _speech_chunk() -> bytes:
    samples = [
        8000 if index % 2 == 0 else -8000
        for index in range(320)
    ]
    return struct.pack("<320h", *samples)


def _silence_chunk() -> bytes:
    return b"\x00\x00" * 320


def _feed_utterance(
    pipeline: AudioPipeline,
    *,
    speech_ms: int = 400,
    silence_ms: int = 900,
) -> bool:
    speech = _speech_chunk()
    silence = _silence_chunk()
    for _ in range(speech_ms // 20):
        pipeline.push_pcm(speech)
    for _ in range(silence_ms // 20):
        pipeline.push_pcm(silence)
    return pipeline.wait_until_idle(3.0)


def _settings(
    tmp_path: Path,
    *,
    enable_audio_wake: bool = False,
) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        character_cards_dir=tmp_path / "character_cards",
        assets_dir=tmp_path / "assets",
        models_cache_dir=tmp_path / "models_cache",
        default_llm_base_url="",
        default_llm_api_key="",
        default_llm_model="",
        enable_audio_wake=enable_audio_wake,
        enable_vision=False,
        hik_bridge_url="",
        hik_sdk_dir="",
    )


@pytest.fixture
def make_pipeline() -> Any:
    created: list[AudioPipeline] = []

    def _factory(
        stt_texts: list[str] | None = None,
        *,
        enabled: bool = True,
        clock: Callable[[], float] | None = None,
        inject_stt: bool = True,
    ) -> tuple[AudioPipeline, MockSTT | None, FakeOrchestrator, list[Any]]:
        stt = MockSTT(stt_texts or []) if inject_stt else None
        orchestrator = FakeOrchestrator()
        events: list[Any] = []
        pipeline = AudioPipeline(
            orchestrator=orchestrator,
            stt_backend=stt,
            clock=clock or (lambda: 0.0),
            event_publisher=lambda event_type, payload: events.append(
                (event_type, payload)
            ),
        )
        pipeline.start(
            AudioPipelineConfig(
                enabled=enabled,
                stt_backend="mock" if inject_stt else "sensevoice_onnx",
                stt_model_dir="/definitely/missing/audio-model",
                vad_backend="energy",
                vad_silence_ms=800,
                vad_speech_min_ms=300,
                followup_window_sec=10.0,
                echo_tail_ms=500,
                max_segment_sec=15.0,
            )
        )
        created.append(pipeline)
        return pipeline, stt, orchestrator, events

    yield _factory
    for pipeline in created:
        pipeline.stop()


def test_wake_word_homophones_and_case() -> None:
    match = match_wake_word("大肥鱼，明天有什么日程", ["大肥鱼"])
    assert match is not None
    assert match.wake_word == "大肥鱼"
    assert match.remainder == "明天有什么日程"
    assert match.pure_wake is False

    homophone = match_wake_word("大飞鱼 帮我看看", ["大肥鱼"])
    assert homophone is not None
    assert homophone.wake_word == "大肥鱼"
    assert homophone.remainder == "帮我看看"

    whale = match_wake_word("小金鱼", ["小鲸鱼"])
    assert whale is not None
    assert whale.pure_wake is True

    english = match_wake_word("DeepSeek 帮我", ["deepseek"])
    assert english is not None
    assert english.remainder == "帮我"

    assert match_wake_word("ads 测试", ["ds"]) is None


def test_echo_gate_drops_playback_and_tail(
    make_pipeline: Any,
) -> None:
    clock = FakeClock()
    pipeline, stt, orchestrator, events = make_pipeline(
        ["大肥鱼"],
        clock=clock,
    )
    assert stt is not None

    pipeline.set_tts_playing(True)
    assert _feed_utterance(pipeline)
    assert stt.call_count == 0
    assert pipeline.state == "echo_muted"

    pipeline.set_tts_playing(False)
    assert _feed_utterance(pipeline)
    assert stt.call_count == 0
    assert not any(
        event_type == "audio.wake"
        for event_type, _payload in events
    )

    clock.now = 0.6
    assert _feed_utterance(pipeline)
    assert stt.call_count == 1
    assert orchestrator.calls == []
    assert any(
        event_type == "audio.wake"
        for event_type, _payload in events
    )
    assert pipeline.state == "followup"


def test_pure_wake_enters_followup(make_pipeline: Any) -> None:
    pipeline, _stt, orchestrator, events = make_pipeline(["大肥鱼"])
    assert _feed_utterance(pipeline)
    assert orchestrator.calls == []
    wake = [
        payload
        for event_type, payload in events
        if event_type == "audio.wake"
    ]
    assert wake
    assert wake[0]["wake_word"] == "大肥鱼"
    assert wake[0]["pure_wake"] is True
    assert any(
        event_type == "audio.instant_reply"
        for event_type, _payload in events
    )
    assert any(
        event_type == "presence.update"
        for event_type, _payload in events
    )
    assert pipeline.state == "followup"


def test_one_shot_strips_wake_word_and_schedules_turn(
    make_pipeline: Any,
) -> None:
    pipeline, _stt, orchestrator, events = make_pipeline(
        ["大肥鱼，明天有什么日程"]
    )
    assert _feed_utterance(pipeline)
    assert orchestrator.calls
    text, channel, session_id, kwargs = orchestrator.calls[0]
    assert text == "明天有什么日程"
    assert channel == "web_voice"
    assert session_id == "main"
    assert kwargs["enable_tts"] is True
    assert any(
        event_type == "audio.wake"
        for event_type, _payload in events
    )
    assert pipeline.state == "followup"


def test_followup_direct_turn_and_timeout_sleep(
    make_pipeline: Any,
) -> None:
    clock = FakeClock()
    pipeline, stt, orchestrator, _events = make_pipeline(
        ["大肥鱼", "现在服务器温度多少", "随便聊聊"],
        clock=clock,
    )
    assert stt is not None
    assert _feed_utterance(pipeline)
    assert pipeline.state == "followup"
    assert orchestrator.calls == []

    assert _feed_utterance(pipeline)
    assert len(orchestrator.calls) == 1
    text, channel, _session_id, _kwargs = orchestrator.calls[0]
    assert text == "现在服务器温度多少"
    assert channel == "web_voice"
    assert pipeline.state == "followup"

    clock.now = 11.0
    assert pipeline.wait_for_state("sleeping", timeout=2.0)
    assert _feed_utterance(pipeline)
    assert len(orchestrator.calls) == 1
    assert stt.call_count == 3
    assert pipeline.state == "sleeping"


def test_disabled_and_missing_model_degrade(
    make_pipeline: Any,
) -> None:
    disabled, stt, _orchestrator, _events = make_pipeline(
        ["大肥鱼"],
        enabled=False,
    )
    assert disabled.get_status()["enabled"] is False
    assert disabled.get_status()["state"] == "disabled"
    assert _feed_utterance(disabled)
    assert stt is not None
    assert stt.call_count == 0

    manual = AudioPipeline(clock=lambda: 0.0)
    manual.start(
        AudioPipelineConfig(
            enabled=True,
            stt_backend="sensevoice_onnx",
            stt_model_dir="/definitely/missing/audio-model",
            vad_backend="energy",
        )
    )
    try:
        status = manual.get_status()
        assert status["enabled"] is True
        assert status["state"] == "standby"
        assert status["model_ready"] is False
    finally:
        manual.stop()


def test_health_reports_standby_when_model_missing(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path, enable_audio_wake=True)
    with TestClient(create_app(settings)) as client:
        response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["components"]["audio_wake"] == {
        "enabled": True,
        "state": "standby",
        "stt_backend": "sensevoice_onnx",
        "model_ready": False,
    }


def test_frontend_legacy_audio_fields_map_to_t13_fields(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    with TestClient(create_app(settings)) as client:
        response = client.put(
            "/api/settings/audio",
            json={
                "stt_provider": "faster-whisper",
                "echo_gate_ms": 700,
            },
        )
    assert response.status_code == 200
    body = response.json()
    assert body["stt_backend"] == "faster_whisper"
    assert body["echo_tail_ms"] == 700


@pytest.mark.asyncio
async def test_legacy_audio_row_migrates_canonical_fields(
    tmp_path: Path,
) -> None:
    db = Database(tmp_path / "maid.db")
    await db.initialize()
    try:
        cipher = CredentialCipher(key_file=tmp_path / ".master.key")
        store = SettingsStore(db, cipher, _settings(tmp_path))
        await db.execute(
            "INSERT INTO app_settings (section, config_json, updated_at) "
            "VALUES (?, ?, ?)",
            (
                "audio",
                json.dumps(
                    {
                        "wake_words": ["大肥鱼", "DS", "DeepSeek"],
                        "stt_provider": "faster-whisper",
                        "echo_gate_ms": 700,
                    },
                    ensure_ascii=False,
                ),
                "2026-01-01T00:00:00Z",
            ),
        )
        runtime = await store.get_audio_runtime()
    finally:
        await db.close()
    assert runtime["wake_words"] == [
        "大肥鱼",
        "小鲸鱼",
        "deepseek",
        "ds",
        "深汐",
    ]
    assert runtime["stt_backend"] == "faster_whisper"
    assert runtime["echo_tail_ms"] == 700


def test_echo_gate_watchdog_releases_stuck_tts_mute(
    make_pipeline: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING")
    clock = FakeClock()
    pipeline, _stt, _orchestrator, _events = make_pipeline(
        [],
        clock=clock,
    )

    pipeline.set_tts_playing(True)
    assert pipeline.wait_for_state("echo_muted", 2.0)
    clock.now = 44.0
    assert pipeline.state == "echo_muted"

    clock.now = 45.1
    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline and pipeline.state == "echo_muted":
        time.sleep(0.01)

    assert pipeline.state != "echo_muted"
    assert pipeline._tts_playing is False
    assert "watchdog" in caplog.text


def test_ws_disconnect_unlocks_echo_gate(tmp_path: Path) -> None:
    class FakeAudioPipeline:
        def __init__(self) -> None:
            self.playing = False
            self.calls: list[bool] = []
            self.getter: Any = None

        def set_tts_playing(self, playing: bool) -> None:
            self.playing = bool(playing)
            self.calls.append(self.playing)

        def clear_echo_gate(self) -> None:
            self.playing = False
            self.calls.append(False)

        def set_active_playback_getter(self, getter: Any) -> None:
            self.getter = getter

    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        pipeline = FakeAudioPipeline()
        app.state.audio_pipeline = pipeline
        with client.websocket_connect("/ws") as websocket:
            websocket.send_json(
                {
                    "type": "client.hello",
                    "payload": {
                        "client_id": "tab-playing",
                        "render_mode": "live2d",
                        "eco_mode": "active",
                    },
                }
            )
            websocket.send_json(
                {
                    "type": "audio.playback_state",
                    "payload": {
                        "playing": True,
                        "message_id": "msg-1",
                    },
                }
            )
            websocket.send_json({"type": "ping", "payload": {}})
            assert websocket.receive_json()["type"] == "pong"
            assert pipeline.playing is True
            assert app.state.tts_playing is True

        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and pipeline.playing:
            time.sleep(0.01)

        assert pipeline.playing is False
        assert app.state.tts_playing is False
        assert app.state.audio_playing_clients == set()
        assert pipeline.getter is not None
