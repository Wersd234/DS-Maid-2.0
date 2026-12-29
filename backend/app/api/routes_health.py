"""Health-check REST endpoint."""

from __future__ import annotations

import logging
import time
from datetime import datetime

import httpx
from fastapi import APIRouter, Request

from app.config import APP_VERSION, Settings
from app.schemas.health import (
    AudioWakeComponent,
    DiscordComponent,
    EzvizComponent,
    HealthComponents,
    HealthResponse,
    LlmComponent,
    NextcloudComponent,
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


@router.get("/health", response_model=HealthResponse)
async def get_health(request: Request) -> HealthResponse:
    settings: Settings = getattr(request.app.state, "settings", None) or Settings()

    active_clients = int(getattr(request.app.state, "active_visual_clients", 0))
    dnd_until = getattr(request.app.state, "dnd_until", None)
    if dnd_until is not None and not isinstance(dnd_until, datetime):
        dnd_until = None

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
                enabled=settings.ezviz_enabled,
                connected=False,
            ),
            audio_wake=AudioWakeComponent(
                enabled=settings.enable_audio_wake,
                state="idle",
            ),
            vision=VisionComponent(
                enabled=settings.enable_vision,
                user_present=None,
            ),
            discord=DiscordComponent(enabled=False, connected=False),
            nextcloud=NextcloudComponent(enabled=False, connected=False),
        ),
        active_visual_clients=active_clients,
        dnd_until=dnd_until,
    )
