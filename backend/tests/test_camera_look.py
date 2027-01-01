"""T17-B tests: read-only on-demand camera_look with llama-swap guard."""

from __future__ import annotations

import asyncio
import base64
import builtins
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

import app.tools.camera_plugin as camera_plugin_module
from app.agent.orchestrator import MAX_TOOL_ROUNDS
from app.tools.camera_plugin import CameraPlugin
from app.tools.registry import RiskLevel, ToolRegistry


def _jpeg(width: int = 640, height: int = 480) -> bytes:
    image = Image.new("RGB", (width, height), (160, 40, 30))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=90)
    return buffer.getvalue()


class FakeStream:
    def __init__(
        self,
        *,
        jpeg: bytes | None = None,
        enabled: bool = True,
        connected: bool = True,
        frame_age_s: float | None = 0.12,
        last_frame_ts: float | None = None,
    ) -> None:
        self.jpeg = _jpeg() if jpeg is None else jpeg
        self.is_enabled = enabled
        self.is_connected = connected
        self.frame_age_s = frame_age_s
        self.last_frame_ts = last_frame_ts

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.is_enabled,
            "connected": self.is_connected,
            "fps": 15.0,
            "last_frame_age_s": self.frame_age_s,
            "last_frame_ts": self.last_frame_ts,
            "rtsp_url": "rtsp://admin:****@camera/stream",
        }

    def get_latest_jpeg(self) -> bytes | None:
        return self.jpeg


class FakeHik:
    mode = "linux_sdk"

    def __init__(
        self,
        stream: FakeStream | None = None,
        *,
        refresh_frame: bool = True,
    ) -> None:
        self.stream = stream
        self.refresh_frame = refresh_frame
        self.move_calls: list[tuple[str, int, int]] = []

    def status(self) -> dict[str, Any]:
        return {"mode": "linux_sdk", "available": True}

    async def move(
        self,
        direction: str,
        *,
        duration_ms: int = 500,
        speed: int = 4,
    ) -> dict[str, Any]:
        self.move_calls.append((direction, duration_ms, speed))
        if self.stream is not None and self.refresh_frame:
            base_ts = self.stream.last_frame_ts
            self.stream.last_frame_ts = (
                101.0 if base_ts is None else base_ts + 1.0
            )
        return {
            "status": "ok",
            "direction": direction,
            "duration_ms": duration_ms,
            "speed": speed,
            "mode": "linux_sdk",
        }


class FakeVision:
    def get_status(self) -> dict[str, Any]:
        return {"is_infrared_night": True, "present": True}


class FakeStore:
    def __init__(self, vision_model: str = "follow_active") -> None:
        self.vision_model = vision_model

    async def get_llm_runtime(self) -> dict[str, Any]:
        return {
            "chat_model": "glm-5.3-flash",
            "vision_model": self.vision_model,
        }


class FakeLLM:
    def __init__(
        self,
        *,
        text: str = "桌上有红茶和键盘，屋里关着灯。",
        error: Exception | None = None,
        model: str = "glm-5.3-flash",
    ) -> None:
        self.text = text
        self.error = error
        self.model = model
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
                "messages": messages,
                "model": model,
                "max_tokens": max_tokens,
                "timeout": timeout,
            }
        )
        if self.error is not None:
            raise self.error
        return SimpleNamespace(text=self.text)


def _plugin(
    *,
    stream: FakeStream | None = None,
    llm: FakeLLM | None = None,
    store: FakeStore | None = None,
    vision: FakeVision | None = None,
) -> tuple[CameraPlugin, FakeLLM, ToolRegistry]:
    client = llm or FakeLLM()
    camera = CameraPlugin(
        stream or FakeStream(),
        FakeHik(),
        settings_store=store or FakeStore(),
        llm_client_getter=lambda: client,
        vision_pipeline=vision or FakeVision(),
    )
    registry = ToolRegistry()
    camera.register(registry)
    return camera, client, registry


def _target_json(**overrides: Any) -> str:
    payload: dict[str, Any] = {
        "description": "桌上有一只水杯。",
        "target_visible": "partial",
        "target_position": "bottom",
        "offset_level": "medium",
    }
    payload.update(overrides)
    return json.dumps(payload, ensure_ascii=False)


@pytest.mark.asyncio
async def test_camera_look_is_l1_follow_active_and_returns_metadata() -> None:
    camera, llm, registry = _plugin()
    tool = registry.get("camera_look")
    assert tool is not None
    assert tool.default_risk == RiskLevel.L1

    result = await registry.call_tool("camera_look", {})

    assert result["status"] == "ok"
    assert result["ok"] is True
    assert result["description"] == "桌上有红茶和键盘，屋里关着灯。"
    assert result["text"] == result["description"]
    assert result["is_infrared_night"] is True
    assert result["frame_age_s"] == 0.12
    call = llm.calls[0]
    assert call["model"] == "glm-5.3-flash"
    assert call["model"] != "follow_active"
    assert call["max_tokens"] == 200
    assert call["timeout"] == 20.0
    content = call["messages"][1]["content"]
    assert any(
        item.get("type") == "image_url"
        and item["image_url"]["url"].startswith("data:image/jpeg;base64,")
        for item in content
    )
    assert any(
        item.get("type") == "text"
        and "当前画面" in item.get("text", "")
        for item in content
    )

    store = FakeStore(vision_model="qwen-vl")
    explicit, explicit_llm, _ = _plugin(store=store)
    await explicit.camera_look({})
    assert explicit_llm.calls[0]["model"] == "qwen-vl"

    missing_llm = CameraPlugin(
        FakeStream(),
        FakeHik(),
        settings_store=store,
        llm_client_getter=lambda: None,
    )
    no_model = await missing_llm.camera_look({})
    assert no_model["status"] == "error"
    assert "视觉语言模型" in no_model["message"]


@pytest.mark.asyncio
async def test_camera_look_downscales_large_frame_in_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _forbid_write(*args: Any, **kwargs: Any) -> Any:
        del args, kwargs
        raise AssertionError("unexpected disk write")

    monkeypatch.setattr(Path, "write_bytes", _forbid_write)
    monkeypatch.setattr(Path, "write_text", _forbid_write)
    monkeypatch.setattr(builtins, "open", _forbid_write)

    large = _jpeg(2000, 1000)
    llm = FakeLLM()
    camera = CameraPlugin(
        FakeStream(jpeg=large),
        FakeHik(),
        settings_store=FakeStore(),
        llm_client_getter=lambda: llm,
        vision_pipeline=FakeVision(),
    )
    result = await camera.camera_look({})
    assert result["status"] == "ok"
    assert result["image_width"] == 1280
    assert result["image_height"] == 640
    messages = llm.calls[0]["messages"]
    image_item = next(
        item
        for item in messages[1]["content"]
        if item.get("type") == "image_url"
    )
    encoded = image_item["image_url"]["url"].split(",", 1)[1]
    with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
        assert image.size == (1280, 640)


@pytest.mark.asyncio
async def test_camera_look_degrades_when_no_frame_or_vlm_fails() -> None:
    no_frame, no_frame_llm, _ = _plugin(stream=FakeStream(jpeg=b""))
    result = await no_frame.camera_look({})
    assert result["status"] == "error"
    assert "当前未获取到摄像头画面" in result["message"]
    assert no_frame_llm.calls == []

    disabled, _, _ = _plugin(stream=FakeStream(enabled=False))
    result = await disabled.camera_look({})
    assert result["status"] == "error"
    assert "当前未获取到摄像头画面" in result["message"]

    broken, _, _ = _plugin(llm=FakeLLM(error=RuntimeError("vision unsupported")))
    result = await broken.camera_look({})
    assert result["status"] == "error"
    assert result["ok"] is False
    assert "画面识别失败" in result["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("visible", "position", "offset", "expected"),
    [
        (
            "partial",
            "bottom",
            "medium",
            {"direction": "down", "duration_ms": 650, "speed": 4},
        ),
        (
            "partial",
            "right",
            "large",
            {"direction": "right", "duration_ms": 1100, "speed": 5},
        ),
        (
            "partial",
            "top_left",
            "slight",
            {"direction": "up_left", "duration_ms": 350, "speed": 3},
        ),
        (
            "partial",
            "bottom_right",
            "large",
            {"direction": "down_right", "duration_ms": 1100, "speed": 5},
        ),
        ("partial", "center", "medium", None),
        ("full", "bottom", "none", None),
        ("none", "unknown", "large", None),
    ],
)
async def test_camera_look_target_parses_grid_and_suggests_move(
    visible: str,
    position: str,
    offset: str,
    expected: dict[str, Any] | None,
) -> None:
    llm = FakeLLM(
        text=_target_json(
            target_visible=visible,
            target_position=position,
            offset_level=offset,
        )
    )
    camera, llm, registry = _plugin(llm=llm)

    result = await registry.call_tool(
        "camera_look",
        {"question": "桌面在哪里", "target": "桌面"},
    )

    assert result["status"] == "ok"
    assert result["target"] == "桌面"
    assert result["target_visible"] == visible
    assert result["target_position"] == position
    assert result["offset_level"] == offset
    assert result["suggested_move"] == expected
    assert result["description"] == "桌上有一只水杯。"
    assert result["target_parse_degraded"] is False
    call = llm.calls[0]
    assert call["max_tokens"] == 300
    prompt = call["messages"][1]["content"][0]["text"]
    assert "桌面" in prompt
    assert "target_visible" in prompt
    assert "JSON" in prompt


@pytest.mark.asyncio
async def test_camera_look_target_degrades_when_vlm_returns_text() -> None:
    raw = "桌上有红茶和键盘，屋里关着灯。"
    camera, llm, _ = _plugin(llm=FakeLLM(text=raw))

    result = await camera.camera_look(
        {"question": "看看桌子", "target": "桌面"}
    )

    assert result["status"] == "ok"
    assert result["ok"] is True
    assert result["description"] == raw
    assert result["text"] == raw
    assert result["target"] == "桌面"
    assert result["target_visible"] is None
    assert result["target_position"] is None
    assert result["offset_level"] is None
    assert result["suggested_move"] is None
    assert result["target_parse_degraded"] is True
    assert llm.calls[0]["max_tokens"] == 300


@pytest.mark.asyncio
async def test_camera_look_target_accepts_fenced_json() -> None:
    fenced = "```json\n" + _target_json() + "\n```"
    camera, _, _ = _plugin(llm=FakeLLM(text=fenced))

    result = await camera.camera_look(
        {"question": "看看桌子", "target": "桌面"}
    )

    assert result["status"] == "ok"
    assert result["target_visible"] == "partial"
    assert result["suggested_move"] == {
        "direction": "down",
        "duration_ms": 650,
        "speed": 4,
    }
    assert result["target_parse_degraded"] is False


@pytest.mark.asyncio
async def test_camera_ptz_move_waits_duration_and_frame_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(
        camera_plugin_module,
        "_async_sleep",
        _fake_sleep,
    )
    stream = FakeStream(last_frame_ts=100.0)
    hik = FakeHik(stream, refresh_frame=True)
    camera = CameraPlugin(stream, hik)

    result = await camera.camera_ptz_move(
        {"direction": "down", "duration_ms": 650, "speed": 4}
    )

    assert hik.move_calls == [("down", 650, 4)]
    assert sleeps == [pytest.approx(1.25)]
    assert result["settle_wait_s"] == pytest.approx(1.25)
    assert result["frame_refreshed"] is True


@pytest.mark.asyncio
async def test_camera_ptz_move_frame_refresh_wait_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(
        camera_plugin_module,
        "_async_sleep",
        _fake_sleep,
    )
    stream = FakeStream(last_frame_ts=100.0)
    hik = FakeHik(stream, refresh_frame=False)
    camera = CameraPlugin(stream, hik)

    result = await camera.camera_ptz_move(
        {"direction": "left", "duration_ms": 100, "speed": 4}
    )

    assert len(sleeps) == 9
    assert sum(sleeps) == pytest.approx(1.5)
    assert result["settle_wait_s"] == pytest.approx(1.5)
    assert result["frame_refreshed"] is False


@pytest.mark.asyncio
async def test_camera_ptz_move_settle_wait_does_not_block_loop() -> None:
    stream = FakeStream(last_frame_ts=100.0)
    hik = FakeHik(stream, refresh_frame=True)
    camera = CameraPlugin(stream, hik)
    ticks = 0
    stop = asyncio.Event()

    async def _ticker() -> None:
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.005)

    ticker = asyncio.create_task(_ticker())
    try:
        result = await camera.camera_ptz_move(
            {"direction": "right", "duration_ms": 300, "speed": 4},
            settle_delay_s=0.05,
        )
    finally:
        stop.set()
        await ticker

    assert result["settle_wait_s"] == pytest.approx(0.05)
    assert result["frame_refreshed"] is True
    assert ticks >= 1


@pytest.mark.asyncio
async def test_camera_ptz_move_settle_delay_zero_skips_wait() -> None:
    stream = FakeStream(last_frame_ts=100.0)
    hik = FakeHik(stream, refresh_frame=False)
    camera = CameraPlugin(stream, hik)
    started = time.monotonic()

    result = await camera.camera_ptz_move(
        {"direction": "left", "duration_ms": 3000, "speed": 4},
        settle_delay_s=0,
    )

    assert time.monotonic() - started < 0.5
    assert result["settle_wait_s"] == 0.0
    assert result["frame_refreshed"] is False


def test_max_tool_rounds_supports_multi_step_camera_search() -> None:
    assert MAX_TOOL_ROUNDS >= 10
