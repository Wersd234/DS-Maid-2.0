"""T15 tests: CPU-only L1 presence, infrared, sedentary and eco linkage."""

from __future__ import annotations

import builtins
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.media.vision_pipeline import (
    PresenceDetector,
    VisionPipeline,
    VisionPipelineConfig,
    is_infrared_night,
)


class _FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class _FakeStream:
    def __init__(self) -> None:
        self.frame: Any = None
        self.jpeg: bytes | None = b"in-memory-jpeg"
        self.enabled = True
        self.connected = True
        self.age = 1.0

    def get_latest_frame(self) -> Any:
        return self.frame

    def get_latest_jpeg(self) -> bytes | None:
        return self.jpeg

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "connected": self.connected,
            "last_frame_age_s": self.age,
        }


class _FakeDetector(PresenceDetector):
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.calls = 0

    def detect(self, frame: Any) -> bool:
        self.calls += 1
        return self.result


class _FakeWs:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def broadcast(
        self,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        self.events.append((event_type, payload))


class _FakeEventBus:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    async def publish(
        self,
        event_type: str,
        payload: dict[str, Any],
    ) -> list[Any]:
        self.events.append((event_type, payload))
        return []


def _color_frame() -> np.ndarray:
    frame = np.zeros((48, 64, 3), dtype=np.uint8)
    frame[..., 0] = 220
    frame[..., 1] = 110
    frame[..., 2] = 30
    return frame


def _gray_frame() -> np.ndarray:
    return np.full((48, 64, 3), 80, dtype=np.uint8)


def _pipeline(
    *,
    preferred: bool = True,
    detector: _FakeDetector | None = None,
    config: VisionPipelineConfig | None = None,
) -> tuple[VisionPipeline, _FakeStream, _FakeDetector, _FakeClock, _FakeWs, _FakeEventBus]:
    stream = _FakeStream()
    stream.frame = _color_frame()
    detector = detector or _FakeDetector(preferred)
    clock = _FakeClock()
    ws = _FakeWs()
    bus = _FakeEventBus()
    pipeline = VisionPipeline(
        stream=stream,
        ws_manager=ws,
        event_bus=bus,
        config=config
        or VisionPipelineConfig(
            enabled=True,
            sample_interval_sec=15.0,
            sedentary_threshold_min=60.0,
            away_timeout_min=3.0,
            frame_max_age_sec=30.0,
            presence_debounce_samples=1,
        ),
        detector=detector,
        clock=clock,
    )
    return pipeline, stream, detector, clock, ws, bus


@pytest.mark.asyncio
async def test_infrared_night_detection() -> None:
    assert is_infrared_night(_color_frame()) is False
    assert is_infrared_night(_gray_frame()) is True

    pipeline, stream, _, clock, _, _ = _pipeline()
    stream.frame = _gray_frame()
    clock.advance(15.0)
    status = await pipeline.sample_once()
    assert status["is_infrared_night"] is True
    assert status["user_present"] is True

    stream.frame = _color_frame()
    clock.advance(15.0)
    status = await pipeline.sample_once()
    assert status["is_infrared_night"] is False


@pytest.mark.asyncio
async def test_away_waits_for_timeout_then_present_return_broadcasts() -> None:
    pipeline, stream, detector, clock, ws, bus = _pipeline()
    await pipeline.sample_once()
    assert pipeline.get_status()["presence_status"] == "present"
    assert not ws.events

    detector.result = False
    clock.advance(60.0)
    await pipeline.sample_once()
    assert pipeline.get_status()["away_minutes"] == pytest.approx(1.0)
    assert pipeline.get_status()["presence_status"] == "present"
    assert not ws.events

    clock.advance(60.0)
    await pipeline.sample_once()
    assert pipeline.get_status()["away_minutes"] == pytest.approx(2.0)
    assert not ws.events

    clock.advance(60.0)
    await pipeline.sample_once()
    away_events = [
        payload
        for event, payload in ws.events
        if event == "presence.update" and payload["status"] == "away"
    ]
    assert len(away_events) == 1
    assert away_events[0]["away_minutes"] == pytest.approx(3.0)
    assert away_events[0]["is_infrared_night"] is False
    assert pipeline.get_status()["presence_status"] == "away"
    assert pipeline.get_status()["continuous_sit_minutes"] == 0.0
    assert any(
        event == "vision.presence_changed"
        and payload["status"] == "away"
        for event, payload in bus.events
    )

    detector.result = True
    clock.advance(15.0)
    await pipeline.sample_once()
    present_events = [
        payload
        for event, payload in ws.events
        if event == "presence.update" and payload["status"] == "present"
    ]
    assert len(present_events) == 1
    assert present_events[0]["away_minutes"] == 0.0
    assert present_events[0]["returned_after_minutes"] == pytest.approx(3.25)
    returned = [
        payload
        for event, payload in bus.events
        if event == "vision.user_returned"
    ]
    assert len(returned) == 1
    assert returned[0]["away_minutes"] == pytest.approx(3.25)


@pytest.mark.asyncio
async def test_short_absence_keeps_sit_and_sedentary_threshold_fires_once() -> None:
    pipeline, _, detector, clock, _, bus = _pipeline()
    await pipeline.sample_once()
    for _ in range(60):
        clock.advance(60.0)
        await pipeline.sample_once()

    status = pipeline.get_status()
    assert status["continuous_sit_minutes"] == pytest.approx(60.0)
    sedentary = [
        payload
        for event, payload in bus.events
        if event == "vision.sedentary_threshold"
    ]
    assert len(sedentary) == 1
    assert sedentary[0]["threshold_minutes"] == 60.0

    clock.advance(60.0)
    await pipeline.sample_once()
    sedentary = [
        payload
        for event, payload in bus.events
        if event == "vision.sedentary_threshold"
    ]
    assert len(sedentary) == 1

    detector.result = False
    clock.advance(60.0)
    await pipeline.sample_once()
    assert pipeline.get_status()["presence_status"] == "present"
    assert pipeline.get_status()["continuous_sit_minutes"] == pytest.approx(61.0)

    clock.advance(120.0)
    await pipeline.sample_once()
    assert pipeline.get_status()["presence_status"] == "away"
    assert pipeline.get_status()["continuous_sit_minutes"] == 0.0

    detector.result = True
    clock.advance(15.0)
    await pipeline.sample_once()
    assert pipeline.get_status()["presence_status"] == "present"


@pytest.mark.asyncio
async def test_single_frame_noise_is_debounced() -> None:
    pipeline, _, detector, clock, ws, _ = _pipeline(
        config=VisionPipelineConfig(
            enabled=True,
            presence_debounce_samples=2,
        ),
    )
    await pipeline.sample_once()
    await pipeline.sample_once()
    assert pipeline.get_status()["user_present"] is True

    detector.result = False
    clock.advance(15.0)
    await pipeline.sample_once()
    assert pipeline.get_status()["user_present"] is True
    assert not ws.events

    detector.result = True
    clock.advance(15.0)
    await pipeline.sample_once()
    assert pipeline.get_status()["user_present"] is True


@pytest.mark.asyncio
async def test_no_camera_frame_is_written_to_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_write(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("unexpected disk write")

    monkeypatch.setattr(Path, "write_bytes", _forbid_write)
    monkeypatch.setattr(Path, "write_text", _forbid_write)
    original_open = builtins.open

    def guarded_open(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if any(flag in mode for flag in ("w", "a", "x", "+")):
            raise AssertionError("unexpected disk write")
        return original_open(file, mode, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", guarded_open)

    pipeline, stream, _, _, _, _ = _pipeline()
    await pipeline.sample_once()
    assert pipeline.get_latest_frame_jpeg() == b"in-memory-jpeg"
    assert pipeline.get_status()["state"] == "running"
    assert stream.frame is not None


@pytest.mark.asyncio
async def test_stream_disabled_or_disconnected_degrades_without_events() -> None:
    pipeline, stream, _, _, ws, bus = _pipeline()
    await pipeline.sample_once()
    assert pipeline.get_status()["presence_status"] == "present"

    stream.enabled = False
    await pipeline.sample_once()
    status = pipeline.get_status()
    assert status["presence_status"] == "unknown"
    assert status["user_present"] is None
    assert status["state"] == "standby"
    assert not any(
        event == "presence.update" for event, _ in ws.events
    )

    stream.enabled = True
    stream.connected = False
    await pipeline.sample_once()
    status = pipeline.get_status()
    assert status["presence_status"] == "unknown"
    assert status["user_present"] is None

    stream.connected = True
    stream.frame = None
    await pipeline.sample_once()
    status = pipeline.get_status()
    assert status["presence_status"] == "unknown"
    assert status["user_present"] is None

    disabled = VisionPipeline(
        stream=stream,
        config=VisionPipelineConfig(enabled=False),
        detector=_FakeDetector(),
    )
    status = await disabled.sample_once()
    assert status["enabled"] is False
    assert status["state"] == "disabled"
    assert status["user_present"] is None
    assert not any(event == "presence.update" for event, _ in bus.events)


def _settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "character_cards_dir": tmp_path / "character_cards",
        "assets_dir": tmp_path / "assets",
        "models_cache_dir": tmp_path / "models_cache",
        "default_llm_base_url": "",
        "default_llm_api_key": "",
        "default_llm_model": "",
        "enable_audio_wake": False,
        "enable_vision": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_health_reports_vision_standby_fields(tmp_path: Path) -> None:
    app = create_app(
        _settings(
            tmp_path,
            enable_vision=True,
            ezviz_enabled=False,
        )
    )
    with TestClient(app) as client:
        response = client.get("/api/health")
    assert response.status_code == 200
    vision = response.json()["components"]["vision"]
    assert vision["enabled"] is True
    assert vision["user_present"] is None
    assert vision["presence_status"] == "unknown"
    assert vision["continuous_sit_minutes"] == 0.0
    assert vision["away_minutes"] == 0.0
    assert vision["is_infrared_night"] is False


def test_settings_vision_and_display_eco_hot_reload(tmp_path: Path) -> None:
    app = create_app(_settings(tmp_path, enable_vision=True))
    with TestClient(app) as client:
        assert app.state.vision_pipeline is not None
        assert app.state.vision_pipeline.get_status()[
            "sample_interval_sec"
        ] == pytest.approx(15.0)

        response = client.put(
            "/api/settings/vision",
            json={
                "sample_interval_sec": 20,
                "sit_remind_minutes": 45,
            },
        )
        assert response.status_code == 200
        status = app.state.vision_pipeline.get_status()
        assert status["sample_interval_sec"] == pytest.approx(20.0)
        assert status["sedentary_threshold_min"] == pytest.approx(45.0)

        response = client.put(
            "/api/settings/display_eco",
            json={"eco_away_timeout_min": 5},
        )
        assert response.status_code == 200
        status = app.state.vision_pipeline.get_status()
        assert status["away_timeout_min"] == pytest.approx(5.0)
