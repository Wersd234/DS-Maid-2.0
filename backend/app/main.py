"""FastAPI entry point: lifespan, static asset mount and REST routers."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import routes_health
from app.config import APP_VERSION, Settings, get_settings
from app.core.crypto import CredentialCipher
from app.core.database import DATABASE_DIRNAME, DATABASE_FILENAME, Database
from app.core.event_bus import EventBus
from app.core.persona import PersonaError, PersonaManager

logger = logging.getLogger("app.main")

LOG_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"


def configure_logging() -> None:
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    settings.prepare_runtime_dirs()
    app.state.active_visual_clients = 0
    app.state.dnd_until = None

    db_path = settings.data_dir / DATABASE_DIRNAME / DATABASE_FILENAME
    db = Database(db_path)
    await db.initialize()
    event_bus = EventBus()
    try:
        cipher = CredentialCipher.from_settings(settings)
        persona = PersonaManager(
            cards_dir=settings.character_cards_dir,
            event_bus=event_bus,
            timezone=settings.tz,
        )
        app.state.db = db
        app.state.crypto = cipher
        app.state.event_bus = event_bus
        app.state.persona = persona

        try:
            await persona.load_default()
        except PersonaError as exc:
            logger.error(
                "Default persona card could not be loaded: %s",
                exc,
            )

        logger.info(
            "DeepSeek Maid backend started (version=%s, data_dir=%s, db=%s, persona=%s)",
            APP_VERSION,
            settings.data_dir,
            db_path.name,
            persona.active_card_id or "unloaded",
        )
        try:
            yield
        finally:
            logger.info("DeepSeek Maid backend stopped")
    finally:
        event_bus.close()
        await db.close()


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

    # External assets are mounted read-only from ASSETS_DIR (VRM / Live2D / audio cache).
    app.mount(
        "/assets-static",
        StaticFiles(directory=str(settings.assets_dir)),
        name="assets-static",
    )

    app.include_router(routes_health.router, prefix="/api")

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
