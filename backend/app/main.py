"""FastAPI entry point: lifespan, static asset mount and REST routers."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
from app.agent.proactive_engine import ProactiveEngine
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
from app.media.audio_pipeline import AudioPipeline, AudioPipelineConfig
from app.media.auto_tracker import AutoTracker
from app.media.ezviz_stream import (
    EzvizStreamConfig,
    EzvizStreamService,
)
from app.media.hik_camera import HikCameraConfig, HikCameraController
from app.media.tts_service import TTSService
from app.media.vision_pipeline import (
    VisionPipeline,
    VisionPipelineConfig,
)
from app.tools.avatar_plugin import AvatarPlugin
from app.tools.camera_plugin import CameraPlugin
from app.tools.discord_plugin import DiscordPlugin
from app.tools.harness_plugin import HarnessPlugin
from app.tools.mcp_bridge import MCPBridge
from app.tools.memory_plugin import MemoryPlugin
from app.tools.nextcloud_plugin import (
    REMINDER_INTERVAL_MINUTES,
    NextcloudPlugin,
)
from app.tools.proactive_plugin import ProactivePlugin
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
    app.state.nextcloud_plugin = None
    app.state.discord_plugin = None
    app.state.mcp_bridge = None
    app.state.ezviz_stream = None
    app.state.hik_camera = None
    app.state.auto_tracker = None
    app.state.camera_plugin = None
    app.state.tts_service = None
    app.state.vision_pipeline = None
    app.state.proactive_engine = None
    app.state.audio_pipeline = None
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
    discord_plugin: DiscordPlugin | None = None
    mcp_bridge: MCPBridge | None = None
    ezviz_stream: EzvizStreamService | None = None
    hik_camera: HikCameraController | None = None
    auto_tracker: AutoTracker | None = None
    camera_plugin: CameraPlugin | None = None
    audio_pipeline: AudioPipeline | None = None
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

        try:
            ezviz_config = await settings_store.get_ezviz_runtime()
        except SettingsStoreError as exc:
            logger.warning(
                "Persisted EZVIZ settings could not be loaded: %s",
                type(exc).__name__,
            )
            ezviz_config = {
                "enabled": settings.ezviz_enabled,
                "ip": settings.ezviz_ip,
                "port": 554,
                "username": settings.ezviz_user,
                "verification_code": (
                    settings.ezviz_verification_code.get_secret_value()
                ),
                "stream_path": "/h264/ch1/main/av_stream",
            }

        try:
            audio_config = await settings_store.get_audio_runtime()
        except SettingsStoreError as exc:
            logger.warning(
                "Persisted audio settings could not be loaded: %s",
                type(exc).__name__,
            )
            audio_config = {
                "enabled": settings.enable_audio_wake,
            }

        try:
            vision_config = await settings_store.get_vision_runtime()
        except SettingsStoreError as exc:
            logger.warning(
                "Persisted vision settings could not be loaded: %s",
                type(exc).__name__,
            )
            vision_config = {
                "enabled": settings.enable_vision,
                "sample_interval_sec": settings.vision_sample_interval_sec,
                "sit_remind_minutes": (
                    settings.vision_sedentary_threshold_min
                ),
            }
        try:
            display_eco_config = await settings_store.get_section(
                "display_eco",
                masked=False,
            )
        except SettingsStoreError as exc:
            logger.warning(
                "Persisted display/eco settings could not be loaded: %s",
                type(exc).__name__,
            )
            display_eco_config = {"eco_away_timeout_min": 3}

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
        settings.enable_audio_wake = bool(
            audio_config.get(
                "enabled",
                settings.enable_audio_wake,
            )
        )
        settings.enable_vision = bool(
            vision_config.get(
                "enabled",
                settings.enable_vision,
            )
        )
        try:
            settings.vision_sample_interval_sec = float(
                vision_config.get(
                    "sample_interval_sec",
                    settings.vision_sample_interval_sec,
                )
            )
            settings.vision_sedentary_threshold_min = int(
                vision_config.get(
                    "sit_remind_minutes",
                    settings.vision_sedentary_threshold_min,
                )
            )
        except (TypeError, ValueError):
            pass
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

        loop = asyncio.get_running_loop()
        ezviz_stream = EzvizStreamService(event_bus=event_bus)
        ezviz_stream.set_event_loop(loop)
        ezviz_stream.start(EzvizStreamConfig.from_mapping(ezviz_config))
        hik_camera = HikCameraController(
            HikCameraConfig.from_settings(settings, ezviz_config)
        )
        hik_camera.set_event_loop(loop)
        hik_camera.start()
        auto_tracker = AutoTracker(
            stream=ezviz_stream,
            hik=hik_camera,
            models_dir=settings.data_dir / "models" / "vision",
        )
        app.state.auto_tracker = auto_tracker

        vision_pipeline = VisionPipeline(
            stream=ezviz_stream,
            ws_manager=ws_manager,
            event_bus=event_bus,
            config=VisionPipelineConfig.from_mapping(
                vision_config,
                display_eco_config,
                settings=settings,
            ),
            settings=settings,
        )
        app.state.vision_pipeline = vision_pipeline

        registry = ToolRegistry()
        camera_plugin = CameraPlugin(
            ezviz_stream,
            hik_camera,
            auto_tracker,
            settings_store=settings_store,
            llm_client_getter=lambda: app.state.llm_client,
            vision_pipeline=vision_pipeline,
        )
        camera_plugin.register(
            registry,
            enabled=bool(ezviz_config.get("enabled")),
        )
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
        nextcloud_plugin = NextcloudPlugin(
            settings=settings,
            settings_store=settings_store,
            db=db,
            event_bus=event_bus,
        )
        # The persisted plugin row enables it; default is disabled.
        nextcloud_plugin.register(registry, enabled=False)
        discord_plugin = DiscordPlugin(
            settings_store=settings_store,
            ws_manager=ws_manager,
        )
        discord_plugin.register(registry, enabled=False)

        # Persisted plugin switches/risk overrides take precedence over defaults.
        rows = await db.fetchall(
            "SELECT plugin_id, enabled, risk_overrides FROM plugin_configs "
            "WHERE plugin_type != 'mcp'"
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

        mcp_bridge = MCPBridge(registry, settings_store)
        await mcp_bridge.initialize()

        app.state.tool_registry = registry
        app.state.harness = harness
        app.state.memory_service = memory_service
        app.state.avatar_plugin = avatar_plugin
        app.state.nextcloud_plugin = nextcloud_plugin
        app.state.discord_plugin = discord_plugin
        app.state.mcp_bridge = mcp_bridge
        app.state.ezviz_stream = ezviz_stream
        app.state.hik_camera = hik_camera
        app.state.camera_plugin = camera_plugin

        tts_service = TTSService(
            settings_store=settings_store,
            persona=persona,
            settings=settings,
            event_bus=event_bus,
            ws_manager=ws_manager,
            hik_controller=hik_camera,
            loop=loop,
            dnd_getter=lambda: app.state.dnd_until,
        )
        app.state.tts_service = tts_service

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
            tts_service=tts_service,
        )
        app.state.orchestrator = orchestrator
        nextcloud_plugin.set_orchestrator(orchestrator)
        discord_plugin.set_orchestrator(orchestrator)
        try:
            await discord_plugin.start()
        except Exception as exc:
            logger.warning(
                "Discord bot could not start: %s",
                type(exc).__name__,
            )
        subscription = ws_manager.attach_event_bus(event_bus)

        audio_pipeline = AudioPipeline(
            stream_service=ezviz_stream,
            orchestrator=orchestrator,
            event_bus=event_bus,
            loop=loop,
        )
        audio_pipeline.start(
            AudioPipelineConfig.from_mapping(audio_config)
        )
        app.state.audio_pipeline = audio_pipeline
        tts_service.set_audio_pipeline(audio_pipeline)
        tts_service.start()
        vision_pipeline.start()

        proactive_engine = ProactiveEngine(
            db=db,
            settings=settings,
            vision_pipeline=vision_pipeline,
            llm_client=llm_client,
            orchestrator=orchestrator,
            ws_manager=ws_manager,
            event_bus=event_bus,
            settings_store=settings_store,
            discord_plugin=discord_plugin,
            app_state=app.state,
        )
        ProactivePlugin(proactive_engine).register(registry)
        proactive_engine.start()
        app.state.proactive_engine = proactive_engine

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
            await event_bus.publish(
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
            if discord_plugin is not None:
                try:
                    await discord_plugin.stop()
                except Exception as exc:
                    logger.warning(
                        "Discord bot could not stop: %s",
                        type(exc).__name__,
                    )
            if idle_ai is not None:
                await idle_ai.stop()
            if scheduler is not None:
                scheduler.shutdown(wait=False)
            if proactive_engine is not None:
                try:
                    await proactive_engine.stop()
                except Exception as exc:
                    logger.warning(
                        "Proactive engine could not stop: %s",
                        type(exc).__name__,
                    )
            if tts_service is not None:
                try:
                    await tts_service.stop()
                except Exception as exc:
                    logger.warning(
                        "TTS service could not stop: %s",
                        type(exc).__name__,
                    )
            if vision_pipeline is not None:
                try:
                    await vision_pipeline.stop()
                except Exception as exc:
                    logger.warning(
                        "Vision pipeline could not stop: %s",
                        type(exc).__name__,
                    )
            if audio_pipeline is not None:
                try:
                    await asyncio.to_thread(audio_pipeline.stop)
                except Exception as exc:
                    logger.warning(
                        "Audio wake pipeline could not stop: %s",
                        type(exc).__name__,
                    )
            if orchestrator is not None:
                await orchestrator.shutdown()
            if auto_tracker is not None:
                try:
                    await auto_tracker.stop()
                except Exception as exc:
                    logger.warning(
                        "Auto tracker could not stop: %s",
                        type(exc).__name__,
                    )
            if hik_camera is not None:
                try:
                    await asyncio.to_thread(hik_camera.stop)
                except Exception as exc:
                    logger.warning(
                        "HIK PTZ controller could not stop: %s",
                        type(exc).__name__,
                    )
            if ezviz_stream is not None:
                try:
                    await asyncio.to_thread(ezviz_stream.stop)
                except Exception as exc:
                    logger.warning(
                        "EZVIZ stream service could not stop: %s",
                        type(exc).__name__,
                    )
            if mcp_bridge is not None:
                try:
                    await mcp_bridge.shutdown()
                except Exception as exc:
                    logger.warning(
                        "MCP bridge could not shut down: %s",
                        type(exc).__name__,
                    )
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
        await event_bus.publish(
            "system.metrics",
            routes_health.build_system_metrics_event(metrics),
        )

    async def _nextcloud_reminder_job() -> None:
        plugin = getattr(app.state, "nextcloud_plugin", None)
        if plugin is None:
            return
        try:
            await plugin.run_due_reminders()
        except Exception as exc:
            logger.warning(
                "Nextcloud reminder inspection failed: %s",
                type(exc).__name__,
            )

    timezone_name = (
        (settings.tz or "").strip() or os.getenv("TZ", "UTC")
    )
    try:
        scheduler = AsyncIOScheduler(timezone=ZoneInfo(timezone_name))
    except (ZoneInfoNotFoundError, ValueError):
        logger.warning(
            "Unknown scheduler timezone %r; falling back to UTC",
            timezone_name,
        )
        scheduler = AsyncIOScheduler(timezone=ZoneInfo("UTC"))
    try:
        event_bus = getattr(app.state, "event_bus", None)
        if event_bus is None:
            logger.warning(
                "EventBus is unavailable; system.metrics push is disabled"
            )
            return None
        scheduler.add_job(
            _metrics_job,
            "interval",
            seconds=60,
            id="system_metrics",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        scheduler.add_job(
            _nextcloud_reminder_job,
            "interval",
            minutes=REMINDER_INTERVAL_MINUTES,
            id="nextcloud_reminders",
            max_instances=1,
            coalesce=True,
            replace_existing=True,
        )
        proactive = getattr(app.state, "proactive_engine", None)
        if proactive is not None:
            scheduler.add_job(
                proactive.check_late_night,
                "interval",
                minutes=15,
                id="proactive_late_night",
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
    app.state.nextcloud_plugin = None
    app.state.discord_plugin = None
    app.state.mcp_bridge = None
    app.state.ezviz_stream = None
    app.state.hik_camera = None
    app.state.auto_tracker = None
    app.state.camera_plugin = None
    app.state.tts_service = None
    app.state.vision_pipeline = None
    app.state.proactive_engine = None
    app.state.audio_pipeline = None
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
