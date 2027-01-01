"""T12 tests: EZVIZ RTSP fan-out, Hikvision PTZ and camera tools."""

from __future__ import annotations

import asyncio
import builtins
import hashlib
import logging
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.core.event_bus import EventBus
from app.main import create_app
from app.media.ezviz_stream import (
    RECONNECT_DELAYS,
    EzvizStreamConfig,
    EzvizStreamService,
)
from app.media.hik_camera import (
    HikCameraConfig,
    HikCameraController,
    HikLinuxSDK,
    HikSDKUnavailable,
    fallback_local_password,
)
from app.tools.camera_plugin import CameraPlugin
from app.tools.registry import RiskLevel, ToolRegistry

REPO_ROOT = Path(__file__).resolve().parents[2]
CARD_PATH = REPO_ROOT / "data" / "character_cards" / "deepseek_maid.yaml"


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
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
        "default_llm_base_url": "",
        "default_llm_api_key": "",
        "default_llm_model": "",
        "ezviz_ip": "",
        "ezviz_verification_code": "",
        "ezviz_user": "admin",
        "enable_audio_wake": False,
        "enable_vision": False,
        "hik_bridge_url": "",
        "hik_sdk_dir": "",
    }
    values.update(overrides)
    for key in ("host_proc", "host_sys", "host_rootfs"):
        values[key] = str(values[key])
    settings = Settings(**values)
    settings.character_cards_dir.mkdir(parents=True, exist_ok=True)
    (settings.character_cards_dir / "deepseek_maid.yaml").write_text(
        CARD_PATH.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    return settings


class FakeHikLibrary:
    """In-memory stand-in for the Linux HCNetSDK entry points."""

    def __init__(self) -> None:
        self.login_calls: list[tuple[bytes, int, bytes, bytes]] = []
        self.speed_calls: list[tuple[int, int, int, int, int]] = []
        self.plain_calls: list[tuple[int, int, int, int]] = []
        self.preset_calls: list[tuple[int, int, int, int]] = []
        self.error = 0
        self.logged_out = False
        self.cleaned = False

    def NET_DVR_Init(self) -> int:
        return 1

    def NET_DVR_SetConnectTime(self, a: int, b: int) -> int:
        del a, b
        return 1

    def NET_DVR_Login_V30(
        self,
        ip: bytes,
        port: int,
        username: bytes,
        password: bytes,
        info: object,
    ) -> int:
        self.login_calls.append((ip, port, username, password))
        if len(self.login_calls) == 1:
            self.error = 1
            return -1
        self.error = 0
        info[53] = 2  # type: ignore[index]
        return 7

    def NET_DVR_GetLastError(self) -> int:
        return self.error

    def NET_DVR_PTZControlWithSpeed_Other(
        self,
        user_id: int,
        channel: int,
        command: int,
        stop: int,
        speed: int,
    ) -> int:
        self.speed_calls.append(
            (user_id, channel, command, stop, speed)
        )
        return 0

    def NET_DVR_PTZControl_Other(
        self,
        user_id: int,
        channel: int,
        command: int,
        stop: int,
    ) -> int:
        self.plain_calls.append(
            (user_id, channel, command, stop)
        )
        return 1

    def NET_DVR_PTZPreset_Other(
        self,
        user_id: int,
        channel: int,
        command: int,
        index: int,
    ) -> int:
        self.preset_calls.append((user_id, channel, command, index))
        return 1

    def NET_DVR_Logout(self, user_id: int) -> int:
        del user_id
        self.logged_out = True
        return 1

    def NET_DVR_Cleanup(self) -> int:
        self.cleaned = True
        return 1


class FakeCameraSDK:
    """Fake SDK used by the controller worker-thread tests."""

    def __init__(self) -> None:
        self.move_calls: list[tuple[str, int, bool, int]] = []
        self.preset_calls: list[tuple[str, int, int]] = []
        self.shutdown_calls: list[int] = []
        self.login_thread: int | None = None

    def load(self) -> None:
        return None

    def initialize(self) -> None:
        return None

    def login(
        self,
        camera_ip: str,
        username: str,
        verification_code: str,
        port: int = 8000,
    ) -> int:
        del camera_ip, username, verification_code, port
        self.login_thread = threading.get_ident()
        return 1

    def ptz_move(
        self,
        direction: str,
        *,
        speed: int,
        stop: bool,
    ) -> bool:
        self.move_calls.append(
            (direction, speed, stop, threading.get_ident())
        )
        return True

    def ptz_preset(self, action: str, preset_index: int) -> bool:
        self.preset_calls.append(
            (action, preset_index, threading.get_ident())
        )
        return True

    def get_last_error(self) -> int:
        return 0

    def shutdown(self) -> None:
        self.shutdown_calls.append(threading.get_ident())


def test_rtsp_url_redacts_verification_code() -> None:
    config = EzvizStreamConfig(
        ip="192.168.0.184",
        username="admin",
        verification_code="ABC123",
        stream_path="/h264/ch1/main/av_stream",
    )
    assert config.redacted_rtsp_url == (
        "rtsp://admin:****@192.168.0.184:554"
        "/h264/ch1/main/av_stream"
    )
    assert "ABC123" not in config.redacted_rtsp_url
    assert "ABC123" not in repr(config)
    assert config.rtsp_url.startswith("rtsp://admin:ABC123@")
    assert EzvizStreamConfig(
        ip="192.168.0.184",
        verification_code="ABC123",
    ).rtsp_path.endswith("/main/av_stream")


def test_latest_frame_overwrites_memory_without_disk(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = [0.0]
    service = EzvizStreamService(
        clock=lambda: clock[0],
        frame_encoder=lambda frame: b"jpeg:" + bytes(frame),
    )
    disk_writes: list[object] = []

    def _blocked_open(*args: object, **kwargs: object) -> object:
        del kwargs
        disk_writes.append(args)
        raise AssertionError("disk write attempted")

    def _blocked_write(*args: object, **kwargs: object) -> object:
        del kwargs
        disk_writes.append(args)
        raise AssertionError("disk write attempted")

    monkeypatch.setattr(builtins, "open", _blocked_open)
    monkeypatch.setattr(Path, "write_bytes", _blocked_write)
    monkeypatch.setattr(Path, "write_text", _blocked_write)

    frame_one = bytearray(b"frame-one")
    frame_two = bytearray(b"frame-two")
    frame_three = bytearray(b"frame-three")

    assert service._store_frame(frame_one, now=0.0) is True
    assert service._store_frame(frame_two, now=0.01) is False
    assert service.get_latest_jpeg() == b"jpeg:frame-one"

    assert service._store_frame(frame_two, now=0.1) is True
    assert service.get_latest_jpeg() == b"jpeg:frame-two"
    copied = service.get_latest_frame()
    assert copied == frame_two
    assert copied is not frame_two
    copied[0] = ord("X")
    assert service.get_latest_frame()[0] == ord("f")

    assert service._store_frame(frame_three, now=0.2) is True
    assert service.get_latest_jpeg() == b"jpeg:frame-three"
    status = service.get_status()
    assert status["fps"] <= 15.0
    assert status["last_frame_age_s"] is not None
    assert disk_writes == []


def test_reconnect_backoff_sequence(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)

    def _fail(config: EzvizStreamConfig) -> object:
        raise ConnectionRefusedError(
            f"connection refused: {config.rtsp_url}"
        )

    delays = (0.01, 0.02, 0.04, 0.08, 0.1)
    service = EzvizStreamService(
        stream_opener=_fail,
        reconnect_delays=delays,
    )
    config = EzvizStreamConfig(
        ip="192.168.0.184",
        verification_code="SECRET-CODE",
    )
    service.start(config)
    deadline = time.monotonic() + 3.0
    while (
        len(service.reconnect_history) < 5
        and time.monotonic() < deadline
    ):
        time.sleep(0.01)
    service.stop(6.0)
    assert service.reconnect_history[:5] == list(delays)
    assert RECONNECT_DELAYS == (2.0, 4.0, 8.0, 16.0, 30.0)
    assert "SECRET-CODE" not in caplog.text
    assert "SECRET-CODE" not in str(service.get_status())


@pytest.mark.asyncio
async def test_stream_status_event_broadcast() -> None:
    bus = EventBus()
    events: list[object] = []

    async def _handler(event: object) -> None:
        events.append(event)

    bus.subscribe("ezviz.status", _handler)
    service = EzvizStreamService(event_bus=bus)
    service.set_event_loop(asyncio.get_running_loop())
    service._set_connected(True, reason="connected")
    await asyncio.sleep(0.05)
    assert events
    payload = getattr(events[-1], "payload", {})
    assert payload["connected"] is True
    assert payload["reason"] == "connected"


def test_ez_local_user_md5_fallback() -> None:
    expected = hashlib.md5(b"ABC123").hexdigest()[8:24].encode("ascii")
    assert fallback_local_password("ABC123") == expected

    fake = FakeHikLibrary()
    sdk = HikLinuxSDK(library=fake)
    sdk.initialize()
    user_id = sdk.login("192.168.0.184", "admin", "ABC123")
    assert user_id == 7
    assert len(fake.login_calls) == 2
    assert fake.login_calls[0][2] == b"admin"
    assert fake.login_calls[1][2] == b"EZ_LOCAL_USER"
    assert fake.login_calls[1][3] == expected
    assert sdk.ptz_move("up", speed=4, stop=False) is True
    assert fake.plain_calls[-1][1] == 2
    sdk.shutdown()
    assert fake.logged_out is True
    assert fake.cleaned is True


def test_ptz_command_codes_and_speed_fallback() -> None:
    fake = FakeHikLibrary()
    sdk = HikLinuxSDK(library=fake)
    sdk.initialize()
    sdk.login("192.168.0.184", "admin", "ABC123")

    assert sdk.ptz_move("up", speed=5, stop=False) is True
    assert fake.speed_calls[-1][2:] == (21, 0, 5)
    assert fake.plain_calls[-1][2:] == (21, 0)
    assert sdk.ptz_move("down", speed=4, stop=True) is True
    assert fake.plain_calls[-1][2:] == (22, 1)
    assert sdk.ptz_move("left", speed=4, stop=False) is True
    assert fake.plain_calls[-1][2:] == (23, 0)
    assert sdk.ptz_move("right", speed=4, stop=False) is True
    assert fake.plain_calls[-1][2:] == (24, 0)
    assert sdk.ptz_preset("set", 2) is True
    assert fake.preset_calls[-1][2:] == (8, 2)
    assert sdk.ptz_preset("clear", 2) is True
    assert fake.preset_calls[-1][2:] == (9, 2)
    assert sdk.ptz_preset("goto", 3) is True
    assert fake.preset_calls[-1][2:] == (39, 3)
    sdk.shutdown()


@pytest.mark.asyncio
async def test_ptz_async_queue_runs_off_event_loop() -> None:
    fake = FakeCameraSDK()
    config = HikCameraConfig(
        camera_ip="192.168.0.184",
        verification_code="ABC123",
    )
    controller = HikCameraController(
        config,
        sdk_factory=lambda _config: fake,
    )
    controller.set_event_loop(asyncio.get_running_loop())
    controller.start()
    for _ in range(100):
        if controller.status()["initialized"]:
            break
        await asyncio.sleep(0.01)
    assert controller.mode == "linux_sdk"
    assert controller.available is True
    event_loop_thread = threading.get_ident()
    assert fake.login_thread is not None
    assert fake.login_thread != event_loop_thread

    moved = await controller.move("right", duration_ms=100, speed=5)
    assert moved["status"] == "ok"
    assert fake.move_calls[0][0:3] == ("right", 5, False)
    assert fake.move_calls[0][3] != event_loop_thread
    assert fake.move_calls[-1][0:3] == ("right", 5, True)
    assert fake.move_calls[-1][3] != event_loop_thread

    preset = await controller.goto_preset(3)
    assert preset["status"] == "ok"
    assert fake.preset_calls[-1][0:2] == ("goto", 3)
    assert fake.preset_calls[-1][2] != event_loop_thread

    await asyncio.to_thread(controller.stop)
    assert fake.shutdown_calls
    assert fake.shutdown_calls[0] != event_loop_thread


@pytest.mark.asyncio
async def test_ptz_without_sdk_degrades_to_rtsp_only() -> None:
    with pytest.raises(HikSDKUnavailable):
        HikLinuxSDK(sdk_dir="").load()

    config = HikCameraConfig(
        camera_ip="192.168.0.184",
        verification_code="ABC123",
        sdk_dir="",
        bridge_url="",
    )
    controller = HikCameraController(config)
    controller.set_event_loop(asyncio.get_running_loop())
    controller.start()
    for _ in range(100):
        if controller.status()["initialized"]:
            break
        await asyncio.sleep(0.01)
    assert controller.mode == "rtsp_only"
    probe = await controller.probe()
    assert probe["mode"] == "rtsp_only"
    assert probe["available"] is False
    move = await controller.move("up")
    assert move["status"] == "error"
    preset = await controller.goto_preset(1)
    assert preset["status"] == "error"
    await asyncio.to_thread(controller.stop)


@pytest.mark.asyncio
async def test_camera_plugin_tools() -> None:
    class FakeStream:
        def get_status(self) -> dict[str, object]:
            return {
                "enabled": True,
                "connected": True,
                "fps": 14.5,
                "last_frame_age_s": 0.2,
                "last_frame_ts": 123.0,
                "rtsp_url": (
                    "rtsp://admin:****@192.168.0.184:554"
                    "/h264/ch1/main/av_stream"
                ),
            }

    class FakeHik:
        mode = "linux_sdk"

        def status(self) -> dict[str, object]:
            return {
                "mode": "linux_sdk",
                "available": True,
                "last_error": None,
            }

        async def move(
            self,
            direction: str,
            *,
            duration_ms: int = 500,
            speed: int = 4,
        ) -> dict[str, object]:
            return {
                "status": "ok",
                "direction": direction,
                "duration_ms": duration_ms,
                "speed": speed,
            }

        async def goto_preset(self, preset_index: int) -> dict[str, object]:
            return {"status": "ok", "preset_index": preset_index}

        async def set_preset(self, preset_index: int) -> dict[str, object]:
            return {"status": "ok", "preset_index": preset_index}

    plugin = CameraPlugin(  # type: ignore[arg-type]
        FakeStream(),
        FakeHik(),
        settle_delay_s=0,
    )
    registry = ToolRegistry()
    plugin.register(registry)
    assert registry.get("camera_status") is not None
    assert registry.get("camera_ptz_move") is not None
    assert registry.get("camera_goto_preset") is not None
    assert registry.get("camera_set_preset") is not None
    assert (
        registry.get("camera_status").default_risk  # type: ignore[union-attr]
        == RiskLevel.L1
    )
    assert (
        registry.get("camera_ptz_move").default_risk  # type: ignore[union-attr]
        == RiskLevel.L2
    )
    assert (
        registry.get("camera_set_preset").default_risk  # type: ignore[union-attr]
        == RiskLevel.L2
    )
    status = await registry.call_tool("camera_status", {})
    assert status["connected"] is True
    assert status["fps"] == 14.5
    assert status["ptz_mode"] == "linux_sdk"
    moved = await registry.call_tool(
        "camera_ptz_move",
        {"direction": "up", "duration_ms": 500, "speed": 4},
    )
    assert moved["status"] == "ok"
    preset = await registry.call_tool(
        "camera_goto_preset",
        {"preset_index": 3},
    )
    assert preset["status"] == "ok"
    stored = await registry.call_tool(
        "camera_set_preset",
        {"preset_index": 3},
    )
    assert stored["status"] == "ok"


def test_ezviz_test_endpoint_mock(tmp_path: Path) -> None:
    app = create_app(
        _settings(
            tmp_path,
            hik_bridge_url="",
            hik_sdk_dir="",
        )
    )

    class FakeStream:
        def __init__(self) -> None:
            self.reloads: list[EzvizStreamConfig] = []
            self.probe_result: dict[str, object] = {
                "ok": True,
                "latency_ms": 42,
                "message": "RTSP 拉流正常",
                "detail": {
                    "transport": "udp",
                    "url": (
                        "rtsp://admin:****@192.168.0.184:554"
                        "/h264/ch1/main/av_stream"
                    ),
                    "streams": {"video": True, "audio": True},
                },
            }

        def set_event_loop(self, loop: object) -> None:
            del loop

        async def areload(self, config: EzvizStreamConfig) -> None:
            self.reloads.append(config)

        async def probe(
            self,
            config: EzvizStreamConfig,
            *,
            timeout_s: float = 5.0,
        ) -> dict[str, object]:
            del config, timeout_s
            return self.probe_result

    class FakeHik:
        mode = "windows_bridge"

        def __init__(self) -> None:
            self.reloads: list[HikCameraConfig] = []

        def set_event_loop(self, loop: object) -> None:
            del loop

        async def areload(self, config: HikCameraConfig) -> None:
            self.reloads.append(config)

        async def probe(self) -> dict[str, object]:
            return {
                "mode": "windows_bridge",
                "available": True,
                "detail": "Windows Bridge 可用",
            }

    with TestClient(app) as client:
        stream = FakeStream()
        hik = FakeHik()
        app.state.ezviz_stream = stream
        app.state.hik_camera = hik
        updated = client.put(
            "/api/settings/ezviz",
            json={
                "enabled": True,
                "ip": "192.168.0.184",
                "username": "admin",
                "verification_code": "ABCDEF",
                "stream_path": "/h264/ch1/main/av_stream",
            },
        )
        assert updated.status_code == 200
        assert stream.reloads
        assert hik.reloads

        result = client.post("/api/settings/test/ezviz")
        assert result.status_code == 200
        body = result.json()
        assert body["ok"] is True
        assert body["latency_ms"] == 42
        assert body["message"] == body["summary"]
        assert "RTSP" in body["message"]
        assert body["detail"]["rtsp"]["ok"] is True
        assert body["detail"]["ptz"]["mode"] == "windows_bridge"
        assert "ABCDEF" not in result.text

        stream.probe_result = {
            "ok": False,
            "latency_ms": 1234,
            "message": "RTSP 认证失败（401）",
            "detail": {
                "transport": None,
                "url": (
                    "rtsp://admin:****@192.168.0.184:554"
                    "/h264/ch1/main/av_stream"
                ),
            },
        }
        failed = client.post("/api/settings/test/ezviz")
        assert failed.status_code == 200
        failed_body = failed.json()
        assert failed_body["ok"] is False
        assert "401" in failed_body["message"]
        assert "ABCDEF" not in failed.text


def test_health_reflects_ezviz_service_state(tmp_path: Path) -> None:
    app = create_app(
        _settings(
            tmp_path,
            hik_bridge_url="",
            hik_sdk_dir="",
        )
    )

    class FakeStream:
        is_enabled = True
        is_connected = True

    with TestClient(app) as client:
        app.state.ezviz_stream = FakeStream()
        body = client.get("/api/health").json()
        assert body["components"]["ezviz"] == {
            "enabled": True,
            "connected": True,
        }
