"""T14 tests: Jingjing Breeze TTS, 5090 circuit breaker and cache policy."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from app.agent.orchestrator import AgentOrchestrator
from app.agent.tag_parser import sanitize_for_tts
from app.config import Settings
from app.core.event_bus import EventBus
from app.core.persona import TtsConfig
from app.main import create_app
from app.media.tts_service import (
    TEST_TTS_TEXT,
    TTSResult,
    TTSService,
    resolve_mood_style,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeSettingsStore:
    def __init__(self, audio: dict[str, Any]) -> None:
        self.audio = audio

    async def get_audio_runtime(self) -> dict[str, Any]:
        return dict(self.audio)


class _FakePersona:
    def __init__(self, card: Any = None) -> None:
        self._card = card

    def card(self) -> Any:
        return self._card


class _FakeResponse:
    def __init__(self, content: bytes) -> None:
        self.status_code = 200
        self.content = content


class _FakeClient:
    def __init__(self, factory: _FakeClientFactory) -> None:
        self._factory = factory

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self._factory.calls.append(
            {
                "url": url,
                "data": dict(kwargs.get("data") or {}),
                "files": kwargs.get("files"),
                "headers": kwargs.get("headers"),
            }
        )
        if len(self._factory.calls) <= self._factory.fail_count:
            raise httpx.ConnectTimeout("5090 is powered off")
        return _FakeResponse(b"RIFF" + b"\x00" * 64)


class _FakeClientFactory:
    def __init__(self, fail_count: int = 1) -> None:
        self.fail_count = fail_count
        self.calls: list[dict[str, Any]] = []
        self.timeouts: list[httpx.Timeout] = []

    def __call__(self, *, timeout: httpx.Timeout) -> _FakeClient:
        self.timeouts.append(timeout)
        return _FakeClient(self)


class _FakeEdge:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str, str]] = []

    async def __call__(
        self,
        text: str,
        voice: str,
        rate: str,
        pitch: str,
        path: Path,
    ) -> None:
        self.calls.append((text, voice, rate, pitch))
        path.write_bytes(b"ID3fake-mp3")


def _audio(provider: str = "jingjing_breeze", fallback: str = "edge_tts") -> dict[str, Any]:
    return {
        "tts_enabled": True,
        "tts_provider": provider,
        "tts_base_url": "http://5090.invalid:8772/v1/audio/speech",
        "tts_fallback_provider": fallback,
        "tts_fallback_edge": fallback == "edge_tts",
        "edge_tts_voice": "zh-CN-XiaoyiNeural",
        "jingjing_cfg_scale": 2.0,
        "jingjing_default_ref": "xie",
        "ezviz_speaker_enabled": False,
    }


def _build_service(
    tmp_path: Path,
    *,
    audio: dict[str, Any] | None = None,
    clock: _FakeClock | None = None,
    factory: _FakeClientFactory | None = None,
    edge: _FakeEdge | None = None,
    card: Any = None,
    ws: Any = None,
    bus: Any = None,
) -> tuple[TTSService, _FakeClientFactory, _FakeEdge]:
    refs = tmp_path / "tts_refs"
    refs.mkdir(parents=True, exist_ok=True)
    (refs / "ref_jing_10s.wav").write_bytes(b"RIFF" + b"\x00" * 64)
    (refs / "ref_jing_xie_10s.wav").write_bytes(b"RIFF" + b"\x00" * 64)
    client_factory = factory or _FakeClientFactory()
    edge_backend = edge or _FakeEdge()
    service = TTSService(
        settings_store=_FakeSettingsStore(audio or _audio()),
        persona=_FakePersona(card),
        clock=clock or _FakeClock(),
        client_factory=client_factory,
        edge_synthesizer=edge_backend,
        event_bus=bus,
        ws_manager=ws,
        cache_dir=tmp_path / "assets" / "audio_cache",
        refs_dir=refs,
    )
    return service, client_factory, edge_backend


def test_mood_style_mapping_and_cfg_scale_clamp() -> None:
    card_data = yaml.safe_load(
        (REPO_ROOT / "data" / "character_cards" / "deepseek_maid.yaml").read_text(
            encoding="utf-8"
        )
    )
    card_tts = TtsConfig.model_validate(card_data["avatar_binding"]["tts"])
    expected = {
        "normal": ("natural", "daily", 1.0),
        "happy": ("happy", "xie", 2.0),
        "thinking": ("natural", "daily", 1.2),
        "worried": ("sad", "daily", 2.0),
        "pout": ("tease", "xie", 2.0),
        "sleepy": ("cling", "daily", 1.5),
    }
    for mood, (style, ref, cfg) in expected.items():
        selection = resolve_mood_style(mood, card_tts)
        assert selection.style == style
        assert selection.ref == ref
        assert selection.cfg_scale == pytest.approx(cfg)
        assert selection.cfg_scale <= 2.0

    builtin_thinking = resolve_mood_style("thinking", None)
    assert builtin_thinking.style == "natural"
    assert builtin_thinking.cfg_scale == pytest.approx(1.0)

    fake_card = SimpleNamespace(
        jingjing_breeze=SimpleNamespace(
            default_ref="xie",
            mood_to_style={
                "happy": SimpleNamespace(
                    style="happy",
                    ref="xie",
                    cfg_scale=3.9,
                )
            },
        )
    )
    clamped = resolve_mood_style("happy", fake_card, cfg_cap=2.0)
    assert clamped.cfg_scale == pytest.approx(2.0)
    low_cap = resolve_mood_style("happy", fake_card, cfg_cap=0.4)
    assert low_cap.cfg_scale == pytest.approx(0.5)
    lowered = resolve_mood_style("happy", fake_card, cfg_cap=1.2)
    assert lowered.cfg_scale == pytest.approx(1.2)


def test_inline_events_are_provider_specific() -> None:
    source = "[笑] 早上好呀，[叹气] 今天也要开心。"
    breeze = sanitize_for_tts(source, "jingjing_breeze")
    assert "[笑]" in breeze
    assert "[叹气]" in breeze
    edge = sanitize_for_tts(source, "edge_tts")
    assert "[笑]" not in edge
    assert "[叹气]" not in edge
    assert "早上好呀" in edge


@pytest.mark.asyncio
async def test_5090_connect_timeout_opens_60s_circuit_and_recovers(
    tmp_path: Path,
) -> None:
    clock = _FakeClock()
    factory = _FakeClientFactory(fail_count=1)
    edge = _FakeEdge()
    service, client_factory, edge_backend = _build_service(
        tmp_path,
        clock=clock,
        factory=factory,
        edge=edge,
    )

    first = await service.synthesize("第一句", message_id="first")
    assert first.ok is True
    assert first.provider_used == "edge_tts"
    assert first.fallback_used is True
    assert first.audio_url is not None
    assert first.audio_url.endswith(".mp3")
    assert len(client_factory.calls) == 1
    timeout = client_factory.timeouts[0]
    assert timeout.connect == pytest.approx(1.5)
    assert timeout.read == pytest.approx(25.0)
    assert timeout.write == pytest.approx(5.0)
    assert timeout.pool == pytest.approx(2.0)
    assert service.circuit_open_until > clock.now

    second = await service.synthesize("第二句", message_id="second")
    assert second.ok is True
    assert second.provider_used == "edge_tts"
    assert second.fallback_used is True
    assert len(client_factory.calls) == 1
    assert len(edge_backend.calls) == 2

    clock.advance(61.0)
    third = await service.synthesize("第三句", message_id="third")
    assert third.ok is True
    assert third.provider_used == "jingjing_breeze"
    assert third.fallback_used is False
    assert third.audio_url is not None
    assert third.audio_url.endswith(".wav")
    assert len(client_factory.calls) == 2
    assert len(edge_backend.calls) == 2
    request = client_factory.calls[-1]
    assert float(request["data"]["cfg_scale"]) <= 2.0
    assert request["data"]["mode"] == "clone"
    assert request["files"]


@pytest.mark.asyncio
async def test_silent_fallback_returns_no_audio(tmp_path: Path) -> None:
    audio = _audio(fallback="silent")
    service, _, _ = _build_service(tmp_path, audio=audio)
    result = await service.synthesize("晚安", message_id="night")
    assert result.ok is True
    assert result.provider_used == "silent"
    assert result.fallback_used is True
    assert result.audio_url is None


def test_lru_cache_keeps_50_and_preserves_wake_files(tmp_path: Path) -> None:
    service, _, _ = _build_service(tmp_path)
    cache = service.cache_dir
    cache.mkdir(parents=True, exist_ok=True)
    base = 1_700_000_000
    for index in range(60):
        path = cache / f"reply_{index:02d}.mp3"
        path.write_bytes(b"ID3")
        os.utime(path, (base + index, base + index))
    wake_wav = cache / "wake_love.wav"
    wake_mp3 = cache / "wake_hello.mp3"
    wake_wav.write_bytes(b"RIFF")
    wake_mp3.write_bytes(b"ID3")
    os.utime(wake_wav, (base - 100, base - 100))
    os.utime(wake_mp3, (base - 200, base - 200))

    removed = service.prune_cache()
    assert removed == 10
    remaining = {path.name for path in cache.iterdir()}
    assert wake_wav.name in remaining
    assert wake_mp3.name in remaining
    non_wake = [name for name in remaining if not name.startswith("wake_")]
    assert len(non_wake) == 50
    assert "reply_00.mp3" not in remaining
    assert "reply_59.mp3" in remaining


class _FakeWs:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def broadcast(
        self,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        self.events.append((event_type, payload))


@pytest.mark.asyncio
async def test_instant_reply_uses_cache_and_permanent_wake_file(
    tmp_path: Path,
) -> None:
    card = SimpleNamespace(
        triggers=SimpleNamespace(
            wake_word_instant_replies={
                "大肥鱼": [
                    SimpleNamespace(
                        text="？谁是大肥鱼，再叫试试。",
                        mood="pout",
                    )
                ]
            }
        )
    )
    ws = _FakeWs()
    bus = EventBus()
    service, _, _ = _build_service(
        tmp_path,
        audio=_audio(provider="edge_tts"),
        card=card,
        ws=ws,
        bus=bus,
    )
    service.start()
    payload = {
        "wake_word": "大肥鱼",
        "matched": "大肥鱼",
        "pure_wake": True,
    }
    await bus.publish("audio.instant_reply", payload)
    for _ in range(100):
        if ws.events:
            break
        await asyncio.sleep(0.01)
    assert ws.events
    event_type, first = ws.events[0]
    assert event_type == "audio.play"
    assert first["is_instant_wake"] is True
    assert first["audio_url"].split("/")[-1].startswith("wake_")
    assert first["provider"] == "edge_tts"
    assert first["text"] == "？谁是大肥鱼，再叫试试。"
    wake_file = service.cache_dir / first["audio_url"].split("/")[-1]
    assert wake_file.is_file()

    await bus.publish("audio.instant_reply", payload)
    assert len(ws.events) == 2
    await service.stop()
    await bus.aclose()


@pytest.mark.asyncio
async def test_orchestrator_schedules_tts_in_background() -> None:
    class _FakeTTS:
        def __init__(self) -> None:
            self.started = asyncio.Event()
            self.release = asyncio.Event()
            self.calls: list[tuple[str, str | None, str]] = []

        async def synthesize(
            self,
            text: str,
            *,
            message_id: str | None = None,
            mood: str = "normal",
        ) -> TTSResult:
            self.calls.append((text, message_id, mood))
            self.started.set()
            await self.release.wait()
            return TTSResult(
                ok=True,
                audio_url="/assets-static/audio_cache/reply.wav",
                provider_used="jingjing_breeze",
                fallback_used=False,
            )

    ws = _FakeWs()
    tts = _FakeTTS()
    orchestrator = AgentOrchestrator(
        None,
        _FakePersona(),
        memory_service=SimpleNamespace(),
        ws_manager=ws,
        tts_service=tts,
        max_context_messages=10,
    )
    orchestrator._schedule_tts_reply(
        "m1",
        "你好",
        "happy",
        enable_tts=True,
    )
    assert not tts.started.is_set()
    await asyncio.wait_for(tts.started.wait(), 1.0)
    assert tts.calls == [("你好", "m1", "happy")]
    tts.release.set()
    for _ in range(100):
        if ws.events:
            break
        await asyncio.sleep(0.01)
    assert ws.events
    event_type, payload = ws.events[0]
    assert event_type == "audio.play"
    assert payload["message_id"] == "m1"
    assert payload["audio_url"].endswith("reply.wav")
    assert payload["mood"] == "happy"
    assert payload["provider"] == "jingjing_breeze"
    assert payload["fallback_used"] is False
    assert payload["is_instant_wake"] is False
    await orchestrator.shutdown()


def _settings(tmp_path: Path) -> Settings:
    return Settings(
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


def test_settings_test_tts_endpoint(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        updated = client.put(
            "/api/settings/audio",
            json={
                "tts_enabled": True,
                "tts_provider": "edge_tts",
                "tts_fallback_provider": "edge_tts",
            },
        )
        assert updated.status_code == 200
        service = app.state.tts_service
        assert service is not None

        async def fake_edge(
            text: str,
            voice: str,
            rate: str,
            pitch: str,
            path: Path,
        ) -> None:
            path.write_bytes(b"ID3" + text.encode("utf-8"))

        service._edge_synthesizer = fake_edge
        result = client.post("/api/settings/test/tts")
        assert result.status_code == 200
        body = result.json()
        assert body["ok"] is True
        assert body["provider_used"] == "edge_tts"
        assert body["fallback_used"] is False
        assert body["audio_url"] == "/assets-static/audio_cache/test_tts.mp3"
        assert "引擎" in body["summary"]
        assert "edge_tts" in body["summary"]
        audio = client.get(body["audio_url"])
        assert audio.status_code == 200
        assert audio.content.startswith(b"ID3")
        assert TEST_TTS_TEXT in audio.content.decode("utf-8")
