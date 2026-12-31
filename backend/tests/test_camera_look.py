"""T17-B tests: read-only on-demand camera_look with llama-swap guard."""

from __future__ import annotations

import base64
import builtins
import io
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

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
    ) -> None:
        self.jpeg = _jpeg() if jpeg is None else jpeg
        self.is_enabled = enabled
        self.is_connected = connected
        self.frame_age_s = frame_age_s

    def get_status(self) -> dict[str, Any]:
        return {
            "enabled": self.is_enabled,
            "connected": self.is_connected,
            "fps": 15.0,
            "last_frame_age_s": self.frame_age_s,
            "rtsp_url": "rtsp://admin:****@camera/stream",
        }

    def get_latest_jpeg(self) -> bytes | None:
        return self.jpeg


class FakeHik:
    mode = "linux_sdk"

    def status(self) -> dict[str, Any]:
        return {"mode": "linux_sdk", "available": True}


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
