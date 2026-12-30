"""Settings centre, connectivity tests, plugins/MCP, persona cards and DND.

Routes follow ``docs/03_API_AND_WS_CONTRACT.md`` sections 2.2-2.5.  Secrets are
never returned in plaintext: :class:`SettingsStore` masks API keys, EZVIZ
verification codes and plugin credentials as ``{"configured", "masked"}``.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import yaml
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from app.agent.llm_client import LLMClient
from app.api import routes_health
from app.config import Settings
from app.core.crypto import is_mask_placeholder
from app.core.database import Database
from app.core.persona import PersonaCard, PersonaError, PersonaManager
from app.core.settings_store import (
    SETTINGS_SECTIONS,
    PluginConflictError,
    PluginNotFoundError,
    SettingsStore,
    SettingsStoreError,
    SettingsValidationError,
)
from app.media.audio_pipeline import AudioPipelineConfig
from app.media.ezviz_stream import (
    EzvizStreamConfig,
    probe_rtsp_stream,
)
from app.media.hik_camera import HikCameraConfig
from app.media.tts_service import TEST_MESSAGE_ID, TEST_TTS_TEXT
from app.media.vision_pipeline import VisionPipelineConfig

logger = logging.getLogger(__name__)
router = APIRouter(tags=["settings"])

TEST_TARGETS: Final[frozenset[str]] = frozenset(
    {"llm", "ezviz", "tts", "nextcloud", "discord", "harness"}
)
MCP_TRANSPORTS: Final[frozenset[str]] = frozenset(
    {"sse", "streamable_http", "stdio"}
)
MCP_NAME_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
CARD_SUFFIXES: Final[frozenset[str]] = frozenset({".yaml", ".yml"})
_UNSUPPORTED_TEST_SUMMARIES: Final[dict[str, str]] = {}


class LlmModelsRequest(BaseModel):
    """Optional overrides while fetching an upstream OpenAI ``/models`` list."""

    model_config = ConfigDict(extra="forbid")

    base_url: str | None = None
    api_key: str | None = None


def _http_error(
    status_code: int,
    code: str,
    message: str,
    detail: str | None = None,
) -> None:
    payload: dict[str, str] = {"code": code, "message": message}
    if detail is not None:
        payload["detail"] = detail
    raise HTTPException(status_code=status_code, detail=payload)


def _store(request: Request) -> SettingsStore:
    store = getattr(request.app.state, "settings_store", None)
    if store is None:
        _http_error(
            503,
            "SETTINGS_STORE_UNAVAILABLE",
            "配置存储尚未就绪",
        )
    return store


def _database(request: Request) -> Database:
    db = getattr(request.app.state, "db", None)
    if db is None:
        _http_error(503, "DATABASE_UNAVAILABLE", "数据库尚未就绪")
    return db


def _tzinfo(settings: Settings) -> ZoneInfo | None:
    try:
        return ZoneInfo(settings.tz) if settings.tz else None
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _now(settings: Settings) -> datetime:
    tzinfo = _tzinfo(settings)
    if tzinfo is not None:
        return datetime.now(tzinfo)
    return datetime.now().astimezone()


def _risk_value(value: Any) -> str:
    return str(getattr(value, "value", value))


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = str(error.get("msg", "invalid value"))
        parts.append(f"{location}: {message}" if location else message)
    return "; ".join(parts)


# ----------------------------------------------------------------------
# Settings
# ----------------------------------------------------------------------
@router.get("/settings")
async def get_settings(request: Request) -> dict[str, Any]:
    """Return all six settings sections with secrets masked."""
    store = _store(request)
    try:
        return await store.get_all_masked()
    except SettingsValidationError as exc:
        _http_error(
            422,
            "SETTINGS_VALIDATION_ERROR",
            "配置校验失败",
            str(exc),
        )
    except SettingsStoreError as exc:
        logger.error("Could not read settings: %s", exc)
        _http_error(500, "SETTINGS_STORE_ERROR", "读取配置失败", str(exc))


@router.put("/settings/{section}")
async def update_settings(
    request: Request,
    section: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Partially update one settings section and apply hot reloads."""
    if section not in SETTINGS_SECTIONS:
        _http_error(
            404,
            "SETTINGS_SECTION_NOT_FOUND",
            f"未知配置分组 {section!r}",
        )
    store = _store(request)
    old_persona_raw: dict[str, Any] | None = None
    if section == "persona" and "active_card_file" in payload:
        old_persona_raw = await store.get_section_raw("persona")

    try:
        updated = await store.update_section(section, payload)
    except SettingsValidationError as exc:
        _http_error(
            422,
            "SETTINGS_VALIDATION_ERROR",
            "配置校验失败",
            str(exc),
        )
    except SettingsStoreError as exc:
        logger.error("Could not persist settings section %s: %s", section, exc)
        _http_error(500, "SETTINGS_STORE_ERROR", "保存配置失败", str(exc))

    if section == "llm":
        await _refresh_llm_client(request.app, store)
    elif section == "ezviz":
        await _reload_ezviz(request)
        await _reload_vision_pipeline(request)
    elif section == "display_eco":
        await _reload_vision_pipeline(request)
    elif section == "audio":
        await _reload_audio_pipeline(request)
        await _reload_vision_pipeline(request)
    elif section == "vision":
        await _reload_vision_pipeline(request)
    elif section == "persona":
        try:
            await _apply_persona_settings(request.app, store, payload)
        except PersonaError as exc:
            if old_persona_raw is not None:
                try:
                    await store.update_section("persona", old_persona_raw)
                except SettingsStoreError:
                    logger.error(
                        "Could not roll back persona settings after reload failure"
                    )
            _http_error(
                422,
                "PERSONA_RELOAD_FAILED",
                "人设卡热重载失败",
                str(exc),
            )

    return updated


async def _refresh_llm_client(
    app: Any,
    store: SettingsStore,
) -> None:
    """Rebuild ``LLMClient`` from persisted settings and refresh consumers."""
    runtime = await store.get_llm_runtime()
    settings: Settings = app.state.settings
    base_url = str(runtime.get("base_url") or "").strip()
    model = str(runtime.get("chat_model") or "").strip()
    api_key = str(runtime.get("api_key") or "").strip()
    temperature = float(runtime.get("temperature", 0.7))
    max_context = int(
        runtime.get("max_context_messages")
        or settings.max_context_messages
    )

    # Keep the env-backed runtime object in sync so /api/health probes the
    # endpoint that is actually stored in the settings centre.
    settings.default_llm_base_url = base_url
    settings.default_llm_model = model
    settings.default_llm_api_key = SecretStr(api_key)
    settings.max_context_messages = max_context
    routes_health.reset_llm_probe_cache()

    old_client = getattr(app.state, "llm_client", None)
    new_client: LLMClient | None = None
    if base_url and model:
        try:
            new_client = LLMClient(
                base_url=base_url,
                api_key=api_key or "not-needed",
                model=model,
                temperature=temperature,
                timeout=settings.llm_timeout_s,
            )
        except Exception as exc:
            logger.warning("Could not rebuild LLM client: %s", exc)
            new_client = None

    app.state.llm_client = new_client
    orchestrator = getattr(app.state, "orchestrator", None)
    if orchestrator is not None:
        orchestrator.llm_client = new_client
        orchestrator.max_context_messages = max_context
        memory_service = getattr(orchestrator, "memory_service", None)
        if memory_service is not None:
            memory_service.max_context_messages = max_context

    if old_client is not None and old_client is not new_client:
        close = getattr(old_client, "close", None)
        if close is not None:
            try:
                result = close()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                logger.warning("Could not close the previous LLM client: %s", exc)


async def _apply_persona_settings(
    app: Any,
    store: SettingsStore,
    incoming: dict[str, Any],
) -> None:
    """Reload the active card when the persona section switches cards."""
    persona: PersonaManager | None = getattr(app.state, "persona", None)
    if "active_card_file" in incoming and persona is not None:
        await persona.reload(str(incoming["active_card_file"]))

    runtime = await store.get_section("persona", masked=False)
    orchestrator = getattr(app.state, "orchestrator", None)
    if orchestrator is not None:
        orchestrator.user_title = runtime.get("user_title")


@router.post("/settings/test/{target}")
async def test_settings_target(
    request: Request,
    target: str,
) -> dict[str, Any]:
    """Probe one target; unimplemented targets degrade to ``ok: false``."""
    normalized = target.strip().lower()
    if normalized == "llm":
        store = _store(request)
        return await _test_llm(store, request.app.state.settings)
    if normalized == "ezviz":
        return await _test_ezviz(request)
    if normalized == "tts":
        return await _test_tts(request)
    if normalized == "harness":
        return await _test_harness(request.app)
    if normalized == "nextcloud":
        return await _test_nextcloud(request)
    if normalized == "discord":
        return await _test_discord(request)
    if normalized in TEST_TARGETS:
        return {
            "ok": False,
            "latency_ms": None,
            "summary": _UNSUPPORTED_TEST_SUMMARIES[normalized],
        }
    _http_error(
        404,
        "UNKNOWN_TEST_TARGET",
        f"未知测试目标 {target!r}",
    )


async def _test_llm(
    store: SettingsStore,
    settings: Settings,
) -> dict[str, Any]:
    try:
        runtime = await store.get_llm_runtime()
    except (SettingsValidationError, SettingsStoreError) as exc:
        logger.warning("LLM settings could not be read for test: %s", exc)
        return {
            "ok": False,
            "latency_ms": None,
            "summary": "LLM 配置读取失败，请检查配置存储。",
        }

    base_url = str(runtime.get("base_url") or "").strip().rstrip("/")
    api_key = str(runtime.get("api_key") or "").strip()
    configured_model = str(runtime.get("chat_model") or "").strip()
    if not base_url:
        return {
            "ok": False,
            "latency_ms": None,
            "summary": "LLM 尚未配置 Base URL。",
        }

    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    started = time.perf_counter()
    timeout = min(float(settings.llm_timeout_s), 10.0)
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
        ) as client:
            response = await client.get(f"{base_url}/models", headers=headers)
    except httpx.HTTPError as exc:
        latency = round((time.perf_counter() - started) * 1000)
        logger.debug("LLM connectivity probe failed: %s", exc)
        return {
            "ok": False,
            "latency_ms": latency,
            "summary": "无法连接到 LLM 服务，请检查 Base URL 配置。",
        }
    except Exception as exc:
        latency = round((time.perf_counter() - started) * 1000)
        logger.debug("LLM connectivity probe errored: %s", exc)
        return {
            "ok": False,
            "latency_ms": latency,
            "summary": "LLM 连通测试执行失败。",
        }

    latency = round((time.perf_counter() - started) * 1000)
    if response.status_code < 200 or response.status_code >= 400:
        return {
            "ok": False,
            "latency_ms": latency,
            "summary": f"连接失败（HTTP {response.status_code}）。",
        }

    detected = _detect_model_id(response, configured_model)
    summary = (
        f"连接成功，检测到模型 {detected}"
        if detected
        else "连接成功"
    )
    return {"ok": True, "latency_ms": latency, "summary": summary}


def _ezviz_test_response(
    *,
    ok: bool,
    latency_ms: int | None,
    message: str,
    detail: dict[str, Any],
) -> dict[str, Any]:
    return {
        "ok": ok,
        "latency_ms": latency_ms,
        "message": message,
        "summary": message,
        "detail": detail,
    }


def _ezviz_ptz_status(request: Request) -> dict[str, Any]:
    hik = getattr(request.app.state, "hik_camera", None)
    if hik is None:
        return {
            "mode": "rtsp_only",
            "available": False,
            "detail": "云台控制器尚未初始化",
        }
    try:
        status = hik.status()
    except Exception as exc:  # noqa: BLE001 - status degradation
        logger.warning(
            "EZVIZ PTZ status failed: %s",
            type(exc).__name__,
        )
        return {
            "mode": "rtsp_only",
            "available": False,
            "detail": "云台状态读取失败",
        }
    return {
        "mode": str(status.get("mode") or "rtsp_only"),
        "available": bool(status.get("available", False)),
        "detail": str(status.get("last_error") or "云台状态已读取"),
    }


async def _probe_stream_service(
    stream: Any,
    config: EzvizStreamConfig,
) -> dict[str, Any]:
    """Call a stream service probe while tolerating test doubles."""
    probe = getattr(stream, "probe", None)
    if not callable(probe):
        raise AttributeError("stream service has no probe method")
    try:
        parameters = inspect.signature(probe).parameters
    except (TypeError, ValueError):
        return await probe(config, timeout_s=5.0)
    accepts_kwargs = any(
        parameter.kind is inspect.Parameter.VAR_KEYWORD
        for parameter in parameters.values()
    )
    accepts_varargs = any(
        parameter.kind is inspect.Parameter.VAR_POSITIONAL
        for parameter in parameters.values()
    )
    if accepts_kwargs:
        return await probe(config, timeout_s=5.0)
    if "config" in parameters:
        if "timeout_s" in parameters:
            return await probe(config, timeout_s=5.0)
        return await probe(config)
    if accepts_varargs:
        return await probe(config)
    return await probe()


async def _test_tts(request: Request) -> dict[str, Any]:
    service = getattr(request.app.state, "tts_service", None)
    if service is None:
        return {
            "ok": False,
            "latency_ms": None,
            "provider_used": "disabled",
            "fallback_used": False,
            "audio_url": None,
            "message": "TTS 服务尚未初始化",
            "summary": "TTS 服务尚未初始化",
        }
    try:
        result = await service.synthesize(
            TEST_TTS_TEXT,
            message_id=TEST_MESSAGE_ID,
            mood="normal",
            force=True,
            use_cache=False,
            push_speaker=False,
            bypass_dnd=True,
        )
    except Exception as exc:  # noqa: BLE001 - return a test failure
        logger.warning("TTS settings test failed: %s", type(exc).__name__)
        message = f"TTS 测试失败：{type(exc).__name__}"
        return {
            "ok": False,
            "latency_ms": None,
            "provider_used": "unknown",
            "fallback_used": False,
            "audio_url": None,
            "message": message,
            "summary": message,
        }
    provider_used = getattr(result, "provider_used", "unknown")
    fallback_used = bool(getattr(result, "fallback_used", False))
    message = getattr(result, "message", "") or "TTS 测试完成"
    summary = (
        f"{message}（引擎：{provider_used}，"
        f"降级：{'是' if fallback_used else '否'}）"
    )
    return {
        "ok": bool(getattr(result, "ok", False)),
        "latency_ms": getattr(result, "latency_ms", None),
        "provider_used": provider_used,
        "fallback_used": fallback_used,
        "audio_url": getattr(result, "audio_url", None),
        "message": message,
        "summary": summary,
    }


async def _test_ezviz(request: Request) -> dict[str, Any]:
    store = _store(request)
    try:
        ezviz = await store.get_ezviz_runtime()
    except (SettingsValidationError, SettingsStoreError) as exc:
        logger.warning(
            "EZVIZ settings could not be read for test: %s",
            type(exc).__name__,
        )
        return _ezviz_test_response(
            ok=False,
            latency_ms=None,
            message="萤石配置读取失败，请检查配置存储。",
            detail={},
        )
    config = EzvizStreamConfig.from_mapping(ezviz)
    if not config.configured:
        ptz = _ezviz_ptz_status(request)
        return _ezviz_test_response(
            ok=False,
            latency_ms=None,
            message="萤石尚未配置 IP 或验证码。",
            detail={
                "rtsp": {
                    "ok": False,
                    "latency_ms": None,
                    "message": "RTSP 配置不完整",
                },
                "ptz": ptz,
                "url": config.redacted_rtsp_url,
            },
        )

    stream_service = getattr(request.app.state, "ezviz_stream", None)
    if stream_service is not None and hasattr(stream_service, "probe"):
        try:
            rtsp = await _probe_stream_service(stream_service, config)
        except Exception as exc:  # noqa: BLE001 - endpoint degradation
            logger.warning(
                "EZVIZ RTSP probe failed: %s",
                type(exc).__name__,
            )
            rtsp = {
                "ok": False,
                "latency_ms": None,
                "message": f"RTSP 探测失败（{type(exc).__name__}）",
                "detail": {
                    "transport": None,
                    "url": config.redacted_rtsp_url,
                },
            }
    else:
        try:
            rtsp = await asyncio.wait_for(
                asyncio.to_thread(
                    probe_rtsp_stream,
                    config,
                    timeout_s=5.0,
                ),
                timeout=5.5,
            )
        except TimeoutError:
            rtsp = {
                "ok": False,
                "latency_ms": 5000,
                "message": "RTSP 探测超时（5 秒）",
                "detail": {
                    "transport": None,
                    "url": config.redacted_rtsp_url,
                },
            }

    hik = getattr(request.app.state, "hik_camera", None)
    if hik is not None and hasattr(hik, "probe"):
        try:
            probe_result = await hik.probe()
            if isinstance(probe_result, dict):
                ptz = {
                    "mode": str(
                        probe_result.get("mode") or "rtsp_only"
                    ),
                    "available": bool(
                        probe_result.get("available", False)
                    ),
                    "detail": str(probe_result.get("detail") or ""),
                }
            else:
                ptz = _ezviz_ptz_status(request)
        except Exception as exc:  # noqa: BLE001 - endpoint degradation
            logger.warning(
                "EZVIZ PTZ probe failed: %s",
                type(exc).__name__,
            )
            ptz = {
                "mode": str(getattr(hik, "mode", "rtsp_only")),
                "available": False,
                "detail": f"云台探测失败（{type(exc).__name__}）",
            }
    else:
        ptz = _ezviz_ptz_status(request)

    rtsp_ok = bool(rtsp.get("ok"))
    ptz_mode = str(ptz.get("mode") or "rtsp_only")
    if rtsp_ok:
        if ptz.get("available"):
            message = (
                f"萤石 RTSP 拉流正常，云台可用（{ptz_mode}）。"
            )
        else:
            message = (
                f"萤石 RTSP 拉流正常，云台当前为 {ptz_mode}"
                "（仅 RTSP）。"
            )
    else:
        message = (
            "萤石 RTSP 拉流失败："
            f"{str(rtsp.get('message') or '未知错误')}"
        )
    return _ezviz_test_response(
        ok=rtsp_ok,
        latency_ms=rtsp.get("latency_ms"),
        message=message,
        detail={
            "rtsp": rtsp,
            "ptz": ptz,
            "url": config.redacted_rtsp_url,
        },
    )


def _detect_model_id(response: httpx.Response, configured: str) -> str | None:
    model_ids: list[str] = []
    try:
        payload = response.json()
    except Exception:
        payload = None
    if isinstance(payload, dict):
        data = payload.get("data")
        if isinstance(data, list):
            for item in data:
                if isinstance(item, dict) and item.get("id") is not None:
                    model_ids.append(str(item["id"]))
        models = payload.get("models")
        if isinstance(models, list):
            for item in models:
                if isinstance(item, dict):
                    for key in ("id", "name", "model"):
                        if item.get(key) is not None:
                            model_ids.append(str(item[key]))
                elif isinstance(item, str):
                    model_ids.append(item)
    if configured and configured in model_ids:
        return configured
    if model_ids:
        return model_ids[0]
    return configured or None


@router.post("/settings/llm/models")
async def fetch_llm_models(
    request: Request,
    body: LlmModelsRequest | None = None,
) -> dict[str, Any]:
    """Fetch the upstream model list, optionally using unsaved overrides."""
    store = _store(request)
    return await _fetch_llm_models(
        store,
        base_url=body.base_url if body is not None else None,
        api_key=body.api_key if body is not None else None,
    )


def _llm_models_failure(message: str) -> dict[str, Any]:
    return {"ok": False, "models": [], "message": message}


def _llm_models_http_message(status_code: int) -> str:
    meanings = {
        400: "请求无效",
        401: "认证失败，请检查 API Key",
        403: "无访问权限",
        404: "/models 接口不存在",
        429: "请求过于频繁",
    }
    meaning = meanings.get(status_code)
    if meaning is not None:
        return f"HTTP {status_code}：{meaning}。"
    if status_code >= 500:
        return f"HTTP {status_code}：上游服务错误。"
    return f"HTTP {status_code}：模型列表请求失败。"


def _parse_llm_model_ids(payload: Any) -> tuple[list[str], bool]:
    if not isinstance(payload, Mapping):
        return [], False
    found = False
    ids: set[str] = set()
    data = payload.get("data")
    if isinstance(data, list):
        found = True
        for item in data:
            if isinstance(item, Mapping):
                raw_id = item.get("id")
            elif isinstance(item, str):
                raw_id = item
            else:
                raw_id = None
            if isinstance(raw_id, str) and raw_id.strip():
                ids.add(raw_id.strip())
    models = payload.get("models")
    if isinstance(models, list):
        found = True
        for item in models:
            if isinstance(item, Mapping):
                for key in ("id", "name", "model"):
                    raw_id = item.get(key)
                    if isinstance(raw_id, str) and raw_id.strip():
                        ids.add(raw_id.strip())
                        break
            elif isinstance(item, str) and item.strip():
                ids.add(item.strip())
    return sorted(ids), found


async def _fetch_llm_models(
    store: SettingsStore,
    *,
    base_url: str | None = None,
    api_key: str | None = None,
) -> dict[str, Any]:
    try:
        runtime = await store.get_llm_runtime()
    except (SettingsValidationError, SettingsStoreError) as exc:
        logger.warning(
            "LLM settings could not be read for models: %s",
            type(exc).__name__,
        )
        return _llm_models_failure(
            "LLM 配置读取失败，请检查配置存储。"
        )

    stored_base_url = str(runtime.get("base_url") or "").strip()
    stored_api_key = str(runtime.get("api_key") or "").strip()
    resolved_base_url = (
        str(base_url or "").strip() or stored_base_url
    ).rstrip("/")
    incoming_api_key = str(api_key or "").strip()
    if incoming_api_key and not is_mask_placeholder(incoming_api_key):
        resolved_api_key = incoming_api_key
    else:
        resolved_api_key = stored_api_key
    if not resolved_base_url:
        return _llm_models_failure("LLM 尚未配置 Base URL。")

    headers = {"Accept": "application/json"}
    if resolved_api_key:
        headers["Authorization"] = f"Bearer {resolved_api_key}"
    try:
        async with httpx.AsyncClient(
            timeout=8.0,
            follow_redirects=False,
        ) as client:
            response = await client.get(
                f"{resolved_base_url}/models",
                headers=headers,
            )
    except httpx.TimeoutException:
        return _llm_models_failure(
            "请求超时（8 秒），请检查 LLM 服务是否已启动。"
        )
    except httpx.ConnectError:
        return _llm_models_failure(
            "无法连接 LLM 服务（连接被拒绝或地址不可达）。"
        )
    except httpx.InvalidURL:
        return _llm_models_failure(
            "Base URL 无效，请检查地址格式。"
        )
    except httpx.HTTPError as exc:
        return _llm_models_failure(
            f"LLM 模型列表请求失败（{type(exc).__name__}）。"
        )
    except Exception as exc:
        logger.warning(
            "LLM model list request failed: %s",
            type(exc).__name__,
        )
        return _llm_models_failure(
            f"LLM 模型列表请求失败（{type(exc).__name__}）。"
        )

    if not 200 <= response.status_code < 300:
        return _llm_models_failure(
            _llm_models_http_message(response.status_code)
        )
    try:
        payload = response.json()
    except Exception:
        return _llm_models_failure(
            "上游 /models 返回了无法解析的 JSON。"
        )
    models, found = _parse_llm_model_ids(payload)
    if not found:
        return _llm_models_failure(
            "上游 /models 返回格式无法识别。"
        )
    count = len(models)
    return {
        "ok": True,
        "models": models,
        "count": count,
        "message": f"已获取 {count} 个可用模型",
    }


async def _test_harness(app: Any) -> dict[str, Any]:
    harness = getattr(app.state, "harness", None)
    if harness is None:
        return {
            "ok": False,
            "latency_ms": None,
            "summary": "Harness 插件尚未初始化。",
        }
    started = time.perf_counter()
    try:
        overview = await harness.system_get_overview()
    except Exception as exc:
        latency = round((time.perf_counter() - started) * 1000)
        logger.warning("Harness connectivity probe failed: %s", exc)
        return {
            "ok": False,
            "latency_ms": latency,
            "summary": "硬件探针执行失败。",
        }
    latency = round((time.perf_counter() - started) * 1000)
    cpu = overview.get("cpu_percent")
    memory = overview.get("memory_percent")
    if cpu is not None and memory is not None:
        summary = f"探针正常，CPU {cpu}%，内存 {memory}%"
    else:
        summary = "探针正常。"
    return {"ok": True, "latency_ms": latency, "summary": summary}


async def _test_nextcloud(request: Request) -> dict[str, Any]:
    plugin = getattr(request.app.state, "nextcloud_plugin", None)
    if plugin is None:
        detail = "Nextcloud 插件尚未初始化。"
        return {
            "ok": False,
            "latency_ms": None,
            "summary": detail,
            "message": detail,
        }
    try:
        result = await plugin.test_connection()
    except Exception as exc:
        logger.warning(
            "Nextcloud connectivity probe failed: %s",
            type(exc).__name__,
        )
        detail = (
            "Nextcloud 连通测试执行失败："
            f"{type(exc).__name__}"
        )
        return {
            "ok": False,
            "latency_ms": None,
            "summary": detail,
            "message": detail,
        }
    if isinstance(result, dict):
        if not result.get("ok") and not result.get("message"):
            result["message"] = str(
                result.get("summary")
                or "Nextcloud 连通测试失败。"
            )
        return result
    detail = "Nextcloud 连通测试返回异常格式。"
    return {
        "ok": False,
        "latency_ms": None,
        "summary": detail,
        "message": detail,
    }


async def _test_discord(request: Request) -> dict[str, Any]:
    plugin = getattr(request.app.state, "discord_plugin", None)
    if plugin is None:
        return {
            "ok": False,
            "latency_ms": None,
            "summary": "Discord 插件尚未初始化。",
        }
    try:
        return await plugin.test_connection()
    except Exception as exc:
        logger.warning(
            "Discord connectivity probe failed: %s",
            type(exc).__name__,
        )
        return {
            "ok": False,
            "latency_ms": None,
            "summary": "Discord 连通测试执行失败，请检查配置。",
        }


# ----------------------------------------------------------------------
# Plugins and MCP
# ----------------------------------------------------------------------
class PluginUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = None
    config: dict[str, Any] | None = None
    risk_overrides: dict[str, Any] | None = None


class McpServerCreateRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    plugin_id: str | None = None
    name: str | None = None
    transport: Literal["sse", "streamable_http", "stdio"] | None = None
    enabled: bool = True
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    env: dict[str, str] | None = None
    headers: dict[str, str] | None = None
    config: dict[str, Any] | None = None


def _plugin_entry(app: Any, record: dict[str, Any]) -> dict[str, Any]:
    registry = getattr(app.state, "tool_registry", None)
    tools: list[dict[str, Any]] = []
    if registry is not None:
        for definition in registry.list_tools(plugin_id=record["plugin_id"]):
            try:
                effective = registry.effective_risk(definition.name)
            except Exception:
                effective = definition.default_risk
            tools.append(
                {
                    "name": definition.name,
                    "description": definition.description,
                    "default_risk": _risk_value(definition.default_risk),
                    "risk_level": _risk_value(effective),
                    "display_label": definition.display_label,
                    "parameters_schema": definition.parameters_schema,
                }
            )
    return {**record, "tools": tools}


def _refresh_registry(app: Any, record: dict[str, Any]) -> None:
    registry = getattr(app.state, "tool_registry", None)
    if registry is None:
        return
    plugin_id = record["plugin_id"]
    for definition in registry.list_tools(plugin_id=plugin_id):
        registry.clear_risk_override(definition.name)
    registry.configure_plugin(
        plugin_id,
        enabled=bool(record["enabled"]),
        risk_overrides=record["risk_overrides"],
    )


def _remove_registry_plugin(app: Any, plugin_id: str) -> None:
    registry = getattr(app.state, "tool_registry", None)
    if registry is None:
        return
    for definition in registry.list_tools(plugin_id=plugin_id):
        registry.unregister(definition.name)


async def _reload_discord_plugin(request: Request) -> None:
    plugin = getattr(request.app.state, "discord_plugin", None)
    if plugin is None:
        return
    try:
        await plugin.reload()
    except Exception as exc:
        logger.warning(
            "Discord plugin reload failed: %s",
            type(exc).__name__,
        )


async def _reload_ezviz(request: Request) -> None:
    store = _store(request)
    try:
        ezviz = await store.get_ezviz_runtime()
    except (SettingsValidationError, SettingsStoreError) as exc:
        logger.warning(
            "EZVIZ hot reload could not read settings: %s",
            type(exc).__name__,
        )
        return
    settings: Settings = request.app.state.settings
    config = EzvizStreamConfig.from_mapping(ezviz)
    loop = asyncio.get_running_loop()
    stream = getattr(request.app.state, "ezviz_stream", None)
    if stream is not None:
        try:
            setter = getattr(stream, "set_event_loop", None)
            if callable(setter):
                setter(loop)
            areload = getattr(stream, "areload", None)
            if callable(areload):
                await areload(config)
            else:
                reload_fn = getattr(stream, "reload", None)
                if callable(reload_fn):
                    await asyncio.to_thread(reload_fn, config)
        except Exception as exc:  # noqa: BLE001 - keep settings saved
            logger.warning(
                "EZVIZ stream reload failed: %s",
                type(exc).__name__,
            )
    hik_config = HikCameraConfig.from_settings(settings, ezviz)
    hik = getattr(request.app.state, "hik_camera", None)
    if hik is not None:
        try:
            setter = getattr(hik, "set_event_loop", None)
            if callable(setter):
                setter(loop)
            areload = getattr(hik, "areload", None)
            if callable(areload):
                await areload(hik_config)
            else:
                reload_fn = getattr(hik, "reload", None)
                if callable(reload_fn):
                    await asyncio.to_thread(reload_fn, hik_config)
        except Exception as exc:  # noqa: BLE001 - keep settings saved
            logger.warning(
                "HIK PTZ controller reload failed: %s",
                type(exc).__name__,
            )
    registry = getattr(request.app.state, "tool_registry", None)
    if registry is not None:
        try:
            registry.configure_plugin(
                "ezviz",
                enabled=bool(ezviz.get("enabled")),
            )
        except Exception as exc:  # noqa: BLE001 - keep settings saved
            logger.warning(
                "Camera tool plugin reload failed: %s",
                type(exc).__name__,
            )


async def _reload_audio_pipeline(request: Request) -> None:
    store = _store(request)
    try:
        audio = await store.get_audio_runtime()
    except (SettingsValidationError, SettingsStoreError) as exc:
        logger.warning(
            "Audio pipeline hot reload could not read settings: %s",
            type(exc).__name__,
        )
        return
    settings: Settings = request.app.state.settings
    settings.enable_audio_wake = bool(
        audio.get("enabled", settings.enable_audio_wake)
    )
    pipeline = getattr(request.app.state, "audio_pipeline", None)
    if pipeline is None:
        return
    config = AudioPipelineConfig.from_mapping(audio)
    loop = asyncio.get_running_loop()
    try:
        setter = getattr(pipeline, "set_event_loop", None)
        if callable(setter):
            setter(loop)
        areload = getattr(pipeline, "areload", None)
        if callable(areload):
            await areload(config)
        else:
            reload_fn = getattr(pipeline, "reload", None)
            if callable(reload_fn):
                await asyncio.to_thread(reload_fn, config)
    except Exception as exc:  # noqa: BLE001 - keep settings saved
        logger.warning(
            "Audio pipeline reload failed: %s",
            type(exc).__name__,
        )


async def _reload_vision_pipeline(request: Request) -> None:
    store = _store(request)
    try:
        vision = await store.get_vision_runtime()
        display_eco = await store.get_section(
            "display_eco",
            masked=False,
        )
    except (SettingsValidationError, SettingsStoreError) as exc:
        logger.warning(
            "Vision pipeline hot reload could not read settings: %s",
            type(exc).__name__,
        )
        return
    settings: Settings = request.app.state.settings
    settings.enable_vision = bool(
        vision.get("enabled", settings.enable_vision)
    )
    try:
        settings.vision_sample_interval_sec = float(
            vision.get(
                "sample_interval_sec",
                settings.vision_sample_interval_sec,
            )
        )
        settings.vision_sedentary_threshold_min = int(
            vision.get(
                "sit_remind_minutes",
                settings.vision_sedentary_threshold_min,
            )
        )
    except (TypeError, ValueError):
        pass
    pipeline = getattr(request.app.state, "vision_pipeline", None)
    if pipeline is None:
        return
    config = VisionPipelineConfig.from_mapping(
        vision,
        display_eco,
        settings=settings,
    )
    try:
        areload = getattr(pipeline, "areload", None)
        if callable(areload):
            await areload(config)
        else:
            reload_fn = getattr(pipeline, "reload", None)
            if callable(reload_fn):
                reload_fn(config)
    except Exception as exc:  # noqa: BLE001 - keep settings saved
        logger.warning(
            "Vision pipeline reload failed: %s",
            type(exc).__name__,
        )


async def _reload_mcp_bridge(request: Request) -> None:
    bridge = getattr(request.app.state, "mcp_bridge", None)
    if bridge is None:
        return
    try:
        await bridge.reload()
    except Exception as exc:
        logger.warning(
            "MCP bridge reload failed: %s",
            type(exc).__name__,
        )


@router.get("/plugins")
async def list_plugins(request: Request) -> dict[str, Any]:
    """List built-in plugins and registered external MCP servers."""
    store = _store(request)
    try:
        records = await store.list_plugins_masked()
    except SettingsValidationError as exc:
        _http_error(422, "PLUGIN_VALIDATION_ERROR", "插件配置校验失败", str(exc))
    except SettingsStoreError as exc:
        logger.error("Could not read plugin configs: %s", exc)
        _http_error(500, "SETTINGS_STORE_ERROR", "读取插件配置失败", str(exc))

    entries = [_plugin_entry(request.app, record) for record in records]
    mcp_servers = [
        entry for entry in entries if entry["plugin_type"] == "mcp"
    ]
    return {
        "plugins": entries,
        "mcp_servers": mcp_servers,
        "count": len(entries),
    }


@router.put("/plugins/{plugin_id}")
async def update_plugin(
    request: Request,
    plugin_id: str,
    body: PluginUpdateRequest,
) -> dict[str, Any]:
    """Update plugin switch/config/risk overrides and refresh ToolRegistry."""
    store = _store(request)
    try:
        record = await store.update_plugin(
            plugin_id,
            enabled=body.enabled,
            config=body.config,
            risk_overrides=body.risk_overrides,
        )
    except PluginNotFoundError:
        _http_error(404, "PLUGIN_NOT_FOUND", f"插件 {plugin_id!r} 不存在")
    except SettingsValidationError as exc:
        _http_error(422, "PLUGIN_VALIDATION_ERROR", "插件配置校验失败", str(exc))
    except SettingsStoreError as exc:
        logger.error("Could not update plugin %s: %s", plugin_id, exc)
        _http_error(500, "SETTINGS_STORE_ERROR", "保存插件配置失败", str(exc))

    _refresh_registry(request.app, record)
    if plugin_id == "nextcloud":
        nextcloud_plugin = getattr(
            request.app.state,
            "nextcloud_plugin",
            None,
        )
        if nextcloud_plugin is not None:
            try:
                await nextcloud_plugin.refresh_config()
            except Exception as exc:
                logger.warning(
                    "Nextcloud config refresh failed after plugin update: %s",
                    type(exc).__name__,
                )
    if plugin_id == "discord":
        await _reload_discord_plugin(request)
    if record.get("plugin_type") == "mcp" or plugin_id.startswith("mcp:"):
        await _reload_mcp_bridge(request)
    return _plugin_entry(request.app, record)


@router.post("/plugins/mcp")
async def create_mcp_server(
    request: Request,
    body: McpServerCreateRequest,
) -> dict[str, Any]:
    """Register a new external MCP server configuration."""
    store = _store(request)
    plugin_id = _resolve_mcp_plugin_id(body.plugin_id, body.name)
    merged_config = _build_mcp_config(body)
    try:
        record = await store.create_mcp_server(
            plugin_id,
            enabled=bool(body.enabled),
            config=merged_config,
        )
    except PluginConflictError:
        _http_error(
            409,
            "MCP_ALREADY_EXISTS",
            f"MCP Server {plugin_id!r} 已存在",
        )
    except SettingsValidationError as exc:
        _http_error(422, "MCP_VALIDATION_ERROR", "MCP 配置校验失败", str(exc))
    except SettingsStoreError as exc:
        logger.error("Could not create MCP server %s: %s", plugin_id, exc)
        _http_error(500, "SETTINGS_STORE_ERROR", "保存 MCP 配置失败", str(exc))

    _refresh_registry(request.app, record)
    await _reload_mcp_bridge(request)
    return _plugin_entry(request.app, record)


def _resolve_mcp_plugin_id(
    raw_plugin_id: str | None,
    raw_name: str | None,
) -> str:
    plugin_id = (raw_plugin_id or "").strip()
    name = (raw_name or "").strip()
    if not plugin_id:
        if not name:
            _http_error(
                422,
                "MCP_NAME_REQUIRED",
                "必须提供 plugin_id 或 name",
            )
        plugin_id = f"mcp:{name}"
    elif not plugin_id.startswith("mcp:"):
        plugin_id = f"mcp:{plugin_id}"
    name_part = plugin_id[len("mcp:"):]
    if (
        not name_part
        or name_part in {".", ".."}
        or not MCP_NAME_PATTERN.fullmatch(name_part)
    ):
        _http_error(
            422,
            "INVALID_MCP_NAME",
            "MCP Server 名称只能包含字母、数字、点、下划线和连字符",
        )
    return plugin_id


def _build_mcp_config(body: McpServerCreateRequest) -> dict[str, Any]:
    raw = body.model_dump(exclude_unset=True)
    merged: dict[str, Any] = dict(body.config or {})
    for key, value in raw.items():
        if key in {"plugin_id", "name", "enabled", "config"} or value is None:
            continue
        merged[key] = value

    transport = str(merged.get("transport", "sse")).strip().lower()
    if transport not in MCP_TRANSPORTS:
        _http_error(
            422,
            "MCP_VALIDATION_ERROR",
            f"不支持的 MCP transport {transport!r}",
        )
    merged["transport"] = transport

    if transport == "stdio":
        command = merged.get("command")
        if not isinstance(command, str) or not command.strip():
            _http_error(
                422,
                "MCP_VALIDATION_ERROR",
                "stdio MCP Server 必须提供 command",
            )
    else:
        url = merged.get("url")
        if not isinstance(url, str) or not url.strip():
            _http_error(
                422,
                "MCP_VALIDATION_ERROR",
                "远程 MCP Server 必须提供 url",
            )
    return merged


@router.delete("/plugins/mcp/{plugin_id}")
async def delete_mcp_server(
    request: Request,
    plugin_id: str,
) -> dict[str, Any]:
    """Remove an external MCP server configuration."""
    store = _store(request)
    normalized = plugin_id.strip()
    if not normalized.startswith("mcp:"):
        normalized = f"mcp:{normalized}"
    deleted = await store.delete_mcp_server(normalized)
    if not deleted:
        _http_error(404, "MCP_NOT_FOUND", f"MCP Server {normalized!r} 不存在")
    _remove_registry_plugin(request.app, normalized)
    await _reload_mcp_bridge(request)
    return {"plugin_id": normalized, "deleted": True, "status": "ok"}


# ----------------------------------------------------------------------
# Persona cards
# ----------------------------------------------------------------------
def _cards_root(request: Request) -> Path:
    settings: Settings = request.app.state.settings
    return settings.character_cards_dir.resolve()


def _validate_card_filename(filename: str) -> str:
    if not isinstance(filename, str) or not filename.strip():
        _http_error(400, "INVALID_PERSONA_FILENAME", "人设卡文件名不能为空")
    name = filename.strip()
    if name != filename:
        _http_error(
            400,
            "INVALID_PERSONA_FILENAME",
            "人设卡文件名不能包含首尾空白",
        )
    if (
        name in {".", ".."}
        or name.startswith(".")
        or any(separator in name for separator in ("/", "\\", ":"))
        or any(ord(char) < 32 for char in name)
        or any(char in name for char in '<>:"|?*')
    ):
        _http_error(
            400,
            "INVALID_PERSONA_FILENAME",
            "人设卡文件名包含非法路径字符",
        )
    if Path(name).suffix.lower() not in CARD_SUFFIXES:
        _http_error(
            400,
            "INVALID_PERSONA_FILENAME",
            "人设卡文件必须以 .yaml 或 .yml 结尾",
        )
    return name


def _card_path(request: Request, filename: str) -> Path:
    name = _validate_card_filename(filename)
    root = _cards_root(request)
    candidate = (root / name).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        _http_error(400, "INVALID_PERSONA_FILENAME", "人设卡路径越界")
    if candidate.parent != root:
        _http_error(400, "INVALID_PERSONA_FILENAME", "人设卡路径越界")
    return candidate


def _card_metadata(
    filename: str,
    raw_text: str,
    parsed: Any,
    error: str | None,
    active_filename: str | None,
) -> dict[str, Any]:
    card_id: str | None = None
    name: str | None = None
    aliases: list[str] = []
    language: str | None = None
    valid = False
    if error is None:
        try:
            card = PersonaCard.model_validate(parsed)
        except ValidationError as exc:
            error = _format_validation_error(exc)
        else:
            valid = True
            card_id = card.meta.card_id
            name = card.meta.name
            aliases = list(card.meta.aliases)
            language = card.meta.language
    return {
        "filename": filename,
        "card_id": card_id,
        "name": name,
        "aliases": aliases,
        "language": language,
        "valid": valid,
        "active": filename == active_filename,
        "error": error,
        "size_bytes": len(raw_text.encode("utf-8")),
    }


@router.get("/persona/cards")
async def list_persona_cards(request: Request) -> dict[str, Any]:
    """List metadata for every YAML persona card in ``character_cards_dir``."""
    cards_dir = _cards_root(request)
    persona: PersonaManager | None = getattr(request.app.state, "persona", None)
    active_filename = persona.active_filename if persona is not None else None
    cards: list[dict[str, Any]] = []
    if cards_dir.is_dir():
        try:
            entries = sorted(cards_dir.iterdir(), key=lambda item: item.name)
        except OSError:
            entries = []
        for path in entries:
            try:
                if (
                    not path.is_file()
                    or path.is_symlink()
                    or path.suffix.lower() not in CARD_SUFFIXES
                ):
                    continue
            except OSError:
                continue
            try:
                raw_text = await asyncio.to_thread(
                    path.read_text,
                    encoding="utf-8",
                )
            except (OSError, UnicodeError) as exc:
                cards.append(
                    _card_metadata(
                        path.name,
                        "",
                        None,
                        f"could not read card: {exc}",
                        active_filename,
                    )
                )
                continue
            try:
                parsed = yaml.safe_load(raw_text)
            except yaml.YAMLError as exc:
                cards.append(
                    _card_metadata(
                        path.name,
                        raw_text,
                        None,
                        f"invalid YAML: {exc}",
                        active_filename,
                    )
                )
                continue
            if not isinstance(parsed, dict):
                cards.append(
                    _card_metadata(
                        path.name,
                        raw_text,
                        parsed,
                        "persona card must be a YAML mapping",
                        active_filename,
                    )
                )
                continue
            cards.append(
                _card_metadata(
                    path.name,
                    raw_text,
                    parsed,
                    None,
                    active_filename,
                )
            )
    return {
        "cards": cards,
        "items": cards,
        "count": len(cards),
        "active_card_file": active_filename,
    }


@router.get("/persona/cards/{filename}")
async def get_persona_card(
    request: Request,
    filename: str,
) -> dict[str, Any]:
    """Return the validated JSON structure and raw YAML text of one card."""
    path = _card_path(request, filename)
    if not path.is_file():
        _http_error(404, "PERSONA_CARD_NOT_FOUND", f"人设卡 {filename!r} 不存在")
    try:
        raw_text = await asyncio.to_thread(path.read_text, encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        _http_error(404, "PERSONA_CARD_NOT_FOUND", "无法读取人设卡", str(exc))

    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        _http_error(422, "PERSONA_YAML_INVALID", "人设卡不是合法 YAML", str(exc))
    if not isinstance(parsed, dict):
        _http_error(422, "PERSONA_CARD_INVALID", "人设卡必须是 YAML 映射")

    try:
        card = PersonaCard.model_validate(parsed)
    except ValidationError as exc:
        _http_error(
            422,
            "PERSONA_CARD_INVALID",
            "人设卡 Schema 校验失败",
            _format_validation_error(exc),
        )

    persona: PersonaManager | None = getattr(request.app.state, "persona", None)
    active_filename = persona.active_filename if persona is not None else None
    return {
        "filename": filename,
        "card_id": card.meta.card_id,
        "active": filename == active_filename,
        "valid": True,
        "yaml": raw_text,
        "raw_yaml": raw_text,
        "parsed": card.model_dump(mode="json"),
    }


async def _atomic_write_text(path: Path, text: str) -> None:
    def _write() -> None:
        temp_path = path.with_name(
            f".{path.name}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temp_path.write_text(text, encoding="utf-8")
            os.replace(temp_path, path)
        finally:
            temp_path.unlink(missing_ok=True)

    await asyncio.to_thread(_write)


async def _extract_card_yaml(request: Request) -> str:
    raw_body = await request.body()
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            _http_error(
                422,
                "INVALID_REQUEST_BODY",
                "请求体不是合法 JSON",
                str(exc),
            )
        if isinstance(payload, str):
            text = payload
        elif isinstance(payload, dict):
            text = None
            for key in ("yaml", "raw_yaml", "content", "raw"):
                value = payload.get(key)
                if isinstance(value, str):
                    text = value
                    break
            if text is None:
                _http_error(
                    422,
                    "MISSING_YAML",
                    "请求体必须包含 yaml 字段",
                )
        else:
            _http_error(
                422,
                "INVALID_REQUEST_BODY",
                "请求体必须是 YAML 字符串或包含 yaml 字段的对象",
            )
    else:
        try:
            text = raw_body.decode("utf-8")
        except UnicodeDecodeError as exc:
            _http_error(
                400,
                "INVALID_ENCODING",
                "人设卡内容必须是 UTF-8 文本",
                str(exc),
            )
    if not text.strip():
        _http_error(422, "EMPTY_YAML", "人设卡内容不能为空")
    return text


@router.put("/persona/cards/{filename}")
async def put_persona_card(
    request: Request,
    filename: str,
) -> dict[str, Any]:
    """Validate YAML, write it atomically and hot-reload PersonaManager."""
    path = _card_path(request, filename)
    text = await _extract_card_yaml(request)

    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        _http_error(422, "PERSONA_YAML_INVALID", "人设卡不是合法 YAML", str(exc))
    if not isinstance(parsed, dict):
        _http_error(422, "PERSONA_CARD_INVALID", "人设卡必须是 YAML 映射")
    try:
        PersonaCard.model_validate(parsed)
    except ValidationError as exc:
        _http_error(
            422,
            "PERSONA_CARD_INVALID",
            "人设卡 Schema 校验失败",
            _format_validation_error(exc),
        )

    persona: PersonaManager | None = getattr(request.app.state, "persona", None)
    if persona is None:
        _http_error(503, "PERSONA_UNAVAILABLE", "人设管理器尚未就绪")

    had_previous = path.is_file()
    previous_text: str | None = None
    if had_previous:
        try:
            previous_text = await asyncio.to_thread(
                path.read_text,
                encoding="utf-8",
            )
        except (OSError, UnicodeError):
            previous_text = None

    await _atomic_write_text(path, text)
    try:
        reloaded = await persona.reload(filename)
    except PersonaError as exc:
        if previous_text is not None:
            await _atomic_write_text(path, previous_text)
        elif not had_previous:
            await asyncio.to_thread(path.unlink, missing_ok=True)
        _http_error(
            422,
            "PERSONA_RELOAD_FAILED",
            "人设卡热重载失败",
            str(exc),
        )

    store = getattr(request.app.state, "settings_store", None)
    if store is not None:
        try:
            await store.update_section(
                "persona",
                {"active_card_file": filename},
            )
        except SettingsStoreError as exc:
            logger.warning(
                "Persona card reloaded but active_card_file was not persisted: %s",
                exc,
            )

    avatar_binding = reloaded.avatar_binding.model_dump(mode="json")
    return {
        "filename": filename,
        "card_id": reloaded.meta.card_id,
        "active": True,
        "valid": True,
        "reloaded": True,
        "avatar_binding": avatar_binding,
        "yaml": text,
        "raw_yaml": text,
        "parsed": reloaded.model_dump(mode="json"),
    }


# ----------------------------------------------------------------------
# Proactive DND
# ----------------------------------------------------------------------
class DndRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    minutes: int = Field(ge=0)


async def restore_dnd_until(
    db: Database,
    settings: Settings,
) -> datetime | None:
    """Load a non-expired DND deadline persisted before a restart."""
    row = await db.fetchone(
        "SELECT value_text FROM proactive_state WHERE key = ?",
        ("dnd_until",),
    )
    if row is None:
        return None
    raw = str(row["value_text"] or "").strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        logger.warning("Ignoring malformed persisted dnd_until timestamp")
        await db.execute(
            "DELETE FROM proactive_state WHERE key = ?",
            ("dnd_until",),
        )
        return None
    tzinfo = _tzinfo(settings)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tzinfo) if tzinfo else parsed.astimezone()
    elif tzinfo is not None:
        parsed = parsed.astimezone(tzinfo)
    if parsed <= _now(settings):
        await db.execute(
            "DELETE FROM proactive_state WHERE key = ?",
            ("dnd_until",),
        )
        return None
    return parsed


@router.post("/proactive/dnd")
async def set_proactive_dnd(
    request: Request,
    body: DndRequest,
) -> dict[str, str | None]:
    """Set or clear the temporary do-not-disturb deadline."""
    db = _database(request)
    settings: Settings = request.app.state.settings
    now = _now(settings)
    updated_at = now.isoformat(timespec="seconds")

    if body.minutes <= 0:
        await db.execute(
            "DELETE FROM proactive_state WHERE key = ?",
            ("dnd_until",),
        )
        request.app.state.dnd_until = None
        return {"dnd_until": None}

    deadline = now + timedelta(minutes=body.minutes)
    deadline_iso = deadline.isoformat(timespec="seconds")
    await db.execute(
        "INSERT INTO proactive_state (key, value_text, updated_at) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET "
        "value_text = excluded.value_text, "
        "updated_at = excluded.updated_at",
        ("dnd_until", deadline_iso, updated_at),
    )
    # Keep the in-memory health value at the same seconds precision as the
    # stored ISO timestamp (the engine reads the same row).
    request.app.state.dnd_until = datetime.fromisoformat(deadline_iso)
    return {"dnd_until": deadline_iso}
