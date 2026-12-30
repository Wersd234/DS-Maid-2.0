"""Nextcloud CalDAV / WebDAV plugin for the local maid agent.

All network I/O is performed by the synchronous ``caldav`` and ``webdav4``
libraries inside :func:`asyncio.to_thread` worker threads.  Credentials are
read from :class:`app.core.settings_store.SettingsStore` (the ``app_password``
field is stored encrypted) and are never written to logs or returned in error
messages.
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import ssl
import time
import uuid
import warnings
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, tzinfo
from typing import Any, Final
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import Settings
from app.core.crypto import decrypt_sensitive_config
from app.core.database import Database
from app.core.event_bus import EventBus
from app.core.settings_store import SettingsStore
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

logger = logging.getLogger(__name__)

PLUGIN_ID: Final[str] = "nextcloud"
NETWORK_TIMEOUT_SECONDS: Final[int] = 10
REMINDER_INTERVAL_MINUTES: Final[int] = 5
REMINDER_LOOKAHEAD_MINUTES: Final[int] = 20
REMINDER_LEAD_MINUTES: Final[int] = 15
DND_KEY: Final[str] = "dnd_until"
REMINDER_KEY_PREFIX: Final[str] = "reminded:nc_event"
MAX_NOTE_SEARCH_RESULTS: Final[int] = 20
MAX_NOTE_FILE_BYTES: Final[int] = 1_000_000
_URL_USERINFO_PATTERN = re.compile(r"(?<=://)[^/@\s]+@")
_SENSITIVE_QUERY_PATTERN = re.compile(
    r"(?i)\b(password|passwd|token|secret|app_password)=([^&\s]+)"
)

ClientFactory = Callable[..., Any]
NowProvider = Callable[[], datetime]


class NextcloudError(RuntimeError):
    """User-facing Nextcloud failure with a secret-free message."""


@dataclass(frozen=True, slots=True)
class NextcloudConfig:
    """Decrypted Nextcloud plugin configuration."""

    base_url: str
    username: str
    app_password: str = field(default="", repr=False)
    default_calendar: str = "primary"
    notes_dir: str = "/Notes"
    verify_ssl: bool = True
    enabled: bool = True

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        enabled: bool = True,
    ) -> NextcloudConfig:
        def _text(key: str, fallback: str) -> str:
            value = raw.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            return fallback

        password_value = raw.get("app_password")
        password = (
            password_value.strip()
            if isinstance(password_value, str)
            else ""
        )
        return cls(
            base_url=_text("base_url", ""),
            username=_text("username", ""),
            app_password=password,
            default_calendar=_text("default_calendar", "primary"),
            notes_dir=_text("notes_dir", "/Notes"),
            verify_ssl=_coerce_bool(raw.get("verify_ssl"), True),
            enabled=enabled,
        )

    @property
    def configured(self) -> bool:
        return bool(
            self.base_url.strip()
            and self.username.strip()
            and self.app_password.strip()
        )

    @property
    def caldav_url(self) -> str:
        return f"{self.base_url.rstrip('/')}/remote.php/dav/"

    @property
    def webdav_url(self) -> str:
        base = self.base_url.rstrip("/")
        user = quote(self.username, safe="")
        return f"{base}/remote.php/dav/files/{user}/"


def _optional_text(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _coerce_bool(value: Any, fallback: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().lower()
        if text in {"1", "true", "yes", "on"}:
            return True
        if text in {"0", "false", "no", "off"}:
            return False
    return fallback


def _silence_insecure_warnings() -> None:
    try:
        from urllib3.exceptions import InsecureRequestWarning
    except ImportError:
        pass
    else:
        warnings.filterwarnings("ignore", category=InsecureRequestWarning)
    try:
        from urllib3_future.exceptions import (
            InsecureRequestWarning as FutureInsecureRequestWarning,
        )
    except ImportError:
        pass
    else:
        warnings.filterwarnings(
            "ignore",
            category=FutureInsecureRequestWarning,
        )
    warnings.filterwarnings(
        "ignore",
        message="Unverified HTTPS request",
    )


def _redact_error_text(
    text: str,
    config: NextcloudConfig,
) -> str:
    result = text
    secrets_to_redact = (
        config.app_password,
        quote(config.app_password, safe=""),
        config.username,
        quote(config.username, safe=""),
    )
    for secret in secrets_to_redact:
        if secret:
            result = result.replace(secret, "***")
    result = _URL_USERINFO_PATTERN.sub("***@", result)
    result = _SENSITIVE_QUERY_PATTERN.sub(r"\1=***", result)
    result = " ".join(result.split())
    if len(result) > 200:
        return result[:197] + "..."
    return result


def _extract_http_status(exc: BaseException, text: str) -> int | None:
    for attribute in ("status_code", "status"):
        raw = getattr(exc, attribute, None)
        if isinstance(raw, int) and 100 <= raw <= 599:
            return raw
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int) and 100 <= status_code <= 599:
        return status_code
    match = re.search(r"\bHTTP\s+(\d{3})\b", text)
    if match:
        return int(match.group(1))
    match = re.search(r"\b(\d{3})\s+(?:Client|Server)\s+Error\b", text)
    if match:
        return int(match.group(1))
    return None


def _describe_connection_error(
    exc: BaseException,
    config: NextcloudConfig,
) -> str:
    type_name = type(exc).__name__
    raw_text = str(exc)
    lowered = raw_text.lower()
    reasons: list[str] = []
    if (
        isinstance(exc, ssl.SSLError)
        or "certificate" in lowered
        or "ssl" in type_name.lower()
    ):
        reasons.append(
            "SSL 证书校验失败（局域网自签证书可关闭 verify_ssl）"
        )
    if (
        isinstance(exc, TimeoutError)
        or "timeout" in lowered
        or "timed out" in lowered
    ):
        reasons.append("连接超时")
    if (
        isinstance(exc, ConnectionRefusedError)
        or "connection refused" in lowered
        or "connectionrefused" in type_name.lower()
    ):
        reasons.append("连接被拒绝")
    status = _extract_http_status(exc, raw_text)
    if status is not None:
        reasons.append(f"HTTP {status}")
        status_meanings = {
            400: "请求无效",
            401: "认证失败",
            403: "无访问权限",
            404: "资源或路径不存在",
        }
        if status in status_meanings:
            reasons.append(status_meanings[status])
    if not reasons:
        sanitized = _redact_error_text(raw_text, config)
        reasons.append(sanitized or "未知连接错误")
    reason_text = "；".join(reasons)
    return f"{type_name}: {reason_text}"


def _coerce_config(
    value: NextcloudConfig | Mapping[str, Any] | None,
) -> NextcloudConfig | None:
    if value is None:
        return None
    if isinstance(value, NextcloudConfig):
        return value
    if isinstance(value, Mapping):
        enabled_value = value.get("enabled")
        return NextcloudConfig.from_mapping(
            value,
            enabled=True if enabled_value is None else bool(enabled_value),
        )
    raise TypeError("config must be a NextcloudConfig or a mapping")


def _default_caldav_client_factory(**kwargs: Any) -> Any:
    try:
        import caldav
    except ImportError as exc:  # pragma: no cover - depends on installation
        raise NextcloudError(
            "Nextcloud CalDAV 客户端库 caldav 未安装。"
        ) from exc
    return caldav.DAVClient(**kwargs)


def _default_webdav_client_factory(**kwargs: Any) -> Any:
    try:
        from webdav4.client import Client
    except ImportError as exc:  # pragma: no cover - depends on installation
        raise NextcloudError(
            "Nextcloud WebDAV 客户端库 webdav4 未安装。"
        ) from exc
    return Client(**kwargs)


def _close_client_sync(client: Any) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
            return
        except Exception:
            pass
    http_client = getattr(client, "http", None)
    close_http = getattr(http_client, "close", None)
    if callable(close_http):
        try:
            close_http()
        except Exception:
            pass


def _calendar_display_name(calendar_obj: Any) -> str:
    getter = getattr(calendar_obj, "get_display_name", None)
    if callable(getter):
        try:
            value = getter()
        except Exception:
            value = None
        if isinstance(value, str) and value.strip():
            return value.strip()
    for attribute in ("name", "id", "url"):
        value = getattr(calendar_obj, attribute, None)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return "nextcloud-calendar"


def _select_calendar(
    calendars: Sequence[Any],
    requested: str | None,
) -> Any:
    if not calendars:
        raise NextcloudError("未发现可用的 Nextcloud 日历。")
    target = (requested or "primary").strip()
    if target.casefold() in {"primary", "default", "默认"}:
        return calendars[0]
    lowered = target.casefold()
    for calendar_obj in calendars:
        candidates = {
            _calendar_display_name(calendar_obj).casefold(),
            str(getattr(calendar_obj, "id", "") or "").casefold(),
            str(getattr(calendar_obj, "url", "") or "").casefold(),
        }
        if lowered in candidates:
            return calendar_obj
    raise NextcloudError(f"未找到名为 {target!r} 的 Nextcloud 日历。")


def _parse_iso_datetime(
    value: str,
    default_tz: tzinfo,
    label: str,
) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise NextcloudError(f"{label}不能为空。")
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise NextcloudError(
            f"{label}格式无效，请使用 ISO 8601 时间。"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_tz)
    return parsed


def _validate_range(start: datetime, end: datetime) -> None:
    if end <= start:
        raise NextcloudError("结束时间必须晚于开始时间。")


def _normalise_for_ics(value: datetime, default_tz: tzinfo) -> datetime:
    if isinstance(value.tzinfo, ZoneInfo):
        return value
    return value.astimezone(default_tz)


def _component_datetime(
    component: Any,
    key: str,
    default_tz: tzinfo,
) -> datetime | None:
    raw = component.get(key)
    if raw is None:
        return None
    value = getattr(raw, "dt", raw)
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=default_tz)
        return value
    if isinstance(value, date):
        return datetime(
            value.year,
            value.month,
            value.day,
            tzinfo=default_tz,
        )
    return None


def _component_text(component: Any, key: str) -> str:
    raw = component.get(key)
    if raw is None:
        return ""
    return str(raw).strip()


def _extract_component(resource: Any) -> Any | None:
    for attribute in (
        "get_icalendar_component",
        "icalendar_component",
        "component",
    ):
        candidate = getattr(resource, attribute, None)
        if candidate is None:
            continue
        if callable(candidate):
            try:
                candidate = candidate()
            except Exception:
                continue
        if hasattr(candidate, "get"):
            return candidate
    if hasattr(resource, "get"):
        return resource
    data = getattr(resource, "data", None)
    if isinstance(data, str) and data.strip():
        try:
            import icalendar

            parsed = icalendar.Calendar.from_ical(data)
        except Exception:
            return None
        for component_name in ("VEVENT", "VTODO"):
            components = list(parsed.walk(component_name))
            if components:
                return components[0]
    return None


def _event_record(
    component: Any,
    calendar_name: str,
    default_tz: tzinfo,
) -> dict[str, Any] | None:
    start = _component_datetime(component, "dtstart", default_tz)
    end = _component_datetime(component, "dtend", default_tz)
    if start is not None and end is None:
        duration_value = component.get("duration")
        raw_duration = getattr(duration_value, "dt", duration_value)
        if isinstance(raw_duration, timedelta):
            end = start + raw_duration
    if start is not None and end is None:
        end = start
    return {
        "uid": _component_text(component, "uid"),
        "title": _component_text(component, "summary") or "(无标题)",
        "start_iso": start.isoformat() if start else None,
        "end_iso": end.isoformat() if end else None,
        "location": _component_text(component, "location"),
        "description": _component_text(component, "description"),
        "calendar": calendar_name,
    }


def _todo_record(
    component: Any,
    calendar_name: str,
    default_tz: tzinfo,
) -> dict[str, Any]:
    due = _component_datetime(component, "due", default_tz)
    status = (
        _component_text(component, "status").upper()
        or "NEEDS-ACTION"
    )
    return {
        "uid": _component_text(component, "uid"),
        "title": _component_text(component, "summary") or "(无标题)",
        "status": status,
        "due_iso": due.isoformat() if due else None,
        "description": _component_text(component, "description"),
        "calendar": calendar_name,
    }


def _build_event_ics(
    *,
    uid: str,
    title: str,
    start: datetime,
    end: datetime,
    location: str | None,
    description: str | None,
) -> str:
    try:
        import icalendar
    except ImportError as exc:  # pragma: no cover - depends on installation
        raise NextcloudError(
            "icalendar 依赖未安装，无法生成标准 VEVENT。"
        ) from exc

    calendar = icalendar.Calendar()
    calendar.add("prodid", "-//DeepSeek Maid//Nextcloud Plugin//CN")
    calendar.add("version", "2.0")
    calendar.add("calscale", "GREGORIAN")
    _add_timezone_components(calendar, icalendar, (start, end))

    event = icalendar.Event()
    event.add("uid", uid)
    event.add("dtstamp", datetime.now(UTC))
    event.add("dtstart", start)
    event.add("dtend", end)
    event.add("summary", title)
    event.add("status", "CONFIRMED")
    if location:
        event.add("location", location)
    if description:
        event.add("description", description)
    calendar.add_component(event)
    return calendar.to_ical().decode("utf-8")


def _build_todo_ics(
    *,
    uid: str,
    title: str,
    due: datetime | None,
    description: str | None,
) -> str:
    try:
        import icalendar
    except ImportError as exc:  # pragma: no cover - depends on installation
        raise NextcloudError(
            "icalendar 依赖未安装，无法生成标准 VTODO。"
        ) from exc

    calendar = icalendar.Calendar()
    calendar.add("prodid", "-//DeepSeek Maid//Nextcloud Plugin//CN")
    calendar.add("version", "2.0")
    calendar.add("calscale", "GREGORIAN")
    if due is not None:
        _add_timezone_components(calendar, icalendar, (due,))

    todo = icalendar.Todo()
    todo.add("uid", uid)
    todo.add("dtstamp", datetime.now(UTC))
    todo.add("summary", title)
    todo.add("status", "NEEDS-ACTION")
    if due is not None:
        todo.add("due", due)
    if description:
        todo.add("description", description)
    calendar.add_component(todo)
    return calendar.to_ical().decode("utf-8")


def _add_timezone_components(
    calendar: Any,
    icalendar_module: Any,
    datetimes: Sequence[datetime],
) -> None:
    seen: set[str] = set()
    for value in datetimes:
        zone = value.tzinfo
        if not isinstance(zone, ZoneInfo):
            continue
        if zone.key in seen:
            continue
        seen.add(zone.key)
        calendar.add_component(
            icalendar_module.Timezone.from_tzinfo(zone)
        )


def _normalise_notes_dir(notes_dir: str) -> str:
    value = (notes_dir or "/Notes").strip().strip("/")
    parts = [part for part in value.split("/") if part and part != "."]
    if any(part == ".." for part in parts):
        raise NextcloudError("notes_dir 不能包含 ../ 路径穿越。")
    return "/".join(parts)


def _validate_note_filename(filename: str) -> str:
    if not isinstance(filename, str) or not filename.strip():
        raise NextcloudError("笔记文件名不能为空。")
    name = filename.strip()
    if name != filename:
        raise NextcloudError("笔记文件名不能包含首尾空白。")
    if (
        name in {".", ".."}
        or ".." in name
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise NextcloudError(
            "笔记文件名不合法：禁止包含路径穿越或路径分隔符。"
        )
    return name


def _join_notes_path(notes_dir: str, filename: str) -> str:
    root = _normalise_notes_dir(notes_dir)
    return f"{root}/{filename}" if root else filename


def _snippet(text: str, query: str) -> str:
    lowered = text.casefold()
    index = lowered.find(query.casefold())
    if index < 0:
        return text[:160].strip()
    start = max(0, index - 60)
    end = min(len(text), index + len(query) + 100)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end].strip()}{suffix}"


class NextcloudPlugin:
    """Expose Nextcloud calendar, task and note operations as agent tools."""

    PLUGIN_ID = PLUGIN_ID

    def __init__(
        self,
        settings: Settings | None = None,
        settings_store: SettingsStore | None = None,
        db: Database | None = None,
        event_bus: EventBus | None = None,
        orchestrator: Any | None = None,
        *,
        config: NextcloudConfig | Mapping[str, Any] | None = None,
        caldav_client_factory: ClientFactory | None = None,
        webdav_client_factory: ClientFactory | None = None,
        now_fn: NowProvider | None = None,
        timezone: str | None = None,
    ) -> None:
        self.settings = settings
        self._settings_store = settings_store
        self._db = db
        self._event_bus = event_bus
        self._orchestrator = orchestrator
        self._caldav_client_factory: ClientFactory = (
            caldav_client_factory or _default_caldav_client_factory
        )
        self._webdav_client_factory: ClientFactory = (
            webdav_client_factory or _default_webdav_client_factory
        )
        self._now_fn = now_fn
        if timezone is None:
            zone_name = (
                settings.tz if settings is not None else ""
            ) or os.getenv("TZ", "UTC")
        else:
            zone_name = timezone
        try:
            self._tzinfo: ZoneInfo | None = ZoneInfo(zone_name)
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Unknown Nextcloud timezone %r; falling back to local time",
                zone_name,
            )
            self._tzinfo = None
        self._explicit_config = _coerce_config(config)
        self._config: NextcloudConfig | None = self._explicit_config

    # ------------------------------------------------------------------
    # Time and configuration helpers
    # ------------------------------------------------------------------
    @property
    def current_config(self) -> NextcloudConfig | None:
        return self._config

    def set_orchestrator(self, orchestrator: Any | None) -> None:
        self._orchestrator = orchestrator

    @property
    def _default_tz(self) -> tzinfo:
        if self._tzinfo is not None:
            return self._tzinfo
        return datetime.now().astimezone().tzinfo or UTC

    def _now(self) -> datetime:
        if self._now_fn is not None:
            value = self._now_fn()
            if value.tzinfo is None:
                return value.replace(tzinfo=self._default_tz)
            return value
        return datetime.now(self._default_tz)

    async def refresh_config(self) -> NextcloudConfig | None:
        """Reload the latest decrypted plugin config from SettingsStore."""
        if self._explicit_config is not None:
            self._config = self._explicit_config
            return self._config
        if self._settings_store is None:
            return self._config
        try:
            record = await self._settings_store.get_plugin_raw(
                PLUGIN_ID
            )
        except Exception as exc:
            logger.warning(
                "Nextcloud 配置读取失败：%s",
                type(exc).__name__,
            )
            return self._config
        if not isinstance(record, Mapping):
            self._config = None
            return None
        raw_config = record.get("config")
        if not isinstance(raw_config, Mapping):
            raw_config = {}
        try:
            decrypted = decrypt_sensitive_config(
                raw_config,
                self._settings_store.cipher,
            )
        except Exception as exc:
            logger.warning(
                "Nextcloud 配置解密失败：%s",
                type(exc).__name__,
            )
            self._config = None
            return None
        self._config = NextcloudConfig.from_mapping(
            decrypted,
            enabled=bool(record.get("enabled")),
        )
        return self._config

    async def _ensure_config(self) -> NextcloudConfig:
        config = await self.refresh_config()
        if config is None or not config.configured:
            raise NextcloudError(
                "Nextcloud 插件尚未配置：请填写 Base URL、账号与应用密码。"
            )
        return config

    def _create_caldav_client(self, config: NextcloudConfig) -> Any:
        if not config.verify_ssl:
            _silence_insecure_warnings()
        try:
            return self._caldav_client_factory(
                url=config.caldav_url,
                username=config.username,
                password=config.app_password,
                timeout=NETWORK_TIMEOUT_SECONDS,
                ssl_verify_cert=config.verify_ssl,
            )
        except NextcloudError:
            raise
        except Exception as exc:
            logger.warning(
                "Nextcloud CalDAV 客户端初始化失败：%s",
                type(exc).__name__,
            )
            raise NextcloudError(
                "Nextcloud CalDAV 客户端初始化失败："
                + _describe_connection_error(exc, config)
            ) from None

    def _create_webdav_client(self, config: NextcloudConfig) -> Any:
        if not config.verify_ssl:
            _silence_insecure_warnings()
        try:
            return self._webdav_client_factory(
                base_url=config.webdav_url,
                auth=(config.username, config.app_password),
                timeout=NETWORK_TIMEOUT_SECONDS,
                retry=False,
                verify=config.verify_ssl,
            )
        except NextcloudError:
            raise
        except Exception as exc:
            logger.warning(
                "Nextcloud WebDAV 客户端初始化失败：%s",
                type(exc).__name__,
            )
            raise NextcloudError(
                "Nextcloud WebDAV 客户端初始化失败："
                + _describe_connection_error(exc, config)
            ) from None

    def _open_calendars_sync(
        self,
        config: NextcloudConfig,
    ) -> tuple[Any, list[Any]]:
        client = self._create_caldav_client(config)
        try:
            principal = client.principal()
            calendars = list(principal.calendars())
        except NextcloudError:
            _close_client_sync(client)
            raise
        except Exception as exc:
            _close_client_sync(client)
            logger.warning(
                "Nextcloud CalDAV 连接失败：%s",
                type(exc).__name__,
            )
            raise NextcloudError(
                "无法连接 Nextcloud CalDAV："
                + _describe_connection_error(exc, config)
            ) from None
        return client, calendars

    # ------------------------------------------------------------------
    # CalDAV sync operations (always called through asyncio.to_thread)
    # ------------------------------------------------------------------
    def _probe_caldav_sync(self, config: NextcloudConfig) -> int:
        client, calendars = self._open_calendars_sync(config)
        try:
            return len(calendars)
        finally:
            _close_client_sync(client)

    def _calendar_list_events_sync(
        self,
        config: NextcloudConfig,
        start: datetime,
        end: datetime,
        calendar_name: str | None,
    ) -> tuple[str, list[dict[str, Any]]]:
        client, calendars = self._open_calendars_sync(config)
        try:
            calendar_obj = _select_calendar(
                calendars,
                calendar_name or config.default_calendar,
            )
            calendar_label = _calendar_display_name(calendar_obj)
            try:
                resources = list(
                    calendar_obj.date_search(start=start, end=end)
                )
            except Exception as exc:
                logger.warning(
                    "Nextcloud 日程读取失败：%s",
                    type(exc).__name__,
                )
                raise NextcloudError(
                    "读取 Nextcloud 日程失败，请检查连接与日历名称。"
                ) from None
            events: list[dict[str, Any]] = []
            for resource in resources:
                component = _extract_component(resource)
                if component is None:
                    continue
                record = _event_record(
                    component,
                    calendar_label,
                    self._default_tz,
                )
                if record is not None:
                    events.append(record)
            events.sort(key=lambda item: item.get("start_iso") or "")
            return calendar_label, events
        finally:
            _close_client_sync(client)

    def _calendar_create_event_sync(
        self,
        config: NextcloudConfig,
        calendar_name: str | None,
        ics: str,
    ) -> str:
        client, calendars = self._open_calendars_sync(config)
        try:
            calendar_obj = _select_calendar(
                calendars,
                calendar_name or config.default_calendar,
            )
            calendar_label = _calendar_display_name(calendar_obj)
            try:
                calendar_obj.add_event(ics)
            except Exception as exc:
                logger.warning(
                    "Nextcloud 日程创建失败：%s",
                    type(exc).__name__,
                )
                raise NextcloudError(
                    "创建 Nextcloud 日程失败，请检查日历权限与名称。"
                ) from None
            return calendar_label
        finally:
            _close_client_sync(client)

    def _calendar_delete_event_sync(
        self,
        config: NextcloudConfig,
        calendar_name: str | None,
        event_uid: str,
    ) -> str:
        client, calendars = self._open_calendars_sync(config)
        try:
            calendar_obj = _select_calendar(
                calendars,
                calendar_name or config.default_calendar,
            )
            calendar_label = _calendar_display_name(calendar_obj)
            getter = getattr(
                calendar_obj,
                "get_event_by_uid",
                None,
            )
            if not callable(getter):
                getter = getattr(
                    calendar_obj,
                    "event_by_uid",
                    None,
                )
            try:
                if not callable(getter):
                    raise NextcloudError(
                        "当前日历客户端不支持按 UID 删除日程。"
                    )
                resource = getter(event_uid)
                if resource is None:
                    raise NextcloudError(
                        "未找到要删除的 Nextcloud 日程。"
                    )
                resource.delete()
            except NextcloudError as exc:
                if str(exc).startswith("未找到"):
                    raise
                raise NextcloudError(
                    "删除 Nextcloud 日程失败，请检查日历权限。"
                ) from None
            except Exception as exc:
                logger.warning(
                    "Nextcloud 日程删除失败：%s",
                    type(exc).__name__,
                )
                raise NextcloudError(
                    "删除 Nextcloud 日程失败，或该日程已不存在。"
                ) from None
            return calendar_label
        finally:
            _close_client_sync(client)

    def _tasks_list_todos_sync(
        self,
        config: NextcloudConfig,
        status_filter: str,
        calendar_name: str | None,
    ) -> tuple[str, list[dict[str, Any]]]:
        client, calendars = self._open_calendars_sync(config)
        try:
            calendar_obj = _select_calendar(
                calendars,
                calendar_name or config.default_calendar,
            )
            calendar_label = _calendar_display_name(calendar_obj)
            try:
                resources = list(calendar_obj.todos())
            except Exception as exc:
                logger.warning(
                    "Nextcloud 待办读取失败：%s",
                    type(exc).__name__,
                )
                raise NextcloudError(
                    "读取 Nextcloud 待办失败，请检查连接与日历名称。"
                ) from None
            todos: list[dict[str, Any]] = []
            for resource in resources:
                component = _extract_component(resource)
                if component is None:
                    continue
                record = _todo_record(
                    component,
                    calendar_label,
                    self._default_tz,
                )
                completed = record["status"] in {
                    "COMPLETED",
                    "CANCELLED",
                }
                if status_filter == "open" and completed:
                    continue
                if status_filter == "completed" and not completed:
                    continue
                todos.append(record)
            todos.sort(
                key=lambda item: (
                    item.get("due_iso") or "",
                    item.get("uid") or "",
                )
            )
            return calendar_label, todos
        finally:
            _close_client_sync(client)

    def _tasks_add_todo_sync(
        self,
        config: NextcloudConfig,
        calendar_name: str | None,
        ics: str,
    ) -> str:
        client, calendars = self._open_calendars_sync(config)
        try:
            calendar_obj = _select_calendar(
                calendars,
                calendar_name or config.default_calendar,
            )
            calendar_label = _calendar_display_name(calendar_obj)
            try:
                calendar_obj.add_todo(ics)
            except Exception as exc:
                logger.warning(
                    "Nextcloud 待办创建失败：%s",
                    type(exc).__name__,
                )
                raise NextcloudError(
                    "创建 Nextcloud 待办失败，请检查日历权限与名称。"
                ) from None
            return calendar_label
        finally:
            _close_client_sync(client)

    # ------------------------------------------------------------------
    # WebDAV sync operations (always called through asyncio.to_thread)
    # ------------------------------------------------------------------
    def _walk_note_files_sync(
        self,
        client: Any,
        root: str,
    ) -> list[str]:
        pending: list[str] = [root] if root else [""]
        seen: set[str] = set()
        files: list[str] = []
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            listing_path = current or "/"
            entries = client.ls(listing_path, detail=True)
            for entry in entries:
                if not isinstance(entry, Mapping):
                    continue
                name = entry.get("name")
                if not isinstance(name, str) or not name:
                    continue
                full_path = name.strip("/")
                if not full_path:
                    continue
                entry_type = str(
                    entry.get("type")
                    or entry.get("resource_type")
                    or ""
                ).lower()
                if entry_type in {"directory", "collection"}:
                    pending.append(full_path)
                    continue
                if entry_type and entry_type not in {
                    "file",
                    "resource",
                }:
                    continue
                if not full_path.casefold().endswith(
                    (".md", ".txt")
                ):
                    continue
                size = entry.get("size")
                if isinstance(size, int) and size > MAX_NOTE_FILE_BYTES:
                    continue
                files.append(full_path)
        return sorted(set(files), key=str.casefold)

    @staticmethod
    def _read_note_sync(client: Any, path: str) -> str:
        with client.open(path, "r", encoding="utf-8") as handle:
            return str(handle.read())

    def _search_notes_sync(
        self,
        config: NextcloudConfig,
        query: str,
    ) -> list[dict[str, Any]]:
        client = self._create_webdav_client(config)
        try:
            root = _normalise_notes_dir(config.notes_dir)
            if root and not client.exists(root):
                return []
            files = self._walk_note_files_sync(client, root)
            matches: list[dict[str, Any]] = []
            needle = query.casefold()
            for path in files:
                try:
                    text = self._read_note_sync(client, path)
                except Exception as exc:
                    logger.debug(
                        "Nextcloud 笔记读取跳过：%s",
                        type(exc).__name__,
                    )
                    continue
                score = text.casefold().count(needle)
                if score <= 0:
                    continue
                matches.append(
                    {
                        "path": path,
                        "name": path.rsplit("/", 1)[-1],
                        "score": score,
                        "snippet": _snippet(text, query),
                    }
                )
            matches.sort(
                key=lambda item: (
                    -int(item["score"]),
                    str(item["path"]),
                )
            )
            return matches[:MAX_NOTE_SEARCH_RESULTS]
        except NextcloudError:
            raise
        except Exception as exc:
            logger.warning(
                "Nextcloud WebDAV 笔记检索失败：%s",
                type(exc).__name__,
            )
            raise NextcloudError(
                "检索 Nextcloud 笔记失败，请检查 WebDAV 连接与权限。"
            ) from None
        finally:
            _close_client_sync(client)

    @staticmethod
    def _ensure_collection_sync(client: Any, path: str) -> None:
        current = ""
        for segment in [part for part in path.split("/") if part]:
            current = f"{current}/{segment}" if current else segment
            if not client.exists(current):
                client.mkdir(current)

    def _append_note_sync(
        self,
        config: NextcloudConfig,
        filename: str,
        content: str,
    ) -> dict[str, Any]:
        client = self._create_webdav_client(config)
        try:
            root = _normalise_notes_dir(config.notes_dir)
            if root:
                self._ensure_collection_sync(client, root)
            path = _join_notes_path(config.notes_dir, filename)
            existed = bool(client.exists(path))
            existing = (
                self._read_note_sync(client, path) if existed else ""
            )
            if (
                existing
                and not existing.endswith("\n")
                and not content.startswith("\n")
            ):
                updated = f"{existing}\n{content}"
            else:
                updated = f"{existing}{content}"
            buffer = io.BytesIO(updated.encode("utf-8"))
            client.upload_fileobj(buffer, path, overwrite=True)
            return {
                "path": path,
                "created": not existed,
                "bytes": len(updated.encode("utf-8")),
            }
        except NextcloudError:
            raise
        except Exception as exc:
            logger.warning(
                "Nextcloud WebDAV 笔记追加失败：%s",
                type(exc).__name__,
            )
            raise NextcloudError(
                "追加 Nextcloud 笔记失败，请检查 WebDAV 连接与权限。"
            ) from None
        finally:
            _close_client_sync(client)

    # ------------------------------------------------------------------
    # Public async tool implementations
    # ------------------------------------------------------------------
    async def calendar_list_events(
        self,
        start_iso: str,
        end_iso: str,
        calendar_name: str | None = None,
    ) -> dict[str, Any]:
        config = await self._ensure_config()
        start = _parse_iso_datetime(
            start_iso,
            self._default_tz,
            "开始时间",
        )
        end = _parse_iso_datetime(
            end_iso,
            self._default_tz,
            "结束时间",
        )
        _validate_range(start, end)
        calendar_label, events = await asyncio.to_thread(
            self._calendar_list_events_sync,
            config,
            start,
            end,
            _optional_text(calendar_name),
        )
        return {
            "status": "ok",
            "calendar": calendar_label,
            "start_iso": start.isoformat(),
            "end_iso": end.isoformat(),
            "count": len(events),
            "events": events,
        }

    async def calendar_create_event(
        self,
        title: str,
        start_iso: str,
        end_iso: str,
        location: str | None = None,
        description: str | None = None,
        calendar_name: str | None = None,
    ) -> dict[str, Any]:
        config = await self._ensure_config()
        clean_title = title.strip() if isinstance(title, str) else ""
        if not clean_title:
            raise NextcloudError("日程标题不能为空。")
        start = _parse_iso_datetime(
            start_iso,
            self._default_tz,
            "开始时间",
        )
        end = _parse_iso_datetime(
            end_iso,
            self._default_tz,
            "结束时间",
        )
        _validate_range(start, end)
        start = _normalise_for_ics(start, self._default_tz)
        end = _normalise_for_ics(end, self._default_tz)
        event_uid = str(uuid.uuid4())
        ics = _build_event_ics(
            uid=event_uid,
            title=clean_title,
            start=start,
            end=end,
            location=_optional_text(location),
            description=_optional_text(description),
        )
        calendar_label = await asyncio.to_thread(
            self._calendar_create_event_sync,
            config,
            _optional_text(calendar_name),
            ics,
        )
        return {
            "status": "ok",
            "uid": event_uid,
            "title": clean_title,
            "start_iso": start.isoformat(),
            "end_iso": end.isoformat(),
            "location": _optional_text(location),
            "calendar": calendar_label,
        }

    async def calendar_delete_event(
        self,
        event_uid: str,
        calendar_name: str | None = None,
    ) -> dict[str, Any]:
        config = await self._ensure_config()
        clean_uid = (
            event_uid.strip() if isinstance(event_uid, str) else ""
        )
        if not clean_uid:
            raise NextcloudError("event_uid 不能为空。")
        calendar_label = await asyncio.to_thread(
            self._calendar_delete_event_sync,
            config,
            _optional_text(calendar_name),
            clean_uid,
        )
        return {
            "status": "ok",
            "deleted": True,
            "event_uid": clean_uid,
            "calendar": calendar_label,
        }

    async def tasks_list_todos(
        self,
        status: str = "open",
        calendar_name: str | None = None,
    ) -> dict[str, Any]:
        config = await self._ensure_config()
        normalized_status = (
            status.strip().lower() if isinstance(status, str) else "open"
        )
        if normalized_status not in {
            "open",
            "completed",
            "all",
        }:
            raise NextcloudError(
                "status 只支持 open、completed 或 all。"
            )
        calendar_label, todos = await asyncio.to_thread(
            self._tasks_list_todos_sync,
            config,
            normalized_status,
            _optional_text(calendar_name),
        )
        return {
            "status": "ok",
            "calendar": calendar_label,
            "filter": normalized_status,
            "count": len(todos),
            "todos": todos,
        }

    async def tasks_add_todo(
        self,
        title: str,
        due_iso: str | None = None,
        calendar_name: str | None = None,
    ) -> dict[str, Any]:
        config = await self._ensure_config()
        clean_title = title.strip() if isinstance(title, str) else ""
        if not clean_title:
            raise NextcloudError("待办标题不能为空。")
        due: datetime | None = None
        if _optional_text(due_iso) is not None:
            due = _parse_iso_datetime(
                str(due_iso),
                self._default_tz,
                "截止时间",
            )
            due = _normalise_for_ics(due, self._default_tz)
        todo_uid = str(uuid.uuid4())
        ics = _build_todo_ics(
            uid=todo_uid,
            title=clean_title,
            due=due,
            description=None,
        )
        calendar_label = await asyncio.to_thread(
            self._tasks_add_todo_sync,
            config,
            _optional_text(calendar_name),
            ics,
        )
        return {
            "status": "ok",
            "uid": todo_uid,
            "title": clean_title,
            "due_iso": due.isoformat() if due else None,
            "calendar": calendar_label,
        }

    async def files_search_or_append_note(
        self,
        action: str,
        query_or_content: str,
        filename: str | None = None,
    ) -> dict[str, Any]:
        config = await self._ensure_config()
        normalized_action = (
            action.strip().lower()
            if isinstance(action, str)
            else ""
        )
        if normalized_action == "search":
            query = (
                query_or_content.strip()
                if isinstance(query_or_content, str)
                else ""
            )
            if not query:
                raise NextcloudError("搜索关键词不能为空。")
            results = await asyncio.to_thread(
                self._search_notes_sync,
                config,
                query,
            )
            return {
                "status": "ok",
                "action": "search",
                "query": query,
                "count": len(results),
                "results": results,
            }
        if normalized_action == "append":
            content = (
                query_or_content.strip()
                if isinstance(query_or_content, str)
                else ""
            )
            if not content:
                raise NextcloudError("追加内容不能为空。")
            target_name = _optional_text(filename)
            if target_name is None:
                target_name = f"{self._now().date().isoformat()}.md"
            safe_name = _validate_note_filename(target_name)
            result = await asyncio.to_thread(
                self._append_note_sync,
                config,
                safe_name,
                content,
            )
            return {
                "status": "ok",
                "action": "append",
                "filename": safe_name,
                **result,
            }
        raise NextcloudError("action 只支持 search 或 append。")

    # ------------------------------------------------------------------
    # Connectivity test
    # ------------------------------------------------------------------
    async def test_connection(self) -> dict[str, Any]:
        """Probe the CalDAV principal/calendar list without raising."""
        started = time.perf_counter()
        try:
            config = await self.refresh_config()
        except Exception as exc:
            logger.warning(
                "Nextcloud 配置读取失败：%s",
                type(exc).__name__,
            )
            config = None
        if config is None or not config.configured:
            detail = (
                "Nextcloud 尚未配置：请填写 Base URL、账号与应用密码。"
            )
            return {
                "ok": False,
                "latency_ms": None,
                "summary": detail,
                "message": detail,
            }
        try:
            count = await asyncio.to_thread(
                self._probe_caldav_sync,
                config,
            )
        except NextcloudError as exc:
            latency = round(
                (time.perf_counter() - started) * 1000
            )
            detail = _redact_error_text(str(exc), config)
            return {
                "ok": False,
                "latency_ms": latency,
                "summary": detail,
                "message": detail,
            }
        except Exception as exc:
            latency = round(
                (time.perf_counter() - started) * 1000
            )
            logger.warning(
                "Nextcloud 连通测试失败：%s",
                type(exc).__name__,
            )
            detail = (
                "无法连接 Nextcloud："
                + _describe_connection_error(exc, config)
            )
            return {
                "ok": False,
                "latency_ms": latency,
                "summary": detail,
                "message": detail,
            }
        latency = round((time.perf_counter() - started) * 1000)
        detail = f"连接成功，检测到 {count} 个日历"
        return {
            "ok": True,
            "latency_ms": latency,
            "summary": detail,
            "message": detail,
        }

    # ------------------------------------------------------------------
    # Reminder inspection and deduplication
    # ------------------------------------------------------------------
    async def _is_dnd_active(self, now: datetime) -> bool:
        if self._db is None:
            return False
        row = await self._db.fetchone(
            "SELECT value_text FROM proactive_state WHERE key = ?",
            (DND_KEY,),
        )
        if row is None:
            return False
        raw = str(row["value_text"] or "").strip()
        if not raw:
            return False
        try:
            until = datetime.fromisoformat(raw)
        except ValueError:
            return False
        if until.tzinfo is None:
            until = until.replace(tzinfo=self._default_tz)
        return until > now

    async def _dedupe_exists(self, key: str) -> bool:
        if self._db is None:
            return False
        row = await self._db.fetchone(
            "SELECT 1 AS present FROM proactive_state WHERE key = ?",
            (key,),
        )
        return row is not None

    async def _claim_dedupe(self, key: str, now: datetime) -> bool:
        if self._db is None:
            return False
        now_iso = now.isoformat(timespec="seconds")
        cursor = await self._db.execute(
            "INSERT OR IGNORE INTO proactive_state "
            "(key, value_text, updated_at) VALUES (?, ?, ?)",
            (key, now_iso, now_iso),
        )
        try:
            return cursor.rowcount > 0
        finally:
            await cursor.close()

    async def _trigger_reminder(
        self,
        event: Mapping[str, Any],
        now: datetime,
    ) -> None:
        del now
        title = str(event.get("title") or "(无标题日程)")
        start_iso = str(event.get("start_iso") or "")
        location = str(event.get("location") or "")
        event_text = (
            "[SYSTEM_EVENT: 会前提醒] 日程"
            f"「{title}」将在 {REMINDER_LEAD_MINUTES} 分钟内开始"
            f"（{start_iso}）"
        )
        if location:
            event_text += f"，地点：{location}"
        event_text += "。请用简短自然的语气提醒主人，不要复述系统事件原文。"

        orchestrator = self._orchestrator
        if orchestrator is not None:
            handler = getattr(
                orchestrator,
                "handle_user_message",
                None,
            )
            if callable(handler):
                try:
                    await handler(
                        event_text,
                        channel="proactive_alert",
                        session_id="main",
                        stream=True,
                    )
                    return
                except Exception as exc:
                    logger.warning(
                        "Nextcloud 会前提醒触发失败：%s",
                        type(exc).__name__,
                    )
        bus = self._event_bus
        if bus is not None:
            payload = {
                "channel": "proactive_alert",
                "event_uid": event.get("uid"),
                "title": title,
                "start_iso": start_iso,
                "location": location,
                "text": event_text,
            }
            try:
                await bus.publish(
                    "proactive.nextcloud_reminder",
                    payload,
                )
            except Exception as exc:
                logger.warning(
                    "Nextcloud 会前提醒事件发布失败：%s",
                    type(exc).__name__,
                )

    async def _run_due_reminders(self) -> list[dict[str, Any]]:
        config = await self.refresh_config()
        if (
            config is None
            or not config.enabled
            or not config.configured
        ):
            return []
        if self._db is None:
            return []
        now = self._now()
        if await self._is_dnd_active(now):
            return []
        lookahead_end = now + timedelta(
            minutes=REMINDER_LOOKAHEAD_MINUTES
        )
        _, events = await asyncio.to_thread(
            self._calendar_list_events_sync,
            config,
            now,
            lookahead_end,
            None,
        )
        due: list[dict[str, Any]] = []
        for event in events:
            start_iso = event.get("start_iso")
            if not isinstance(start_iso, str) or not start_iso:
                continue
            try:
                start = datetime.fromisoformat(start_iso)
            except ValueError:
                continue
            if start.tzinfo is None:
                start = start.replace(tzinfo=self._default_tz)
            if start < now:
                continue
            if start > now + timedelta(
                minutes=REMINDER_LEAD_MINUTES
            ):
                continue
            due.append(event)
        reminded: list[dict[str, Any]] = []
        for event in due:
            uid = str(event.get("uid") or "")
            start_iso = str(event.get("start_iso") or "")
            if not uid or not start_iso:
                continue
            key = f"{REMINDER_KEY_PREFIX}:{uid}:{start_iso}"
            if await self._dedupe_exists(key):
                continue
            if not await self._claim_dedupe(key, now):
                continue
            await self._trigger_reminder(event, now)
            reminded.append(event)
        return reminded

    async def run_due_reminders(self) -> list[dict[str, Any]]:
        """Inspect upcoming events and fire each 15-minute reminder once."""
        try:
            return await self._run_due_reminders()
        except NextcloudError as exc:
            logger.warning(
                "Nextcloud 会前提醒巡检失败：%s",
                type(exc).__name__,
            )
            return []
        except Exception as exc:
            logger.warning(
                "Nextcloud 会前提醒巡检失败：%s",
                type(exc).__name__,
            )
            return []

    # ------------------------------------------------------------------
    # Registry integration
    # ------------------------------------------------------------------
    def tool_definitions(self) -> list[ToolDefinition]:
        async def list_events(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.calendar_list_events(
                str(arguments["start_iso"]),
                str(arguments["end_iso"]),
                _optional_text(arguments.get("calendar_name")),
            )

        async def create_event(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.calendar_create_event(
                str(arguments["title"]),
                str(arguments["start_iso"]),
                str(arguments["end_iso"]),
                _optional_text(arguments.get("location")),
                _optional_text(arguments.get("description")),
                _optional_text(arguments.get("calendar_name")),
            )

        async def delete_event(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.calendar_delete_event(
                str(arguments["event_uid"]),
                _optional_text(arguments.get("calendar_name")),
            )

        async def list_todos(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.tasks_list_todos(
                str(arguments.get("status") or "open"),
                _optional_text(arguments.get("calendar_name")),
            )

        async def add_todo(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.tasks_add_todo(
                str(arguments["title"]),
                _optional_text(arguments.get("due_iso")),
                _optional_text(arguments.get("calendar_name")),
            )

        async def notes(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.files_search_or_append_note(
                str(arguments["action"]),
                str(arguments["query_or_content"]),
                _optional_text(arguments.get("filename")),
            )

        return [
            ToolDefinition(
                name="calendar_list_events",
                plugin_id=PLUGIN_ID,
                description=(
                    "查询 Nextcloud CalDAV 日历在指定时间区间内的日程。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "start_iso": {
                            "type": "string",
                            "description": "开始时间，ISO 8601 格式。",
                        },
                        "end_iso": {
                            "type": "string",
                            "description": "结束时间，ISO 8601 格式。",
                        },
                        "calendar_name": {
                            "type": "string",
                            "description": (
                                "可选日历名称；省略时使用默认日历。"
                            ),
                        },
                    },
                    "required": ["start_iso", "end_iso"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L1,
                handler=list_events,
                display_label="正在翻看 Nextcloud 日程...",
            ),
            ToolDefinition(
                name="calendar_create_event",
                plugin_id=PLUGIN_ID,
                description=(
                    "在 Nextcloud 日历中创建带时区的标准 VEVENT 日程。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "minLength": 1,
                            "description": "日程标题。",
                        },
                        "start_iso": {
                            "type": "string",
                            "description": "开始时间，ISO 8601 格式。",
                        },
                        "end_iso": {
                            "type": "string",
                            "description": "结束时间，ISO 8601 格式。",
                        },
                        "location": {
                            "type": "string",
                            "description": "可选地点。",
                        },
                        "description": {
                            "type": "string",
                            "description": "可选备注。",
                        },
                        "calendar_name": {
                            "type": "string",
                            "description": (
                                "可选日历名称；省略时使用默认日历。"
                            ),
                        },
                    },
                    "required": [
                        "title",
                        "start_iso",
                        "end_iso",
                    ],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L2,
                handler=create_event,
                display_label="正在创建 Nextcloud 日程...",
            ),
            ToolDefinition(
                name="calendar_delete_event",
                plugin_id=PLUGIN_ID,
                description=(
                    "按 event_uid 删除 Nextcloud 日程。属于 L3 危险操作，"
                    "必须经过用户二次确认。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "event_uid": {
                            "type": "string",
                            "minLength": 1,
                            "description": "要删除日程的 UID。",
                        },
                        "calendar_name": {
                            "type": "string",
                            "description": (
                                "可选日历名称；省略时使用默认日历。"
                            ),
                        },
                    },
                    "required": ["event_uid"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L3,
                handler=delete_event,
                display_label="正在删除 Nextcloud 日程...",
            ),
            ToolDefinition(
                name="tasks_list_todos",
                plugin_id=PLUGIN_ID,
                description=(
                    "读取 Nextcloud CalDAV 中的 VTODO 待办列表。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": [
                                "open",
                                "completed",
                                "all",
                            ],
                            "default": "open",
                            "description": (
                                "筛选状态，默认 open。"
                            ),
                        },
                        "calendar_name": {
                            "type": "string",
                            "description": (
                                "可选日历名称；省略时使用默认日历。"
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L1,
                handler=list_todos,
                display_label="正在翻看 Nextcloud 待办...",
            ),
            ToolDefinition(
                name="tasks_add_todo",
                plugin_id=PLUGIN_ID,
                description=(
                    "在 Nextcloud 日历中创建标准 VTODO 待办。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "title": {
                            "type": "string",
                            "minLength": 1,
                            "description": "待办标题。",
                        },
                        "due_iso": {
                            "type": "string",
                            "description": (
                                "可选截止时间，ISO 8601 格式。"
                            ),
                        },
                        "calendar_name": {
                            "type": "string",
                            "description": (
                                "可选日历名称；省略时使用默认日历。"
                            ),
                        },
                    },
                    "required": ["title"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L2,
                handler=add_todo,
                display_label="正在创建 Nextcloud 待办...",
            ),
            ToolDefinition(
                name="files_search_or_append_note",
                plugin_id=PLUGIN_ID,
                description=(
                    "在 Nextcloud WebDAV 笔记目录中检索文本笔记，或向指定"
                    "文件 / 当日 YYYY-MM-DD.md 追加内容。"
                ),
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": ["search", "append"],
                            "description": (
                                "search=检索笔记；append=追加内容。"
                            ),
                        },
                        "query_or_content": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "search 时为关键词；append 时为要追加的内容。"
                            ),
                        },
                        "filename": {
                            "type": "string",
                            "description": (
                                "append 时的可选文件名，省略则使用"
                                " YYYY-MM-DD.md。"
                            ),
                        },
                    },
                    "required": ["action", "query_or_content"],
                    "additionalProperties": False,
                },
                default_risk=RiskLevel.L2,
                handler=notes,
                display_label="正在处理 Nextcloud 笔记...",
            ),
        ]

    def register(
        self,
        registry: ToolRegistry,
        *,
        enabled: bool = True,
    ) -> list[ToolDefinition]:
        definitions = self.tool_definitions()
        for definition in definitions:
            registry.register(definition, enabled=enabled)
        return definitions


def register_nextcloud_plugin(
    registry: ToolRegistry,
    **kwargs: Any,
) -> NextcloudPlugin:
    """Create and register the Nextcloud plugin."""
    plugin = NextcloudPlugin(**kwargs)
    plugin.register(registry)
    return plugin
