"""FastAPI entry point: lifespan, static asset mount and REST routers."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import SecretStr
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.agent.idle_ai import IdleAI
from app.agent.llm_client import LLMClient
from app.agent.memory_service import MemoryService
from app.agent.orchestrator import AgentOrchestrator
from app.api import (
    routes_assets,
    routes_chat,
    routes_health,
    routes_memory,
    routes_settings,
    ws_endpoint,
)
from app.config import APP_VERSION, Settings, get_settings
from app.core.crypto import CredentialCipher
from app.core.database import DATABASE_DIRNAME, DATABASE_FILENAME, Database
from app.core.event_bus import EventBus
from app.core.persona import (
    DEFAULT_CARD_FILENAME,
    PersonaError,
    PersonaManager,
)
from app.core.settings_store import SettingsStore, SettingsStoreError
from app.core.ws_manager import WSManager
from app.tools.avatar_plugin import AvatarPlugin
from app.tools.harness_plugin import HarnessPlugin
from app.tools.memory_plugin import MemoryPlugin
from app.tools.registry import ToolRegistry

try:  # APScheduler is declared in requirements; tolerate a partial install.
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
except ImportError:  # pragma: no cover - only when optional dependency is absent
    AsyncIOScheduler = None  # type: ignore[assignment,misc]

logger = logging.getLogger("app.main")

LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    settings.prepare_runtime_dirs()
    app.state.dnd_until = None

    ws_manager: WSManager = getattr(app.state, "ws_manager", None) or WSManager()
    app.state.ws_manager = ws_manager
    app.state.active_visual_clients = ws_manager.active_visual_clients
    app.state.system_metrics = None
    app.state.scheduler = None
    app.state.orchestrator = None
    app.state.harness = None
    app.state.tool_registry = None
    app.state.memory_service = None
    app.state.avatar_plugin = None
    app.state.idle_ai = None

    db_path = settings.data_dir / DATABASE_DIRNAME / DATABASE_FILENAME
    db = Database(db_path)
    await db.initialize()
    try:
        app.state.dnd_until = await routes_settings.restore_dnd_until(
            db,
            settings,
        )
    except Exception as exc:
        logger.warning("Persisted DND state could not be restored: %s", exc)
        app.state.dnd_until = None
    event_bus = EventBus()
    subscription = None
    scheduler = None
    idle_ai: IdleAI | None = None
    orchestrator: AgentOrchestrator | None = None
    llm_client: LLMClient | None = None
    try:
        cipher = CredentialCipher.from_settings(settings)
        settings_store = SettingsStore(db, cipher, settings)
        app.state.settings_store = settings_store
        try:
            llm_config = await settings_store.get_llm_runtime()
            persona_config = await settings_store.get_section(
                "persona",
                masked=False,
            )
        except SettingsStoreError as exc:
            logger.warning(
                "Persisted settings could not be loaded; using environment defaults: %s",
                exc,
            )
            llm_config = {
                "base_url": settings.default_llm_base_url,
                "api_key": settings.default_llm_api_key.get_secret_value(),
                "chat_model": settings.default_llm_model,
                "vision_model": "follow_active",
                "temperature": settings.llm_temperature,
                "max_context_messages": settings.max_context_messages,
            }
            persona_config = None

        # Keep the env-backed runtime object aligned with the stored settings so
        # /api/health probes the endpoint that the settings centre actually uses.
        settings.default_llm_base_url = str(llm_config.get("base_url") or "")
        settings.default_llm_model = str(llm_config.get("chat_model") or "")
        settings.default_llm_api_key = SecretStr(
            str(llm_config.get("api_key") or "")
        )
        max_context_messages = int(
            llm_config.get("max_context_messages")
            or settings.max_context_messages
        )
        settings.max_context_messages = max_context_messages
        routes_health.reset_llm_probe_cache()

        persona = PersonaManager(
            cards_dir=settings.character_cards_dir,
            event_bus=event_bus,
            timezone=settings.tz,
        )
        app.state.db = db
        app.state.crypto = cipher
        app.state.event_bus = event_bus
        app.state.persona = persona

        active_card_file = (
            str(persona_config.get("active_card_file") or DEFAULT_CARD_FILENAME)
            if persona_config is not None
            else DEFAULT_CARD_FILENAME
        )
        try:
            await persona.reload(active_card_file)
        except PersonaError as exc:
            logger.error(
                "Persona card %r could not be loaded: %s",
                active_card_file,
                exc,
            )
            if active_card_file != DEFAULT_CARD_FILENAME:
                try:
                    await persona.load_default()
                except PersonaError as fallback_exc:
                    logger.error(
                        "Default persona card could not be loaded: %s",
                        fallback_exc,
                    )

        registry = ToolRegistry()
        harness = HarnessPlugin(settings)
        harness.register(registry)
        memory_service = MemoryService(
            db,
            max_context_messages=max_context_messages,
            top_memories=settings.llm_top_memories,
            timezone=settings.tz,
        )
        MemoryPlugin(memory_service).register(registry)
        avatar_plugin = AvatarPlugin(ws_manager)
        avatar_plugin.register(registry)

        # Persisted plugin switches/risk overrides take precedence over defaults.
        rows = await db.fetchall(
            "SELECT plugin_id, enabled, risk_overrides FROM plugin_configs"
        )
        for row in rows:
            raw_overrides = row["risk_overrides"] or "{}"
            try:
                overrides = json.loads(raw_overrides)
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "Ignoring invalid risk_overrides for plugin %s",
                    row["plugin_id"],
                )
                overrides = {}
            registry.configure_plugin(
                row["plugin_id"],
                enabled=bool(row["enabled"]),
                risk_overrides=(
                    overrides if isinstance(overrides, dict) else {}
                ),
            )

        app.state.tool_registry = registry
        app.state.harness = harness
        app.state.memory_service = memory_service
        app.state.avatar_plugin = avatar_plugin

        if settings_store.llm_endpoint_ready(llm_config):
            try:
                llm_client = LLMClient(
                    base_url=str(llm_config.get("base_url") or ""),
                    api_key=str(llm_config.get("api_key") or "not-needed"),
                    model=str(llm_config.get("chat_model") or ""),
                    temperature=float(
                        llm_config.get("temperature", settings.llm_temperature)
                    ),
                    timeout=settings.llm_timeout_s,
                )
            except Exception as exc:
                logger.warning(
                    "LLM client could not be initialised: %s",
                    exc,
                )
                llm_client = None
        app.state.llm_client = llm_client

        user_title = (
            str(persona_config.get("user_title") or "主人")
            if persona_config is not None
            else None
        )
        orchestrator = AgentOrchestrator(
            db,
            persona,
            llm_client,
            registry,
            memory_service,
            ws_manager,
            event_bus=event_bus,
            settings=settings,
            max_context_messages=max_context_messages,
            user_title=user_title,
        )
        app.state.orchestrator = orchestrator
        subscription = ws_manager.attach_event_bus(event_bus)

        idle_ai = IdleAI(
            ws_manager,
            interval_min=settings.idle_ai_interval_min_s,
            interval_max=settings.idle_ai_interval_max_s,
        )
        app.state.idle_ai = idle_ai
        idle_ai.start()

        # Prime the badge immediately, then let APScheduler refresh it every 60s.
        try:
            metrics = await routes_health.refresh_system_metrics(app)
            await ws_manager.broadcast(
                "system.metrics",
                routes_health.build_system_metrics_event(metrics),
            )
        except Exception as exc:
            logger.warning("Initial system metrics sample failed: %s", exc)

        scheduler = _start_metrics_scheduler(app, settings, ws_manager)
        app.state.scheduler = scheduler

        logger.info(
            "DeepSeek Maid backend started (version=%s, data_dir=%s, db=%s, "
            "persona=%s, tools=%d)",
            APP_VERSION,
            settings.data_dir,
            db_path.name,
            persona.active_card_id or "unloaded",
            len(registry.openai_tools()),
        )
        try:
            yield
        finally:
            if idle_ai is not None:
                await idle_ai.stop()
            if scheduler is not None:
                scheduler.shutdown(wait=False)
            if orchestrator is not None:
                await orchestrator.shutdown()
            if llm_client is not None:
                await llm_client.close()
            if subscription is not None:
                subscription.cancel()
            await ws_manager.close_all()
            logger.info("DeepSeek Maid backend stopped")
    finally:
        event_bus.close()
        await db.close()


def _start_metrics_scheduler(
    app: FastAPI,
    settings: Settings,
    ws_manager: WSManager,
) -> Any | None:
    """Start the 60-second Harness metrics push when APScheduler is available."""
    if AsyncIOScheduler is None:
        logger.warning(
            "APScheduler is unavailable; system.metrics push is disabled"
        )
        return None

    async def _metrics_job() -> None:
        try:
            metrics = await routes_health.refresh_system_metrics(app)
        except Exception as exc:
            logger.warning("System metrics sampling failed: %s", exc)
            return
        await ws_manager.broadcast(
            "system.metrics",
            routes_health.build_system_metrics_event(metrics),
        )

    try:
        scheduler = AsyncIOScheduler(timezone=settings.tz)
    except Exception:
        scheduler = AsyncIOScheduler()
    try:
        scheduler.add_job(
            _metrics_job,
            "interval",
            seconds=60,
            id="system_metrics",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        scheduler.start()
    except Exception as exc:
        logger.warning("System metrics scheduler could not start: %s", exc)
        return None
    return scheduler


def _error_body(code: str, message: str, detail: str | None) -> dict[str, dict[str, str | None]]:
    return {"error": {"code": code, "message": message, "detail": detail}}


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_logging()
    settings = settings or get_settings()
    settings.prepare_runtime_dirs()

    app = FastAPI(
        title="DeepSeek Maid Backend",
        version=APP_VERSION,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.active_visual_clients = 0
    app.state.dnd_until = None
    app.state.ws_manager = WSManager()
    app.state.system_metrics = None
    app.state.scheduler = None
    app.state.orchestrator = None
    app.state.harness = None
    app.state.tool_registry = None
    app.state.memory_service = None
    app.state.avatar_plugin = None
    app.state.idle_ai = None
    app.state.llm_client = None
    app.state.settings_store = None

    # External assets are mounted read-only from ASSETS_DIR (VRM / Live2D / audio cache).
    app.mount(
        "/assets-static",
        StaticFiles(directory=str(settings.assets_dir)),
        name="assets-static",
    )

    app.include_router(routes_health.router, prefix="/api")
    app.include_router(routes_chat.router, prefix="/api")
    app.include_router(routes_settings.router, prefix="/api")
    app.include_router(routes_assets.router, prefix="/api")
    app.include_router(routes_memory.router, prefix="/api")
    app.include_router(ws_endpoint.router)

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        del request
        code = f"HTTP_{exc.status_code}"
        message = "请求失败"
        detail: str | None = None
        if isinstance(exc.detail, dict):
            code = str(exc.detail.get("code", code))
            message = str(exc.detail.get("message", message))
            raw_detail = exc.detail.get("detail")
            detail = str(raw_detail) if raw_detail is not None else None
        elif exc.detail is not None:
            message = str(exc.detail)
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_body(code, message, detail),
            headers=getattr(exc, "headers", None),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        del request
        errors = exc.errors()
        detail = "; ".join(
            f"{'.'.join(str(part) for part in err.get('loc', ()))}: {err.get('msg', '')}"
            for err in errors
        )
        return JSONResponse(
            status_code=422,
            content=_error_body("VALIDATION_ERROR", "请求参数校验失败", detail),
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        logger.exception(
            "Unhandled error on %s %s", request.method, request.url.path, exc_info=exc
        )
        return JSONResponse(
            status_code=500,
            content=_error_body("INTERNAL_ERROR", "服务器内部错误", None),
        )

    return app


app = create_app()
