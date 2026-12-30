"""Contract tests for the T01 health endpoint and static asset mount."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api import routes_health
from app.api.routes_health import reset_llm_probe_cache
from app.config import APP_VERSION, Settings
from app.main import create_app


def _settings(tmp_path: Path) -> Settings:
    reset_llm_probe_cache()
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


def test_health_returns_contract_shape(tmp_path: Path) -> None:
    with TestClient(create_app(_settings(tmp_path))) as client:
        response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["version"] == APP_VERSION
    assert set(body["components"]) == {
        "llm",
        "ezviz",
        "audio_wake",
        "vision",
        "discord",
        "nextcloud",
    }
    assert body["components"]["llm"] == {
        "configured": False,
        "connected": False,
        "model": "",
    }
    assert body["components"]["ezviz"] == {"enabled": False, "connected": False}
    assert body["components"]["audio_wake"] == {
        "enabled": False,
        "state": "disabled",
        "stt_backend": "sensevoice_onnx",
        "model_ready": False,
    }
    assert body["components"]["vision"] == {
        "enabled": False,
        "user_present": None,
        "presence_status": "unknown",
        "continuous_sit_minutes": 0.0,
        "away_minutes": 0.0,
        "is_infrared_night": False,
    }
    assert body["components"]["discord"] == {"enabled": False, "connected": False}
    assert body["components"]["nextcloud"] == {"enabled": False, "connected": False}
    assert body["active_visual_clients"] == 0
    assert body["dnd_until"] is None


def test_assets_static_mounts_assets_dir(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings.assets_dir.mkdir(parents=True, exist_ok=True)
    (settings.assets_dir / "hello.txt").write_text("hello maid", encoding="utf-8")

    with TestClient(create_app(settings)) as client:
        response = client.get("/assets-static/hello.txt")

    assert response.status_code == 200
    assert response.text == "hello maid"


def test_http_errors_use_contract_error_shape(tmp_path: Path) -> None:
    with TestClient(create_app(_settings(tmp_path))) as client:
        response = client.get("/api/not-a-real-route")

    assert response.status_code == 404
    error = response.json()["error"]
    assert error["code"] == "HTTP_404"
    assert isinstance(error["message"], str)
    assert "detail" in error


def test_configured_llm_uses_cached_probe(tmp_path: Path, monkeypatch) -> None:
    reset_llm_probe_cache()
    settings = _settings(tmp_path)
    settings.default_llm_base_url = "http://llm.invalid/v1"
    settings.default_llm_api_key = SecretStr("test-key")
    settings.default_llm_model = "test-model"

    calls = 0

    async def fake_probe(_settings: Settings) -> bool:
        nonlocal calls
        calls += 1
        return True

    monkeypatch.setattr(routes_health, "_probe_llm", fake_probe)

    with TestClient(create_app(settings)) as client:
        first = client.get("/api/health").json()
        second = client.get("/api/health").json()

    assert first["components"]["llm"] == {
        "configured": True,
        "connected": True,
        "model": "test-model",
    }
    assert second["components"]["llm"]["connected"] is True
    assert calls == 1
