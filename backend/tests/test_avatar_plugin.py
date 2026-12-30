from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.core.ws_manager import WSManager
from app.main import create_app
from app.tools.avatar_plugin import (
    APPEARANCE_SCHEMA,
    MOTIONS,
    TOOL_NAME,
    AvatarPlugin,
)
from app.tools.registry import (
    RiskLevel,
    ToolArgumentError,
    ToolRegistry,
)


class FakeWebSocket:
    """Minimal websocket double for WSManager broadcast assertions."""

    def __init__(self) -> None:
        self.frames: list[dict[str, Any]] = []

    async def send_json(self, frame: dict[str, Any]) -> None:
        self.frames.append(frame)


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
    return settings


@pytest.mark.asyncio
async def test_avatar_tool_registers_as_l1_and_broadcasts() -> None:
    ws_manager = WSManager()
    websocket = FakeWebSocket()
    await ws_manager.connect(websocket, client_id="web-1")

    plugin = AvatarPlugin(ws_manager)
    registry = ToolRegistry()
    plugin.register(registry)

    definition = registry.get(TOOL_NAME)
    assert definition is not None
    assert definition.plugin_id == "avatar"
    assert definition.default_risk == RiskLevel.L1
    assert registry.effective_risk(TOOL_NAME) == RiskLevel.L1
    assert registry.is_plugin_enabled("avatar") is True
    assert any(
        item["function"]["name"] == TOOL_NAME
        for item in registry.openai_tools()
    )

    result = await registry.call_tool(
        TOOL_NAME,
        {
            "accessories": {
                "尾巴": False,
                "黑框眼镜": True,
            },
            "body_type": "体型1",
            "expression": "爱心眼",
            "motion": "举手",
        },
    )

    assert result["ok"] is True
    assert result["broadcast"] == 1
    frame = websocket.frames[-1]
    assert frame["type"] == "avatar.appearance"
    payload = frame["payload"]
    assert payload["accessories"] == {
        "尾巴": False,
        "黑框眼镜": True,
    }
    assert payload["body_type"] == "体型1"
    assert payload["expression"] == "爱心眼"
    assert payload["motion"] == "举手"
    assert payload["reset_expression"] is False
    assert plugin.snapshot()["accessories"]["尾巴"] is False


@pytest.mark.asyncio
async def test_avatar_tool_normalizes_mutex_body_and_reset() -> None:
    ws_manager = WSManager()
    websocket = FakeWebSocket()
    await ws_manager.connect(websocket, client_id="web-2")

    plugin = AvatarPlugin(ws_manager)
    registry = ToolRegistry()
    plugin.register(registry)

    await registry.call_tool(
        TOOL_NAME,
        {"accessories": {"黑框眼镜": True}},
    )
    await registry.call_tool(
        TOOL_NAME,
        {"accessories": {"单片眼镜": True}},
    )
    payload = websocket.frames[-1]["payload"]
    assert payload["accessories"]["单片眼镜"] is True
    assert payload["accessories"]["黑框眼镜"] is False

    await registry.call_tool(TOOL_NAME, {"body_type": "体型2"})
    assert websocket.frames[-1]["payload"]["body_type"] == "体型2"

    await registry.call_tool(
        TOOL_NAME,
        {"accessories": {"尾巴": True}},
    )
    assert websocket.frames[-1]["payload"]["accessories"]["尾巴"] is True

    await registry.call_tool(
        TOOL_NAME,
        {"expression": "> <"},
    )
    assert websocket.frames[-1]["payload"]["expression"] == "> <"

    await registry.call_tool(
        TOOL_NAME,
        {"reset_expression": True},
    )
    payload = websocket.frames[-1]["payload"]
    assert payload["expression"] is None
    assert payload["reset_expression"] is True

    with pytest.raises(ToolArgumentError):
        await registry.call_tool(
            TOOL_NAME,
            {"expression": "不存在"},
        )
    with pytest.raises(ToolArgumentError):
        await registry.call_tool(
            TOOL_NAME,
            {"body_type": "体型4"},
        )
    with pytest.raises(ToolArgumentError):
        await registry.call_tool(
            TOOL_NAME,
            {"motion": "狗尾草"},
        )


def test_avatar_motion_enum_excludes_removed_grass() -> None:
    assert "狗尾草" not in MOTIONS
    motion_schema = APPEARANCE_SCHEMA["properties"]["motion"]
    assert isinstance(motion_schema, dict)
    assert "狗尾草" not in motion_schema["enum"]


def test_avatar_appearance_snapshot_is_sent_on_new_hello(
    tmp_path: Path,
) -> None:
    app = create_app(_settings(tmp_path))
    with TestClient(app) as client:
        tool_registry = app.state.tool_registry
        assert tool_registry is not None
        client.portal.call(
            tool_registry.call_tool,
            TOOL_NAME,
            {
                "accessories": {"尾巴": False},
                "expression": "爱心眼",
            },
        )

        with client.websocket_connect("/ws") as websocket:
            websocket.send_json(
                {
                    "type": "client.hello",
                    "ts": "2026-12-29T16:00:00+08:00",
                    "payload": {
                        "client_id": "web-new",
                        "render_mode": "live2d",
                        "eco_mode": "active",
                    },
                }
            )
            frame = websocket.receive_json()
            assert frame["type"] == "avatar.appearance"
            assert frame["payload"]["accessories"] == {
                "尾巴": False
            }
            assert frame["payload"]["expression"] == "爱心眼"
            assert frame["payload"]["reset_expression"] is False
