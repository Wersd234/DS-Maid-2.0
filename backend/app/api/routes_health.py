"""Health-check REST endpoint."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from typing import Any

import httpx
from fastapi import APIRouter, FastAPI, HTTPException, Request

from app.config import APP_VERSION, Settings
from app.schemas.health import (
    AudioWakeComponent,
    DiscordComponent,
    EzvizComponent,
    HealthComponents,
    HealthResponse,
    LlmComponent,
    NextcloudComponent,
    TrackingComponent,
    VisionComponent,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["health"])

# (monotonic timestamp, probe result); reset in tests when configuration changes.
_llm_probe_cache: tuple[float, bool] | None = None


def reset_llm_probe_cache() -> None:
    """Clear the cached LLM reachability result (used by tests)."""
    global _llm_probe_cache
    _llm_probe_cache = None


async def _probe_llm(settings: Settings) -> bool:
    """Return True only if the configured LLM endpoint answers a /models probe.

    The probe is bounded by a short timeout and never affects HTTP status: LLM
    configuration is optional, so an unreachable LLM is reported through
    ``components.llm.connected`` rather than failing the container health check.
    """
    base_url = settings.default_llm_base_url.strip().rstrip("/")
    if not base_url:
        return False

    api_key = settings.default_llm_api_key.get_secret_value().strip()
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    try:
        async with httpx.AsyncClient(
            timeout=settings.llm_probe_timeout_s,
            follow_redirects=False,
        ) as client:
            response = await client.get(f"{base_url}/models", headers=headers)
        return 200 <= response.status_code < 400
    except httpx.HTTPError as exc:
        logger.debug("LLM health probe failed for %s: %s", base_url, exc)
        return False
    except Exception as exc:  # malformed URL, DNS or client errors
        logger.debug("LLM health probe error for %s: %s", base_url, exc)
        return False


async def _llm_connected(settings: Settings) -> bool:
    global _llm_probe_cache
    if not settings.llm_configured:
        return False

    now = time.monotonic()
    cache = _llm_probe_cache
    if cache is not None and now - cache[0] < settings.llm_probe_cache_ttl_s:
        return cache[1]

    connected = await _probe_llm(settings)
    _llm_probe_cache = (now, connected)
    return connected


async def refresh_system_metrics(app: FastAPI) -> dict[str, Any]:
    """Sample Harness metrics once and cache them on ``app.state``."""
    harness = getattr(app.state, "harness", None)
    if harness is None:
        raise RuntimeError("Harness plugin is not initialised")
    metrics = await harness.collect_metrics()
    app.state.system_metrics = metrics
    return metrics


def build_system_metrics_event(
    metrics: dict[str, Any],
) -> dict[str, Any]:
    """Build the lightweight ``system.metrics`` WebSocket payload."""
    gpu = metrics.get("gpu") or {}
    gpu_temp = gpu.get("temp_c") if isinstance(gpu, dict) else None
    memory_percent = metrics.get("memory_percent")
    cpu_temp = metrics.get("cpu_temp_c")

    alert: str | None = None
    if gpu_temp is not None and float(gpu_temp) >= 85.0:
        alert = "gpu_hot"
    elif memory_percent is not None and float(memory_percent) >= 95.0:
        alert = "memory_high"
    elif cpu_temp is not None and float(cpu_temp) >= 90.0:
        alert = "cpu_hot"

    return {
        "cpu_percent": metrics.get("cpu_percent"),
        "cpu_temp_c": cpu_temp,
        "memory_percent": memory_percent,
        "gpu_temp_c": gpu_temp,
        "psu_power_watts": metrics.get("psu_power_watts"),
        "alert": alert,
    }


@router.get("/health", response_model=HealthResponse)
async def get_health(request: Request) -> HealthResponse:
    settings: Settings = getattr(request.app.state, "settings", None) or Settings()

    ws_manager = getattr(request.app.state, "ws_manager", None)
    if ws_manager is not None:
        active_clients = int(ws_manager.active_visual_clients)
    else:
        active_clients = int(
            getattr(request.app.state, "active_visual_clients", 0)
        )
    dnd_until = getattr(request.app.state, "dnd_until", None)
    if dnd_until is not None and not isinstance(dnd_until, datetime):
        dnd_until = None
    discord_plugin = getattr(
        request.app.state,
        "discord_plugin",
        None,
    )
    discord_enabled = bool(
        getattr(discord_plugin, "is_enabled", False)
    )
    discord_connected = bool(
        getattr(discord_plugin, "is_connected", False)
    )
    ezviz_stream = getattr(request.app.state, "ezviz_stream", None)
    ezviz_enabled = bool(
        getattr(ezviz_stream, "is_enabled", settings.ezviz_enabled)
    )
    ezviz_connected = bool(
        getattr(ezviz_stream, "is_connected", False)
    )
    audio_pipeline = getattr(request.app.state, "audio_pipeline", None)
    if audio_pipeline is not None and hasattr(audio_pipeline, "get_status"):
        try:
            audio_status = audio_pipeline.get_status()
        except Exception:  # noqa: BLE001 - health must not fail
            audio_status = {}
    else:
        audio_status = {}
    audio_enabled = bool(
        audio_status.get("enabled", settings.enable_audio_wake)
    )
    audio_state = str(
        audio_status.get("state")
        or ("disabled" if not audio_enabled else "standby")
    )
    audio_stt_backend = str(
        audio_status.get("stt_backend") or "sensevoice_onnx"
    )
    audio_model_ready = bool(audio_status.get("model_ready", False))
    vision_pipeline = getattr(request.app.state, "vision_pipeline", None)
    if vision_pipeline is not None and hasattr(vision_pipeline, "get_status"):
        try:
            vision_status = vision_pipeline.get_status()
        except Exception:  # noqa: BLE001 - health must not fail
            vision_status = {}
    else:
        vision_status = {}
    vision_enabled = bool(
        vision_status.get("enabled", settings.enable_vision)
    )
    presence_status = str(
        vision_status.get("presence_status") or "unknown"
    )
    if presence_status not in {"unknown", "present", "away"}:
        presence_status = "unknown"
    auto_tracker = getattr(request.app.state, "auto_tracker", None)
    tracking_status: dict[str, Any] = {}
    if auto_tracker is not None:
        try:
            getter = getattr(auto_tracker, "get_status", None)
            if callable(getter):
                tracking_status = getter()
            elif hasattr(auto_tracker, "status"):
                tracking_status = auto_tracker.status()
        except Exception:  # noqa: BLE001 - health must not fail
            tracking_status = {}
    tracking = TrackingComponent(
        active=bool(tracking_status.get("active", False)),
        target=str(tracking_status.get("target", "")),
        phase=str(tracking_status.get("phase", "IDLE_LOST")),
        last_speed=int(tracking_status.get("last_speed", 0) or 0),
        model_ready=bool(tracking_status.get("model_ready", False)),
    )

    return HealthResponse(
        status="ok",
        version=APP_VERSION,
        components=HealthComponents(
            llm=LlmComponent(
                configured=settings.llm_configured,
                connected=await _llm_connected(settings),
                model=settings.default_llm_model,
            ),
            ezviz=EzvizComponent(
                enabled=ezviz_enabled,
                connected=ezviz_connected,
            ),
            audio_wake=AudioWakeComponent(
                enabled=audio_enabled,
                state=audio_state,
                stt_backend=audio_stt_backend,
                model_ready=audio_model_ready,
            ),
            vision=VisionComponent(
                enabled=vision_enabled,
                user_present=vision_status.get("user_present"),
                presence_status=presence_status,
                continuous_sit_minutes=float(
                    vision_status.get("continuous_sit_minutes", 0.0)
                    or 0.0
                ),
                away_minutes=float(
                    vision_status.get("away_minutes", 0.0) or 0.0
                ),
                is_infrared_night=bool(
                    vision_status.get("is_infrared_night", False)
                ),
            ),
            discord=DiscordComponent(
                enabled=discord_enabled,
                connected=discord_connected,
            ),
            nextcloud=NextcloudComponent(enabled=False, connected=False),
        ),
        active_visual_clients=active_clients,
        dnd_until=dnd_until,
        tracking=tracking,
    )


@router.get("/system/metrics")
async def get_system_metrics(request: Request) -> dict[str, Any]:
    """Return the latest Harness hardware snapshot (contract section 2.1)."""
    metrics = getattr(request.app.state, "system_metrics", None)
    if metrics is None:
        try:
            metrics = await refresh_system_metrics(request.app)
        except Exception as exc:
            logger.warning("System metrics unavailable: %s", exc)
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "METRICS_UNAVAILABLE",
                    "message": "硬件指标暂不可用",
                    "detail": str(exc),
                },
            ) from exc
    return metrics
