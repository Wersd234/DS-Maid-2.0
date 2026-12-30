"""T04 tests: settings centre, plugins/MCP, persona cards, assets and memories."""

from __future__ import annotations

import datetime as dt
import io
import json
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

from app.api import routes_settings
from app.config import Settings
from app.main import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]
CARD_PATH = REPO_ROOT / "data" / "character_cards" / "deepseek_maid.yaml"
CARD_TEXT = CARD_PATH.read_text(encoding="utf-8")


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
    (settings.character_cards_dir / "deepseek_maid.yaml").write_text(
        CARD_TEXT,
        encoding="utf-8",
    )
    return settings


def _db_rows(
    settings: Settings,
    sql: str,
    parameters: tuple[Any, ...] = (),
) -> list[tuple[Any, ...]]:
    path = settings.data_dir / "db" / "maid.db"
    connection = sqlite3.connect(path)
    try:
        return list(connection.execute(sql, parameters).fetchall())
    finally:
        connection.close()


def _zip_bytes(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return buffer.getvalue()


def test_settings_defaults_encryption_mask_and_hot_refresh(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        body = client.get("/api/settings").json()
        assert set(body) == {
            "llm",
            "display_eco",
            "persona",
            "ezviz",
            "audio",
            "vision",
        }
        assert body["llm"]["base_url"] == "http://llm.invalid/v1"
        assert body["llm"]["chat_model"] == "test-model"
        assert body["llm"]["vision_model"] == "follow_active"
        assert body["llm"]["api_key"]["configured"] is True
        assert body["llm"]["api_key"]["masked"].startswith("****")
        assert "test-key" not in json.dumps(body)
        assert body["ezviz"]["verification_code"] == {
            "configured": False,
            "masked": "",
        }
        assert body["display_eco"]["render_mode"] == "live2d"
        legacy_mode = client.put(
            "/api/settings/display_eco",
            json={"render_mode": "vrm"},
        )
        assert legacy_mode.status_code == 200
        assert legacy_mode.json()["render_mode"] == "live2d"
        assert body["audio"]["wake_words"] == [
            "大肥鱼",
            "小鲸鱼",
            "deepseek",
            "ds",
            "深汐",
        ]
        assert body["vision"]["sample_interval_sec"] == 15

        old_client = app.state.llm_client
        assert old_client is not None
        response = client.put(
            "/api/settings/llm",
            json={"api_key": "sk-super-secret-1234", "temperature": 0.5},
        )
        assert response.status_code == 200
        assert response.json()["api_key"] == {
            "configured": True,
            "masked": "****1234",
        }
        assert app.state.llm_client is app.state.orchestrator.llm_client
        assert app.state.llm_client is not old_client
        assert app.state.llm_client.model == "test-model"

        rows = _db_rows(
            settings,
            "SELECT config_json FROM app_settings WHERE section = ?",
            ("llm",),
        )
        assert len(rows) == 1
        stored_text = rows[0][0]
        assert "sk-super-secret-1234" not in stored_text
        stored = json.loads(stored_text)
        token = stored["api_key"]["__enc__"]
        assert token

        for secret_placeholder in (
            None,
            "",
            "****1234",
            {"configured": True, "masked": "****1234"},
        ):
            preserved = client.put(
                "/api/settings/llm",
                json={"api_key": secret_placeholder},
            )
            assert preserved.status_code == 200
            assert preserved.json()["api_key"] == {
                "configured": True,
                "masked": "****1234",
            }
            current = json.loads(
                _db_rows(
                    settings,
                    "SELECT config_json FROM app_settings WHERE section = ?",
                    ("llm",),
                )[0][0]
            )
            assert current["api_key"]["__enc__"] == token

        ezviz = client.put(
            "/api/settings/ezviz",
            json={"verification_code": "ABCDEF"},
        )
        assert ezviz.status_code == 200
        assert ezviz.json()["verification_code"] == {
            "configured": True,
            "masked": "****CDEF",
        }
        ezviz_raw = _db_rows(
            settings,
            "SELECT config_json FROM app_settings WHERE section = ?",
            ("ezviz",),
        )[0][0]
        assert "ABCDEF" not in ezviz_raw
        assert json.loads(ezviz_raw)["verification_code"]["__enc__"]

        display = client.put(
            "/api/settings/display_eco",
            json={"target_fps": 60, "eco_away_timeout_min": 2},
        )
        assert display.status_code == 200
        assert display.json()["target_fps"] == 60
        assert display.json()["eco_away_timeout_min"] == 2

        invalid = client.put(
            "/api/settings/llm",
            json={"temperature": 99},
        )
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "SETTINGS_VALIDATION_ERROR"

        missing = client.put("/api/settings/unknown", json={"x": 1})
        assert missing.status_code == 404
        assert (
            missing.json()["error"]["code"]
            == "SETTINGS_SECTION_NOT_FOUND"
        )


def test_settings_test_harness_and_mock_llm(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    requests: list[tuple[str, dict[str, str]]] = []

    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"data": [{"id": "test-model"}, {"id": "other"}]}

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            del args
            return False

        async def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
        ) -> FakeResponse:
            requests.append((url, dict(headers or {})))
            return FakeResponse()

    with TestClient(app) as client:
        harness = client.post("/api/settings/test/harness")
        assert harness.status_code == 200
        harness_body = harness.json()
        assert harness_body["ok"] is True
        assert isinstance(harness_body["latency_ms"], int)
        assert harness_body["latency_ms"] >= 0
        assert "探针正常" in harness_body["summary"]

        monkeypatch.setattr(
            routes_settings.httpx,
            "AsyncClient",
            FakeAsyncClient,
        )
        llm = client.post("/api/settings/test/llm")
        assert llm.status_code == 200
        llm_body = llm.json()
        assert llm_body["ok"] is True
        assert isinstance(llm_body["latency_ms"], int)
        assert "test-model" in llm_body["summary"]
        assert requests[-1][0] == "http://llm.invalid/v1/models"
        assert requests[-1][1]["Authorization"] == "Bearer test-key"

        unsupported = client.post("/api/settings/test/ezviz")
        assert unsupported.status_code == 200
        unsupported_body = unsupported.json()
        assert unsupported_body["ok"] is False
        assert unsupported_body["latency_ms"] is None
        assert unsupported_body["summary"]

        unknown = client.post("/api/settings/test/not-a-target")
        assert unknown.status_code == 404
        assert (
            unknown.json()["error"]["code"]
            == "UNKNOWN_TEST_TARGET"
        )


def test_plugins_mcp_and_sensitive_plugin_configs(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        listing = client.get("/api/plugins")
        assert listing.status_code == 200
        plugins = listing.json()["plugins"]
        ids = {plugin["plugin_id"] for plugin in plugins}
        assert {"harness", "nextcloud", "discord"} <= ids

        harness = next(
            plugin for plugin in plugins if plugin["plugin_id"] == "harness"
        )
        assert harness["plugin_type"] == "builtin"
        assert harness["tools"]
        assert harness["tools"][0]["risk_level"] == "L1"

        update = client.put(
            "/api/plugins/harness",
            json={
                "enabled": False,
                "risk_overrides": {"system_get_overview": "L3"},
            },
        )
        assert update.status_code == 200
        assert update.json()["enabled"] is False
        assert app.state.tool_registry.is_plugin_enabled("harness") is False
        assert (
            app.state.tool_registry.effective_risk("system_get_overview").value
            == "L3"
        )

        enabled = client.put("/api/plugins/harness", json={"enabled": True})
        assert enabled.status_code == 200
        assert app.state.tool_registry.is_plugin_enabled("harness") is True

        nextcloud = client.put(
            "/api/plugins/nextcloud",
            json={
                "enabled": True,
                "config": {
                    "base_url": "https://nextcloud.invalid",
                    "username": "maid",
                    "app_password": "nextcloud-secret-password",
                },
            },
        )
        assert nextcloud.status_code == 200
        assert nextcloud.json()["config"]["app_password"] == {
            "configured": True,
            "masked": "****word",
        }
        raw_nextcloud = _db_rows(
            settings,
            "SELECT config_json FROM plugin_configs WHERE plugin_id = ?",
            ("nextcloud",),
        )[0][0]
        assert "nextcloud-secret-password" not in raw_nextcloud
        nextcloud_token = json.loads(raw_nextcloud)["app_password"]["__enc__"]

        preserved = client.put(
            "/api/plugins/nextcloud",
            json={"config": {"app_password": ""}},
        )
        assert preserved.status_code == 200
        assert preserved.json()["config"]["app_password"] == {
            "configured": True,
            "masked": "****word",
        }
        raw_after = _db_rows(
            settings,
            "SELECT config_json FROM plugin_configs WHERE plugin_id = ?",
            ("nextcloud",),
        )[0][0]
        assert json.loads(raw_after)["app_password"]["__enc__"] == nextcloud_token

        discord = client.put(
            "/api/plugins/discord",
            json={"config": {"bot_token": "discord-token-9876"}},
        )
        assert discord.status_code == 200
        assert discord.json()["config"]["bot_token"] == {
            "configured": True,
            "masked": "****9876",
        }
        raw_discord = _db_rows(
            settings,
            "SELECT config_json FROM plugin_configs WHERE plugin_id = ?",
            ("discord",),
        )[0][0]
        assert "discord-token-9876" not in raw_discord

        created = client.post(
            "/api/plugins/mcp",
            json={
                "name": "filesystem",
                "transport": "sse",
                "url": "http://mcp.invalid/sse",
                "enabled": True,
            },
        )
        assert created.status_code == 200
        created_body = created.json()
        assert created_body["plugin_id"] == "mcp:filesystem"
        assert created_body["plugin_type"] == "mcp"
        assert created_body["config"]["transport"] == "sse"
        assert created_body["config"]["url"] == "http://mcp.invalid/sse"
        assert app.state.tool_registry.is_plugin_enabled("mcp:filesystem") is True

        duplicate = client.post(
            "/api/plugins/mcp",
            json={
                "name": "filesystem",
                "transport": "sse",
                "url": "http://mcp.invalid/sse",
            },
        )
        assert duplicate.status_code == 409
        assert duplicate.json()["error"]["code"] == "MCP_ALREADY_EXISTS"

        missing_url = client.post(
            "/api/plugins/mcp",
            json={"name": "bad-sse", "transport": "sse"},
        )
        assert missing_url.status_code == 422

        missing_command = client.post(
            "/api/plugins/mcp",
            json={"name": "bad-stdio", "transport": "stdio"},
        )
        assert missing_command.status_code == 422

        stdio = client.post(
            "/api/plugins/mcp",
            json={
                "plugin_id": "mcp:local",
                "transport": "stdio",
                "command": "npx",
                "args": ["-y", "example-mcp"],
            },
        )
        assert stdio.status_code == 200
        assert stdio.json()["config"]["command"] == "npx"
        assert stdio.json()["config"]["args"] == ["-y", "example-mcp"]

        listed = client.get("/api/plugins").json()
        assert any(
            plugin["plugin_id"] == "mcp:local"
            for plugin in listed["mcp_servers"]
        )

        deleted = client.delete("/api/plugins/mcp/mcp:filesystem")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert not any(
            plugin["plugin_id"] == "mcp:filesystem"
            for plugin in client.get("/api/plugins").json()["plugins"]
        )
        assert client.delete("/api/plugins/mcp/mcp:filesystem").status_code == 404

        unknown = client.put("/api/plugins/does-not-exist", json={"enabled": True})
        assert unknown.status_code == 404
        assert unknown.json()["error"]["code"] == "PLUGIN_NOT_FOUND"


def test_persona_cards_read_reject_invalid_yaml_and_hot_reload(
    tmp_path: Path,
) -> None:
    settings = _settings(tmp_path)
    card_path = settings.character_cards_dir / "deepseek_maid.yaml"
    app = create_app(settings)
    with TestClient(app) as client:
        listing = client.get("/api/persona/cards")
        assert listing.status_code == 200
        cards = listing.json()["cards"]
        assert len(cards) == 1
        assert cards[0]["filename"] == "deepseek_maid.yaml"
        assert cards[0]["valid"] is True
        assert cards[0]["active"] is True

        detail = client.get("/api/persona/cards/deepseek_maid.yaml")
        assert detail.status_code == 200
        detail_body = detail.json()
        assert detail_body["valid"] is True
        assert detail_body["yaml"] == CARD_TEXT
        assert detail_body["parsed"]["meta"]["card_id"]

        original = card_path.read_text(encoding="utf-8")

        invalid_yaml = client.put(
            "/api/persona/cards/deepseek_maid.yaml",
            json={"yaml": "meta: [unclosed"},
        )
        assert invalid_yaml.status_code == 422
        assert (
            invalid_yaml.json()["error"]["code"]
            == "PERSONA_YAML_INVALID"
        )
        assert card_path.read_text(encoding="utf-8") == original

        invalid_schema = client.put(
            "/api/persona/cards/deepseek_maid.yaml",
            json={"yaml": 'schema_version: "1.0"\nmeta: {}\n'},
        )
        assert invalid_schema.status_code == 422
        assert (
            invalid_schema.json()["error"]["code"]
            == "PERSONA_CARD_INVALID"
        )
        assert card_path.read_text(encoding="utf-8") == original

        traversal = client.put(
            "/api/persona/cards/..%5Cevil.yaml",
            json={"yaml": original},
        )
        assert traversal.status_code == 400
        assert (
            traversal.json()["error"]["code"]
            == "INVALID_PERSONA_FILENAME"
        )
        assert not (settings.character_cards_dir.parent / "evil.yaml").exists()

        bad_suffix = client.put(
            "/api/persona/cards/not-a-card.txt",
            json={"yaml": original},
        )
        assert bad_suffix.status_code == 400
        assert (
            bad_suffix.json()["error"]["code"]
            == "INVALID_PERSONA_FILENAME"
        )

        data = yaml.safe_load(original)
        data["identity"]["default_user_title"] = "主人大人"
        new_yaml = yaml.safe_dump(
            data,
            allow_unicode=True,
            sort_keys=False,
        )
        saved = client.put(
            "/api/persona/cards/deepseek_maid.yaml",
            json={"yaml": new_yaml},
        )
        assert saved.status_code == 200
        saved_body = saved.json()
        assert saved_body["reloaded"] is True
        assert saved_body["valid"] is True
        assert saved_body["active"] is True
        assert saved_body["parsed"]["identity"]["default_user_title"] == "主人大人"
        assert (
            saved_body["avatar_binding"]["mood_map"]["happy"]["vrm_blendshape"]
            == app.state.persona.avatar_binding_payload()["mood_map"]["happy"][
                "vrm_blendshape"
            ]
        )
        assert app.state.persona.card.identity.default_user_title == "主人大人"
        assert app.state.persona.active_filename == "deepseek_maid.yaml"
        persona_settings = client.get("/api/settings").json()["persona"]
        assert persona_settings["active_card_file"] == "deepseek_maid.yaml"


def test_assets_list_recursive_and_upload_security(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assets = settings.assets_dir
    vrm_dir = assets / "vrm"
    live2d_dir = assets / "live2d"
    model_dir = live2d_dir / "DeepSeek免费公皮" / "DeepSeek"
    room_dir = assets / "room"
    for directory in (vrm_dir, model_dir, room_dir):
        directory.mkdir(parents=True, exist_ok=True)

    (vrm_dir / "maid.vrm").write_bytes(b"vrm-model")
    (vrm_dir / "sub").mkdir()
    (vrm_dir / "sub" / "room.glb").write_bytes(b"glb-model")
    model3_bytes = b'{"FileReferences":{"Moc":"maid.moc3"}}'
    moc3_bytes = b"moc3-internal-bytes"
    (model_dir / "大肥鱼.model3.json").write_bytes(model3_bytes)
    (model_dir / "大肥鱼.moc3").write_bytes(moc3_bytes)
    exp3_dir = model_dir / "Exp3"
    animation_dir = model_dir / "Animation"
    exp3_dir.mkdir()
    animation_dir.mkdir()
    (exp3_dir / "兔牙.exp3.json").write_bytes(b'{"Parameters":[]}')
    (animation_dir / "IDLE.motion3.json").write_bytes(
        b'{"Meta":{"Duration":1.0}}'
    )
    (live2d_dir / "room_concept.png").write_bytes(b"png-background")
    (live2d_dir / "night.webm").write_bytes(b"webm-background")
    (room_dir / "extra_room.glb").write_bytes(b"room-glb")

    app = create_app(settings)
    with TestClient(app) as client:
        listed = client.get("/api/assets/list")
        assert listed.status_code == 200
        assets_body = listed.json()
        assert "vrm/maid.vrm" in assets_body["vrm"]
        assert "vrm/sub/room.glb" in assets_body["vrm"]
        assert (
            "live2d/DeepSeek免费公皮/DeepSeek/大肥鱼.model3.json"
            in assets_body["live2d"]
        )
        live2d_item = next(
            item
            for item in assets_body["items"]
            if item["category"] == "live2d"
            and item["path"].endswith("大肥鱼.model3.json")
        )
        assert live2d_item["expressions"] == [
            "live2d/DeepSeek免费公皮/DeepSeek/Exp3/兔牙.exp3.json"
        ]
        assert live2d_item["motions"] == [
            "live2d/DeepSeek免费公皮/DeepSeek/Animation/IDLE.motion3.json"
        ]
        assert (model_dir / "大肥鱼.model3.json").read_bytes() == model3_bytes
        assert (model_dir / "大肥鱼.moc3").read_bytes() == moc3_bytes
        assert "live2d/room_concept.png" in assets_body["backgrounds"]
        assert "live2d/night.webm" in assets_body["backgrounds"]
        assert "room/extra_room.glb" in assets_body["room"]
        assert (model_dir / "大肥鱼.moc3").exists()

        traversal = client.post(
            "/api/assets/upload?category=vrm",
            files={
                "file": (
                    "../evil.vrm",
                    b"evil",
                    "application/octet-stream",
                )
            },
        )
        assert traversal.status_code == 400
        assert (
            traversal.json()["error"]["code"]
            == "INVALID_ASSET_FILENAME"
        )
        assert not (assets / "evil.vrm").exists()

        windows_traversal = client.post(
            "/api/assets/upload?category=vrm",
            files={
                "file": (
                    "..\\evil.vrm",
                    b"evil",
                    "application/octet-stream",
                )
            },
        )
        assert windows_traversal.status_code == 400
        assert not (assets / "evil.vrm").exists()

        unsupported = client.post(
            "/api/assets/upload?category=vrm",
            files={"file": ("script.exe", b"x", "application/octet-stream")},
        )
        assert unsupported.status_code == 400
        assert (
            unsupported.json()["error"]["code"]
            == "UNSUPPORTED_ASSET_TYPE"
        )

        uploaded = client.post(
            "/api/assets/upload?category=vrm",
            files={"file": ("new_model.vrm", b"model-bytes")},
        )
        assert uploaded.status_code == 200
        uploaded_body = uploaded.json()
        assert uploaded_body["path"] == "vrm/new_model.vrm"
        assert (assets / "vrm" / "new_model.vrm").read_bytes() == b"model-bytes"

        background = client.post(
            "/api/assets/upload?category=live2d",
            files={"file": ("bg2.mp4", b"video-bytes")},
        )
        assert background.status_code == 200
        assert background.json()["path"] == "live2d/bg2.mp4"

        zip_slip_payload = _zip_bytes(
            {
                "../evil.txt": b"evil",
                "model/keep.model3.json": b"{}",
            }
        )
        zip_slip = client.post(
            "/api/assets/upload?category=live2d",
            files={
                "file": (
                    "model.zip",
                    zip_slip_payload,
                    "application/zip",
                )
            },
        )
        assert zip_slip.status_code == 400
        assert zip_slip.json()["error"]["code"] == "ZIP_SLIP"
        assert not (assets / "evil.txt").exists()
        assert not (live2d_dir / "model").exists()

        valid_payload = _zip_bytes(
            {
                "DeepSeek/大肥鱼.model3.json": b'{"ok":true}',
                "DeepSeek/textures/tex.png": b"png",
            }
        )
        valid_zip = client.post(
            "/api/assets/upload?category=live2d",
            files={
                "file": (
                    "DeepSeek.zip",
                    valid_payload,
                    "application/zip",
                )
            },
        )
        assert valid_zip.status_code == 200
        valid_body = valid_zip.json()
        assert "live2d/DeepSeek/大肥鱼.model3.json" in valid_body["files"]
        assert (
            "live2d/DeepSeek/大肥鱼.model3.json"
            in valid_body["model3_json"]
        )
        assert (
            live2d_dir / "DeepSeek" / "大肥鱼.model3.json"
        ).read_bytes() == b'{"ok":true}'
        assert (
            live2d_dir / "DeepSeek" / "textures" / "tex.png"
        ).read_bytes() == b"png"

        duplicate_zip = client.post(
            "/api/assets/upload?category=live2d",
            files={
                "file": (
                    "DeepSeek.zip",
                    valid_payload,
                    "application/zip",
                )
            },
        )
        assert duplicate_zip.status_code == 409
        assert (
            duplicate_zip.json()["error"]["code"]
            == "ASSET_ALREADY_EXISTS"
        )
        assert (
            live2d_dir / "DeepSeek" / "大肥鱼.model3.json"
        ).read_bytes() == b'{"ok":true}'
        assert "live2d/DeepSeek/大肥鱼.model3.json" in (
            client.get("/api/assets/list").json()["live2d"]
        )


def test_memories_crud_and_proactive_dnd(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        assert client.get("/api/memories").json()["items"] == []

        created = client.post(
            "/api/memories",
            json={
                "category": "preference",
                "content": "喜欢红茶",
                "importance": 5,
            },
        )
        assert created.status_code == 200
        memory = created.json()
        memory_id = memory["id"]
        assert memory["category"] == "preference"
        assert memory["content"] == "喜欢红茶"
        assert memory["importance"] == 5
        assert memory["enabled"] is True
        assert memory["source_channel"] == "manual"

        invalid = client.post(
            "/api/memories",
            json={"category": "unknown", "content": "x"},
        )
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "MEMORY_INVALID"

        listed = client.get("/api/memories").json()
        assert listed["count"] == 1
        assert listed["items"][0]["id"] == memory_id

        updated = client.put(
            f"/api/memories/{memory_id}",
            json={
                "content": "更喜欢红茶",
                "importance": 4,
                "enabled": False,
            },
        )
        assert updated.status_code == 200
        updated_body = updated.json()
        assert updated_body["content"] == "更喜欢红茶"
        assert updated_body["importance"] == 4
        assert updated_body["enabled"] is False

        missing_update = client.put(
            "/api/memories/not-a-memory",
            json={"enabled": True},
        )
        assert missing_update.status_code == 404
        assert (
            missing_update.json()["error"]["code"]
            == "MEMORY_NOT_FOUND"
        )

        dnd = client.post("/api/proactive/dnd", json={"minutes": 120})
        assert dnd.status_code == 200
        dnd_until = dnd.json()["dnd_until"]
        assert dnd_until is not None
        deadline = dt.datetime.fromisoformat(dnd_until)
        assert deadline.tzinfo is not None
        assert isinstance(app.state.dnd_until, dt.datetime)
        rows = _db_rows(
            settings,
            "SELECT value_text FROM proactive_state WHERE key = ?",
            ("dnd_until",),
        )
        assert rows and rows[0][0] == dnd_until

        cleared = client.post("/api/proactive/dnd", json={"minutes": 0})
        assert cleared.status_code == 200
        assert cleared.json() == {"dnd_until": None}
        assert app.state.dnd_until is None
        assert not _db_rows(
            settings,
            "SELECT value_text FROM proactive_state WHERE key = ?",
            ("dnd_until",),
        )

        invalid_dnd = client.post("/api/proactive/dnd", json={"minutes": -1})
        assert invalid_dnd.status_code == 422

        deleted = client.delete(f"/api/memories/{memory_id}")
        assert deleted.status_code == 200
        assert deleted.json()["deleted"] is True
        assert client.get("/api/memories").json()["items"] == []
        assert client.delete(f"/api/memories/{memory_id}").status_code == 404


def test_llm_models_endpoint_lists_upstream_models(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    requests: list[tuple[str, dict[str, str]]] = []
    client_options: list[dict[str, Any]] = []

    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {
                "data": [
                    {"id": "model-b"},
                    {"id": "model-a"},
                    {"id": "model-b"},
                ]
            }

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            client_options.append(kwargs)

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            del args
            return False

        async def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
        ) -> FakeResponse:
            requests.append((url, dict(headers or {})))
            return FakeResponse()

    monkeypatch.setattr(
        routes_settings.httpx,
        "AsyncClient",
        FakeAsyncClient,
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/settings/llm/models",
            json={
                "base_url": "http://new-llm.invalid/v1/",
                "api_key": "fresh-key",
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body == {
            "ok": True,
            "models": ["model-a", "model-b"],
            "count": 2,
            "message": "已获取 2 个可用模型",
        }
        assert requests == [
            (
                "http://new-llm.invalid/v1/models",
                {
                    "Accept": "application/json",
                    "Authorization": "Bearer fresh-key",
                },
            )
        ]
        assert client_options
        assert client_options[0]["timeout"] == 8.0
        assert client_options[0]["follow_redirects"] is False
        assert "fresh-key" not in response.text


def test_llm_models_endpoint_redacts_401_and_timeout(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    secret = "super-secret-models-key"

    class FakeResponse:
        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

        def json(self) -> dict[str, Any]:
            return {"error": "unauthorized"}

    class UnauthorizedClient:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        async def __aenter__(self) -> UnauthorizedClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            del args
            return False

        async def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
        ) -> FakeResponse:
            del url, headers
            return FakeResponse(401)

    class TimeoutClient:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        async def __aenter__(self) -> TimeoutClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            del args
            return False

        async def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
        ) -> FakeResponse:
            del url, headers
            raise routes_settings.httpx.ReadTimeout("timed out")

    with TestClient(app) as client:
        monkeypatch.setattr(
            routes_settings.httpx,
            "AsyncClient",
            UnauthorizedClient,
        )
        unauthorized = client.post(
            "/api/settings/llm/models",
            json={
                "base_url": "http://llm.invalid/v1",
                "api_key": secret,
            },
        )
        assert unauthorized.status_code == 200
        unauthorized_body = unauthorized.json()
        assert unauthorized_body["ok"] is False
        assert unauthorized_body["models"] == []
        assert "401" in unauthorized_body["message"]
        assert secret not in unauthorized.text

        monkeypatch.setattr(
            routes_settings.httpx,
            "AsyncClient",
            TimeoutClient,
        )
        timeout = client.post(
            "/api/settings/llm/models",
            json={
                "base_url": "http://llm.invalid/v1",
                "api_key": secret,
            },
        )
        assert timeout.status_code == 200
        timeout_body = timeout.json()
        assert timeout_body["ok"] is False
        assert timeout_body["models"] == []
        assert "超时" in timeout_body["message"]
        assert secret not in timeout.text


def test_llm_models_endpoint_reuses_stored_api_key(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    settings = _settings(tmp_path)
    app = create_app(settings)
    requests: list[tuple[str, dict[str, str]]] = []

    class FakeResponse:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"data": [{"id": "test-model"}]}

    class FakeAsyncClient:
        def __init__(self, **kwargs: Any) -> None:
            del kwargs

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> bool:
            del args
            return False

        async def get(
            self,
            url: str,
            headers: dict[str, str] | None = None,
        ) -> FakeResponse:
            requests.append((url, dict(headers or {})))
            return FakeResponse()

    stored_key = "stored-secret-9999"
    monkeypatch.setattr(
        routes_settings.httpx,
        "AsyncClient",
        FakeAsyncClient,
    )
    with TestClient(app) as client:
        updated = client.put(
            "/api/settings/llm",
            json={"api_key": stored_key},
        )
        assert updated.status_code == 200

        no_body = client.post("/api/settings/llm/models")
        assert no_body.status_code == 200
        assert requests[-1] == (
            "http://llm.invalid/v1/models",
            {
                "Accept": "application/json",
                "Authorization": f"Bearer {stored_key}",
            },
        )
        assert no_body.json()["ok"] is True
        assert stored_key not in no_body.text

        masked = client.post(
            "/api/settings/llm/models",
            json={
                "base_url": "http://new-llm.invalid/v1",
                "api_key": "****9999",
            },
        )
        assert masked.status_code == 200
        assert requests[-1] == (
            "http://new-llm.invalid/v1/models",
            {
                "Accept": "application/json",
                "Authorization": f"Bearer {stored_key}",
            },
        )

        override = client.post(
            "/api/settings/llm/models",
            json={"api_key": "override-key"},
        )
        assert override.status_code == 200
        assert requests[-1] == (
            "http://llm.invalid/v1/models",
            {
                "Accept": "application/json",
                "Authorization": "Bearer override-key",
            },
        )
