"""T17-A tests: CPU-only auto PTZ tracking, anti-jitter and loss recovery."""

from __future__ import annotations

import asyncio
import builtins
import math
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest

from app.media.auto_tracker import (
    PHASE_EXTRAPOLATE_CHASE,
    PHASE_IDLE_LOST,
    PHASE_OCCLUSION_HOLD,
    PHASE_PATROL_SEARCH,
    PHASE_TRACKING,
    AutoTracker,
    Detection,
    HsvColorDetector,
    UnavailableDetector,
    YoloOnnxDetector,
    create_tracker_detector,
    direction_for_prediction,
    speed_for_prediction,
)
from app.media.hik_camera import HikCameraConfig, HikCameraController
from app.tools.camera_plugin import CameraPlugin
from app.tools.registry import RiskLevel, ToolRegistry

FRAME = np.zeros((32, 32, 3), dtype=np.uint8)


def _det(
    cx: float,
    cy: float,
    *,
    target: str = "person",
    confidence: float = 0.9,
    size: float = 0.08,
) -> Detection:
    center_x = (cx + 1.0) / 2.0
    center_y = (cy + 1.0) / 2.0
    return Detection(
        target=target,
        confidence=confidence,
        x1=center_x - size / 2.0,
        y1=center_y - size / 2.0,
        x2=center_x + size / 2.0,
        y2=center_y + size / 2.0,
    )


class FakeStream:
    def __init__(self) -> None:
        self.is_connected = True
        self.frame: Any = FRAME

    def get_latest_frame(self) -> Any:
        return self.frame

    def get_status(self) -> dict[str, Any]:
        return {"last_frame_age_s": 0.01}


class FakeHik:
    mode = "linux_sdk"

    def __init__(self) -> None:
        self.starts: list[tuple[str, int, float]] = []
        self.stops = 0
        self.presets: list[int] = []

    async def ptz_start_continuous(
        self,
        direction: str,
        speed: int,
        *,
        ttl_s: float = 1.0,
    ) -> dict[str, Any]:
        self.starts.append((direction, speed, ttl_s))
        return {"status": "ok", "queued": True}

    async def ptz_stop(self) -> dict[str, Any]:
        self.stops += 1
        return {"status": "ok"}

    async def goto_preset(self, preset_index: int) -> dict[str, Any]:
        self.presets.append(preset_index)
        return {"status": "ok"}


class FakeDetector:
    ready = True
    name = "fake-detector"
    message = "fake detector"

    def __init__(self, detections: list[Detection | None]) -> None:
        self._detections = list(detections)
        self.calls = 0

    def detect(self, frame: Any) -> Detection | None:
        del frame
        self.calls += 1
        if not self._detections:
            return None
        return self._detections.pop(0)


def _tracker(
    detector: Any,
    *,
    hik: Any | None = None,
    stream: Any | None = None,
    models_dir: Path | None = None,
) -> AutoTracker:
    return AutoTracker(
        stream=stream or FakeStream(),
        hik=hik or FakeHik(),
        detector=detector,
        models_dir=models_dir,
        clock=lambda: 100.0,
        frame_stale_s=5.0,
    )


@pytest.mark.asyncio
async def test_deadzone_stops_without_repeating_commands() -> None:
    detector = FakeDetector([_det(0.0, 0.0), _det(0.0, 0.0)])
    hik = FakeHik()
    tracker = _tracker(detector, hik=hik)
    await tracker.start("person", start_loop=False)

    await tracker.process_frame(FRAME, now=0.0)
    await tracker.process_frame(FRAME, now=0.1)

    assert hik.starts == []
    assert hik.stops == 1
    status = tracker.get_status()
    assert status["phase"] == PHASE_TRACKING
    assert status["last_speed"] == 0
    assert status["active"] is True


@pytest.mark.asyncio
async def test_speed_levels_and_predictive_brake() -> None:
    far_hik = FakeHik()
    far = _tracker(FakeDetector([_det(0.9, 0.0)]), hik=far_hik)
    await far.start("person", start_loop=False)
    await far.process_frame(FRAME, now=0.0)
    far_start = far_hik.starts[-1]
    assert far_start[0] == "right"
    assert 5 <= far_start[1] <= 7

    near_hik = FakeHik()
    near = _tracker(FakeDetector([_det(0.15, 0.0)]), hik=near_hik)
    await near.start("person", start_loop=False)
    await near.process_frame(FRAME, now=0.0)
    near_start = near_hik.starts[-1]
    assert near_start[0] == "right"
    assert 1 <= near_start[1] <= 2

    approach_hik = FakeHik()
    approach = _tracker(
        FakeDetector([_det(0.70, 0.0), _det(0.30, 0.0)]),
        hik=approach_hik,
    )
    await approach.start("person", start_loop=False)
    await approach.process_frame(FRAME, now=0.0)
    first_commands = len(approach_hik.starts)
    await approach.process_frame(FRAME, now=0.1)
    # The predicted center has crossed; predictive braking must stop early.
    assert len(approach_hik.starts) == first_commands
    assert approach_hik.stops >= 1
    assert approach.get_status()["last_speed"] == 0

    assert speed_for_prediction(0.9, 0.0, 0.0, 0.0) == 7
    assert speed_for_prediction(0.15, 0.0, 0.0, 0.0) == 2
    assert direction_for_prediction(-0.5, -0.4) == "up_left"
    assert direction_for_prediction(0.05, 0.05) is None


@pytest.mark.asyncio
async def test_four_phase_loss_state_machine_and_home_preset() -> None:
    detector = FakeDetector([_det(0.2, 0.0), _det(0.5, 0.0)])
    hik = FakeHik()
    tracker = _tracker(detector, hik=hik)
    await tracker.start("person", home_preset=2, start_loop=False)

    await tracker.process_frame(FRAME, now=0.0)
    await tracker.process_frame(FRAME, now=0.2)
    assert tracker.get_status()["phase"] == PHASE_TRACKING

    await tracker.process_frame(None, now=0.3)
    assert tracker.get_status()["phase"] == PHASE_OCCLUSION_HOLD
    assert hik.stops >= 1

    await tracker.process_frame(None, now=1.85)
    assert tracker.get_status()["phase"] == PHASE_EXTRAPOLATE_CHASE
    chase = hik.starts[-1]
    assert chase[0] == "right"
    assert chase[1] == 3

    await tracker.process_frame(None, now=3.9)
    assert tracker.get_status()["phase"] == PHASE_PATROL_SEARCH
    patrol = hik.starts[-1]
    assert patrol[0] == "left"
    assert patrol[1] == 2

    await tracker.process_frame(None, now=6.9)
    assert hik.starts[-1][0] == "right"

    await tracker.process_frame(None, now=18.9)
    status = tracker.get_status()
    assert status["phase"] == PHASE_IDLE_LOST
    assert hik.presets == [2]
    assert status["last_speed"] == 0
    assert status["active"] is True


@pytest.mark.asyncio
async def test_target_reappears_during_patrol_returns_to_tracking() -> None:
    detector = FakeDetector([_det(0.2, 0.0), _det(0.5, 0.0), _det(0.4, 0.0)])
    hik = FakeHik()
    tracker = _tracker(detector, hik=hik)
    await tracker.start("person", start_loop=False)
    await tracker.process_frame(FRAME, now=0.0)
    await tracker.process_frame(FRAME, now=0.2)
    await tracker.process_frame(None, now=0.3)
    await tracker.process_frame(None, now=1.85)
    await tracker.process_frame(None, now=3.9)
    assert tracker.get_status()["phase"] == PHASE_PATROL_SEARCH

    await tracker.process_frame(FRAME, now=4.5)
    assert tracker.get_status()["phase"] == PHASE_TRACKING


@pytest.mark.asyncio
async def test_stop_switch_and_stream_disconnect_force_ptz_stop() -> None:
    stream = FakeStream()
    hik = FakeHik()
    tracker = _tracker(FakeDetector([_det(0.5, 0.0)]), hik=hik, stream=stream)
    await tracker.start("person", start_loop=False)
    await tracker.process_frame(FRAME, now=0.0)
    await tracker.start("dog", start_loop=False)
    assert hik.stops >= 1
    assert tracker.get_status()["target"] == "dog"

    await tracker.stop(return_home=True)
    assert tracker.get_status()["active"] is False
    assert hik.presets == [1]
    assert hik.stops >= 2

    disconnected = _tracker(FakeDetector([_det(0.5, 0.0)]), hik=FakeHik())
    await disconnected.start("person", start_loop=False)
    await disconnected.process_frame(FRAME, now=0.0)
    stopped_before = disconnected.get_status()
    assert stopped_before["active"] is True
    await disconnected.handle_stream_unavailable(now=0.5)
    assert disconnected.get_status()["phase"] == PHASE_IDLE_LOST
    assert disconnected.get_status()["last_speed"] == 0


def test_cpu_only_yolo_and_missing_model_are_graceful(
    tmp_path: Path,
) -> None:
    class _FakeSession:
        def get_inputs(self) -> list[Any]:
            return [SimpleNamespace(name="images")]

        def run(self, *args: Any, **kwargs: Any) -> list[Any]:
            del args, kwargs
            return [np.zeros((1, 84, 1), dtype=np.float32)]

    class _FakeOrt:
        def __init__(self) -> None:
            self.providers: list[str] = []
            self.session = _FakeSession()

        def InferenceSession(
            self,
            model_path: str,
            *,
            providers: list[str],
        ) -> Any:
            del model_path
            self.providers = list(providers)
            return self.session

    model = tmp_path / "yolo26n.onnx"
    model.write_bytes(b"fake-onnx")
    fake_ort = _FakeOrt()
    detector = YoloOnnxDetector(
        model,
        "person",
        onnxruntime_module=fake_ort,
    )
    assert detector.ready is True
    assert fake_ort.providers == ["CPUExecutionProvider"]
    assert detector.detect(FRAME) is None

    missing = create_tracker_detector("dog", models_dir=tmp_path)
    assert isinstance(missing, UnavailableDetector)
    assert missing.ready is False
    assert "yolo26n.onnx" in missing.message
    assert "yolov8n.onnx" in missing.message


@pytest.mark.asyncio
async def test_zero_disk_hsv_color_and_missing_model_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_write(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("unexpected disk write")

    monkeypatch.setattr(Path, "write_bytes", _forbid_write)
    monkeypatch.setattr(Path, "write_text", _forbid_write)
    monkeypatch.setattr(builtins, "open", _forbid_write)

    frame = np.zeros((64, 64, 3), dtype=np.uint8)
    frame[16:48, 16:48, 0] = 230
    frame[16:48, 16:48, 1] = 20
    frame[16:48, 16:48, 2] = 20
    color = HsvColorDetector("red")
    detection = color.detect(frame)
    assert detection is not None
    assert detection.target == "color"
    assert detection.confidence > 0.0
    assert math.isclose(
        (detection.x1 + detection.x2) / 2.0,
        0.5,
        abs_tol=0.05,
    )

    stream = FakeStream()
    hik = FakeHik()
    tracker = AutoTracker(
        stream=stream,
        hik=hik,
        models_dir=tmp_path,
    )
    result = await tracker.start("dog", start_loop=False)
    assert result["ok"] is False
    assert "yolo26n.onnx" in result["message"]
    assert tracker.get_status()["active"] is False
    assert hik.starts == []


@pytest.mark.asyncio
async def test_camera_llm_tools_are_l2_and_expose_tracking_status() -> None:
    class _CoreHik:
        mode = "linux_sdk"

        def status(self) -> dict[str, Any]:
            return {"mode": "linux_sdk", "available": True}

        async def move(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            del args, kwargs
            return {"status": "ok"}

        async def goto_preset(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            del args, kwargs
            return {"status": "ok"}

        async def set_preset(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
            del args, kwargs
            return {"status": "ok"}

    class _FakeTracker:
        def __init__(self) -> None:
            self.started: list[tuple[str, int, str]] = []
            self.stopped: list[bool] = []
            self.status = {
                "active": True,
                "target": "person",
                "phase": PHASE_TRACKING,
                "last_speed": 4,
                "model_ready": True,
            }

        def get_status(self) -> dict[str, Any]:
            return dict(self.status)

        async def start(
            self,
            target: str,
            *,
            home_preset: int = 1,
            color: str = "red",
        ) -> dict[str, Any]:
            self.started.append((target, home_preset, color))
            self.status.update(
                {
                    "active": True,
                    "target": target,
                    "phase": PHASE_TRACKING,
                    "model_ready": True,
                }
            )
            return {"ok": True, "tracking": self.get_status()}

        async def stop(self, return_home: bool = False) -> dict[str, Any]:
            self.stopped.append(return_home)
            self.status.update({"active": False, "last_speed": 0})
            return {"ok": True, "tracking": self.get_status()}

    class _CoreStream:
        def get_status(self) -> dict[str, Any]:
            return {
                "enabled": True,
                "connected": True,
                "fps": 15.0,
                "last_frame_age_s": 0.05,
                "last_frame_ts": 1.0,
                "rtsp_url": "rtsp://admin:****@camera/stream",
            }

    tracker = _FakeTracker()
    plugin = CameraPlugin(_CoreStream(), _CoreHik(), tracker)
    registry = ToolRegistry()
    plugin.register(registry)

    start_tool = registry.get("camera_start_tracking")
    stop_tool = registry.get("camera_stop_tracking")
    assert start_tool is not None
    assert stop_tool is not None
    assert start_tool.default_risk == RiskLevel.L2
    assert stop_tool.default_risk == RiskLevel.L2

    started = await registry.call_tool(
        "camera_start_tracking",
        {"target": "person", "home_preset": 3},
    )
    assert started["ok"] is True
    assert tracker.started == [("person", 3, "red")]

    status = await registry.call_tool("camera_status", {})
    assert status["tracking"] == {
        "active": True,
        "target": "person",
        "phase": PHASE_TRACKING,
        "last_speed": 4,
        "model_ready": True,
    }

    stopped = await registry.call_tool(
        "camera_stop_tracking",
        {"return_home": True},
    )
    assert stopped["ok"] is True
    assert tracker.stopped == [True]


class _FakeCameraSDK:
    def __init__(self) -> None:
        self.moves: list[tuple[str, int, bool]] = []
        self.shutdown_calls = 0

    def load(self) -> None:
        return None

    def initialize(self) -> None:
        return None

    def login(self, *args: Any, **kwargs: Any) -> int:
        del args, kwargs
        return 1

    def ptz_move(
        self,
        direction: str,
        *,
        speed: int,
        stop: bool,
    ) -> bool:
        self.moves.append((direction, speed, stop))
        return True

    def ptz_preset(self, action: str, preset_index: int) -> bool:
        del action, preset_index
        return True

    def get_last_error(self) -> int:
        return 0

    def shutdown(self) -> None:
        self.shutdown_calls += 1


@pytest.mark.asyncio
async def test_hik_continuous_watchdog_sends_stop() -> None:
    fake = _FakeCameraSDK()
    controller = HikCameraController(
        HikCameraConfig(
            camera_ip="192.168.0.184",
            verification_code="ABC123",
        ),
        sdk_factory=lambda _config: fake,
    )
    controller.set_event_loop(asyncio.get_running_loop())
    controller.start()
    for _ in range(100):
        if controller.status()["initialized"]:
            break
        await asyncio.sleep(0.01)
    assert controller.available is True

    started = await controller.ptz_start_continuous(
        "right",
        5,
        ttl_s=0.15,
    )
    assert started["status"] == "ok"
    await asyncio.sleep(0.08)
    assert fake.moves
    assert fake.moves[0] == ("right", 5, False)
    await asyncio.sleep(0.35)
    assert fake.moves[-1] == ("right", 5, True)
    assert controller.status()["continuous_active"] is False

    await asyncio.to_thread(controller.stop)
    assert fake.shutdown_calls >= 1
