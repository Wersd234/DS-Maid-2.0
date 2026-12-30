"""Persisted settings and plugin configuration store.

The store wraps the ``app_settings`` and ``plugin_configs`` tables from
``docs/02_BACKEND_SPEC.md`` section 1.  It owns all of the following rules:

* defaults are merged with persisted values on every read (``.env`` values feed
  the LLM/EZVIZ/audio defaults, and ``vision_model`` defaults to
  ``"follow_active"``);
* sensitive fields (``api_key``, ``verification_code``, ``app_password``,
  ``bot_token`` and the other names in ``app.core.crypto.SENSITIVE_FIELDS``)
  are stored as ``{"__enc__": "<fernet token>"}`` envelopes;
* API-facing reads replace secrets with ``{"configured": bool, "masked": ...}``;
* updates that send ``null``, an empty string, the existing mask or a
  ``{configured, masked}`` object preserve the stored ciphertext unchanged.

No method logs plaintext credentials.  Validation errors are raised as
:class:`SettingsValidationError` without echoing secret values.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
)

from app.config import Settings
from app.core.crypto import (
    CredentialCipher,
    CryptoConfigError,
    CryptoError,
    decrypt_sensitive_config,
    mask_sensitive_config,
    merge_config_preserving_secrets,
)
from app.core.database import Database

logger = logging.getLogger(__name__)

SETTINGS_SECTIONS: Final[tuple[str, ...]] = (
    "llm",
    "display_eco",
    "persona",
    "ezviz",
    "audio",
    "vision",
)

BUILTIN_PLUGIN_IDS: Final[tuple[str, ...]] = (
    "harness",
    "nextcloud",
    "discord",
)

RISK_LEVELS: Final[frozenset[str]] = frozenset({"L1", "L2", "L3"})
DEFAULT_VISION_MODEL: Final[str] = "follow_active"
MCP_PLUGIN_PREFIX: Final[str] = "mcp:"
_AUDIO_STT_ALIASES: Final[dict[str, str]] = {
    "sensevoice": "sensevoice_onnx",
    "sensevoice-small": "sensevoice_onnx",
    "sensevoice_onnx": "sensevoice_onnx",
    "faster-whisper": "faster_whisper",
    "faster_whisper": "faster_whisper",
    "whisper": "faster_whisper",
    "openai_whisper": "openai_whisper_api",
    "openai_whisper_api": "openai_whisper_api",
    "whisper_api": "openai_whisper_api",
    "http": "openai_whisper_api",
}
_DEFAULT_WAKE_WORDS: Final[tuple[str, ...]] = (
    "大肥鱼",
    "小鲸鱼",
    "deepseek",
    "ds",
    "深汐",
)
_LEGACY_WAKE_WORDS: Final[list[str]] = [
    "大肥鱼",
    "DS",
    "DeepSeek",
]

BUILTIN_PLUGIN_META: Final[dict[str, dict[str, Any]]] = {
    "harness": {
        "label": "服务器 Harness",
        "description": "只读服务器硬件探针（psutil / sysfs / 只读 Docker 代理）。",
        "enabled": True,
    },
    "nextcloud": {
        "label": "Nextcloud",
        "description": "日程、待办与笔记插件（凭据加密存储）。",
        "enabled": False,
    },
    "discord": {
        "label": "Discord Bot",
        "description": "Discord 消息通道插件（Bot Token 加密存储）。",
        "enabled": False,
    },
}


class SettingsStoreError(RuntimeError):
    """Base exception for settings persistence failures."""


class SettingsValidationError(SettingsStoreError, ValueError):
    """Raised when a settings/plugin payload is invalid."""


class PluginNotFoundError(SettingsStoreError, KeyError):
    """Raised when a plugin id is not a built-in or registered MCP server."""


class PluginConflictError(SettingsStoreError):
    """Raised when an MCP server id is already registered."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LlmSection(_StrictModel):
    base_url: str
    api_key: Any = None
    chat_model: str
    vision_model: str = DEFAULT_VISION_MODEL
    temperature: float = Field(ge=0.0, le=2.0)
    max_context_messages: int = Field(ge=1, le=200)


class DisplayEcoSection(_StrictModel):
    render_mode: Literal["live2d", "minimal"] = "live2d"
    active_vrm_file: str | None = None
    active_room_glb: str | None = None
    active_live2d_model: str | None = None
    live2d_bg_type: str
    live2d_bg_day: str | None = None
    live2d_bg_night: str | None = None
    live2d_bg_video_day: str | None = None
    live2d_bg_video_night: str | None = None
    live2d_bg_fx_enabled: bool = True
    live2d_bg_parallax: bool = True
    target_fps: int = Field(ge=1, le=240)
    eco_auto_enabled: bool = True
    eco_hidden_delay_sec: int = Field(ge=0)
    eco_idle_timeout_min: int = Field(ge=0)
    eco_away_timeout_min: int = Field(ge=0)

    @field_validator("render_mode", mode="before")
    @classmethod
    def _normalize_render_mode(cls, value: Any) -> Any:
        if value == "vrm":
            return "live2d"
        return value


class PersonaSection(_StrictModel):
    active_card_file: str = Field(min_length=1)
    user_title: str = Field(min_length=1)


class EzvizSection(_StrictModel):
    enabled: bool
    ip: str
    port: int = Field(ge=1, le=65535)
    username: str
    verification_code: Any = None
    stream_path: str


class AudioSection(_StrictModel):
    wake_words: list[str]
    wake_sensitivity: float = Field(ge=0.0, le=1.0)
    stt_provider: str
    tts_enabled: bool
    tts_provider: str
    tts_base_url: str
    jingjing_default_ref: str
    jingjing_cfg_scale: float = Field(gt=0.0, lt=4.0)
    tts_fallback_edge: bool
    tts_voice_id: str
    echo_gate_ms: int = Field(ge=0)
    enabled: bool = False
    stt_backend: str = "sensevoice_onnx"
    stt_model_dir: str = "/app/data/models/audio"
    stt_api_url: str = ""
    vad_silence_ms: int = Field(default=800, ge=100, le=5000)
    vad_speech_min_ms: int = Field(default=300, ge=0, le=2000)
    followup_window_sec: float = Field(
        default=10.0,
        gt=0.0,
        le=120.0,
    )
    echo_tail_ms: int = Field(default=500, ge=0, le=5000)
    max_segment_sec: float = Field(default=15.0, gt=0.0, le=60.0)
    vad_backend: str = "auto"
    tts_fallback_provider: str = "edge_tts"
    edge_tts_voice: str = "zh-CN-XiaoyiNeural"
    edge_tts_speed: float = Field(default=1.05, gt=0.0, le=3.0)
    edge_tts_pitch: str = "+2Hz"
    ezviz_speaker_enabled: bool = False


class VisionSection(_StrictModel):
    enabled: bool
    sample_interval_sec: float = Field(gt=0.0)
    sit_remind_minutes: int = Field(ge=0)
    cooldown_minutes: int = Field(ge=0)
    privacy_quiet_start: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    privacy_quiet_end: str = Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    detector_model: str = ""


SECTION_MODELS: Final[dict[str, type[BaseModel]]] = {
    "llm": LlmSection,
    "display_eco": DisplayEcoSection,
    "persona": PersonaSection,
    "ezviz": EzvizSection,
    "audio": AudioSection,
    "vision": VisionSection,
}


def _format_validation_error(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error.get("loc", ()))
        message = str(error.get("msg", "invalid value"))
        parts.append(f"{location}: {message}" if location else message)
    return "; ".join(parts)


def _parse_json_mapping(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        logger.warning("Ignoring malformed settings JSON payload")
        return {}
    if not isinstance(value, dict):
        logger.warning("Ignoring non-object settings JSON payload")
        return {}
    return value


class SettingsStore:
    """SQLite-backed settings/plugin store with encrypted credentials."""

    def __init__(
        self,
        db: Database,
        cipher: CredentialCipher,
        settings: Settings,
    ) -> None:
        self.db = db
        self.cipher = cipher
        self.settings = settings
        try:
            self._tzinfo: ZoneInfo | None = (
                ZoneInfo(settings.tz) if settings.tz else None
            )
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Unknown settings timezone %r; falling back to local time",
                settings.tz,
            )
            self._tzinfo = None

    # ------------------------------------------------------------------
    # Time helpers
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        if self._tzinfo is not None:
            return datetime.now(self._tzinfo)
        return datetime.now().astimezone()

    def _iso_now(self) -> str:
        return self._now().isoformat(timespec="seconds")

    # ------------------------------------------------------------------
    # Section defaults and validation
    # ------------------------------------------------------------------
    @staticmethod
    def _require_section(section: str) -> str:
        if not isinstance(section, str) or section not in SETTINGS_SECTIONS:
            raise SettingsValidationError(
                f"unknown settings section {section!r}; expected one of "
                f"{list(SETTINGS_SECTIONS)!r}"
            )
        return section

    def _default_sections(self) -> dict[str, dict[str, Any]]:
        settings = self.settings
        ezviz_code = settings.ezviz_verification_code.get_secret_value().strip()
        if not ezviz_code or ezviz_code.upper() == "YOUR_6_CHAR_CODE":
            ezviz_code = None

        llm = LlmSection(
            base_url=settings.default_llm_base_url,
            api_key=settings.default_llm_api_key.get_secret_value(),
            chat_model=settings.default_llm_model,
            vision_model=DEFAULT_VISION_MODEL,
            temperature=settings.llm_temperature,
            max_context_messages=settings.max_context_messages,
        )
        display_eco = DisplayEcoSection(
            render_mode="live2d",
            active_vrm_file="deepseek_maid.vrm",
            active_room_glb=None,
            active_live2d_model=None,
            live2d_bg_type="image_fx",
            live2d_bg_day="room_concept.png",
            live2d_bg_night=None,
            live2d_bg_video_day=None,
            live2d_bg_video_night=None,
            live2d_bg_fx_enabled=True,
            live2d_bg_parallax=True,
            target_fps=30,
            eco_auto_enabled=True,
            eco_hidden_delay_sec=5,
            eco_idle_timeout_min=5,
            eco_away_timeout_min=3,
        )
        persona = PersonaSection(
            active_card_file="deepseek_maid.yaml",
            user_title="主人",
        )
        ezviz = EzvizSection(
            enabled=settings.ezviz_enabled,
            ip=settings.ezviz_ip or "192.168.1.100",
            port=554,
            username=settings.ezviz_user,
            verification_code=ezviz_code,
            stream_path="/h264/ch1/main/av_stream",
        )
        audio = AudioSection(
            wake_words=list(_DEFAULT_WAKE_WORDS),
            wake_sensitivity=0.6,
            stt_provider="sensevoice",
            tts_enabled=True,
            tts_provider="jingjing_breeze",
            tts_base_url=settings.jingjing_tts_base_url,
            jingjing_default_ref=settings.jingjing_tts_default_ref,
            jingjing_cfg_scale=settings.jingjing_tts_cfg_scale,
            tts_fallback_edge=True,
            tts_voice_id="zh-CN-XiaoxiaoNeural",
            echo_gate_ms=500,
            enabled=settings.enable_audio_wake,
            stt_backend="sensevoice_onnx",
            stt_model_dir="/app/data/models/audio",
            stt_api_url="",
            vad_silence_ms=800,
            vad_speech_min_ms=300,
            followup_window_sec=10.0,
            echo_tail_ms=500,
            max_segment_sec=15.0,
            vad_backend="auto",
            tts_fallback_provider="edge_tts",
            edge_tts_voice="zh-CN-XiaoyiNeural",
            edge_tts_speed=1.05,
            edge_tts_pitch="+2Hz",
            ezviz_speaker_enabled=False,
        )
        vision = VisionSection(
            enabled=settings.enable_vision,
            sample_interval_sec=settings.vision_sample_interval_sec,
            sit_remind_minutes=settings.vision_sedentary_threshold_min,
            cooldown_minutes=60,
            privacy_quiet_start="23:30",
            privacy_quiet_end="07:30",
            detector_model=settings.vision_detector_model,
        )
        return {
            "llm": llm.model_dump(mode="json"),
            "display_eco": display_eco.model_dump(mode="json"),
            "persona": persona.model_dump(mode="json"),
            "ezviz": ezviz.model_dump(mode="json"),
            "audio": audio.model_dump(mode="json"),
            "vision": vision.model_dump(mode="json"),
        }

    @staticmethod
    def _plugin_config_defaults(plugin_id: str) -> dict[str, Any]:
        if plugin_id == "nextcloud":
            return {
                "base_url": "",
                "username": "",
                "app_password": None,
                "default_calendar": "primary",
                "notes_dir": "/Notes",
                "verify_ssl": True,
            }
        if plugin_id == "discord":
            return {
                "bot_token": None,
                "allowed_user_ids": [],
                "default_channel_id": None,
                "contact_aliases": {},
            }
        return {}

    # ------------------------------------------------------------------
    # Settings sections
    # ------------------------------------------------------------------
    async def _read_section_row(self, section: str) -> dict[str, Any]:
        row = await self.db.fetchone(
            "SELECT config_json FROM app_settings WHERE section = ?",
            (section,),
        )
        if row is None:
            return {}
        return _parse_json_mapping(row["config_json"])

    async def get_section_raw(self, section: str) -> dict[str, Any]:
        """Return the effective section with secrets still encrypted."""
        section = self._require_section(section)
        defaults = self._default_sections()[section]
        stored = await self._read_section_row(section)
        try:
            merged = merge_config_preserving_secrets(
                defaults,
                stored,
                self.cipher,
            )
        except CryptoConfigError as exc:
            raise SettingsValidationError(str(exc)) from exc
        except CryptoError as exc:
            raise SettingsStoreError(str(exc)) from exc
        if section == "audio" and isinstance(stored, Mapping):
            if (
                "stt_backend" not in stored
                and stored.get("wake_words")
                in (None, _LEGACY_WAKE_WORDS)
            ):
                merged["wake_words"] = list(_DEFAULT_WAKE_WORDS)
            if "stt_backend" not in stored and "stt_provider" in stored:
                provider = str(stored.get("stt_provider") or "")
                merged["stt_backend"] = _AUDIO_STT_ALIASES.get(
                    provider.strip().lower(),
                    provider.strip(),
                )
            if "echo_tail_ms" not in stored and "echo_gate_ms" in stored:
                merged["echo_tail_ms"] = stored.get("echo_gate_ms")
            if (
                "tts_fallback_provider" not in stored
                and "tts_fallback_edge" in stored
            ):
                merged["tts_fallback_provider"] = (
                    "edge_tts"
                    if bool(stored.get("tts_fallback_edge"))
                    else "silent"
                )
            if "edge_tts_voice" not in stored and "tts_voice_id" in stored:
                merged["edge_tts_voice"] = stored.get("tts_voice_id")
        return merged

    async def get_section(
        self,
        section: str,
        *,
        masked: bool = True,
    ) -> dict[str, Any]:
        """Return one section for API (masked) or internal (plaintext) use."""
        raw = await self.get_section_raw(section)
        try:
            if masked:
                return mask_sensitive_config(raw, self.cipher)
            return decrypt_sensitive_config(raw, self.cipher)
        except CryptoConfigError as exc:
            raise SettingsStoreError(str(exc)) from exc
        except CryptoError as exc:
            raise SettingsStoreError(str(exc)) from exc

    async def get_all_masked(self) -> dict[str, dict[str, Any]]:
        """Return all six sections with secrets masked."""
        result: dict[str, dict[str, Any]] = {}
        for section in SETTINGS_SECTIONS:
            result[section] = await self.get_section(section, masked=True)
        return result

    async def update_section(
        self,
        section: str,
        incoming: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Merge a partial update, validate it and persist encrypted JSON."""
        section = self._require_section(section)
        if not isinstance(incoming, Mapping):
            raise SettingsValidationError("settings payload must be an object")
        incoming_dict = dict(incoming)
        if section == "audio":
            # The existing frontend edits stt_provider / echo_gate_ms while
            # T13's canonical fields are stt_backend / echo_tail_ms.  Mirror
            # legacy edits only when the caller did not send the new field.
            if "stt_provider" in incoming_dict and "stt_backend" not in incoming_dict:
                provider = str(incoming_dict.get("stt_provider") or "")
                incoming_dict["stt_backend"] = _AUDIO_STT_ALIASES.get(
                    provider.strip().lower(),
                    provider.strip(),
                )
            if "echo_gate_ms" in incoming_dict and "echo_tail_ms" not in incoming_dict:
                incoming_dict["echo_tail_ms"] = incoming_dict["echo_gate_ms"]
            if (
                "tts_fallback_edge" in incoming_dict
                and "tts_fallback_provider" not in incoming_dict
            ):
                incoming_dict["tts_fallback_provider"] = (
                    "edge_tts"
                    if bool(incoming_dict.get("tts_fallback_edge"))
                    else "silent"
                )
            if (
                "tts_voice_id" in incoming_dict
                and "edge_tts_voice" not in incoming_dict
            ):
                incoming_dict["edge_tts_voice"] = incoming_dict.get(
                    "tts_voice_id"
                )
        incoming = incoming_dict

        existing = await self.get_section_raw(section)
        try:
            merged = merge_config_preserving_secrets(
                existing,
                incoming,
                self.cipher,
            )
        except CryptoConfigError as exc:
            raise SettingsValidationError(str(exc)) from exc
        except CryptoError as exc:
            raise SettingsStoreError(str(exc)) from exc

        model = SECTION_MODELS[section]
        try:
            validated = model.model_validate(merged)
        except ValidationError as exc:
            raise SettingsValidationError(
                _format_validation_error(exc)
            ) from exc

        config = validated.model_dump(mode="json")
        try:
            config_json = json.dumps(
                config,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as exc:
            raise SettingsValidationError(
                "settings payload is not JSON serialisable"
            ) from exc

        await self.db.execute(
            "INSERT INTO app_settings (section, config_json, updated_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(section) DO UPDATE SET "
            "config_json = excluded.config_json, "
            "updated_at = excluded.updated_at",
            (section, config_json, self._iso_now()),
        )
        try:
            return mask_sensitive_config(config, self.cipher)
        except CryptoConfigError as exc:
            raise SettingsStoreError(str(exc)) from exc
        except CryptoError as exc:
            raise SettingsStoreError(str(exc)) from exc

    async def get_llm_runtime(self) -> dict[str, Any]:
        """Return the LLM section with decrypted credentials."""
        return await self.get_section("llm", masked=False)

    async def get_ezviz_runtime(self) -> dict[str, Any]:
        """Return the EZVIZ section with the decrypted verification code."""
        return await self.get_section("ezviz", masked=False)

    async def get_audio_runtime(self) -> dict[str, Any]:
        """Return the audio section for the CPU wake-word pipeline."""
        return await self.get_section("audio", masked=False)

    async def get_vision_runtime(self) -> dict[str, Any]:
        """Return the vision section for the CPU in-place pipeline."""
        return await self.get_section("vision", masked=False)

    async def get_proactive_runtime(self) -> dict[str, Any]:
        """Return effective proactive care cooldown and alert thresholds."""
        vision = await self.get_section("vision", masked=False)
        cooldown = vision.get("cooldown_minutes")
        return {
            "cooldown_minutes": int(
                cooldown
                if cooldown is not None
                else self.settings.proactive_cooldown_min
            ),
            "return_greeting_min": self.settings.proactive_return_greeting_min,
            "late_night_start": self.settings.proactive_late_night_start,
            "late_night_end": self.settings.proactive_late_night_end,
            "gpu_temp_c": self.settings.proactive_gpu_temp_c,
            "cpu_temp_c": self.settings.proactive_cpu_temp_c,
            "memory_percent": self.settings.proactive_memory_percent,
            "power_watts": self.settings.proactive_power_watts,
        }

    @staticmethod
    def llm_configured(config: Mapping[str, Any]) -> bool:
        """Whether endpoint, model and credential are all present."""
        return bool(
            str(config.get("base_url") or "").strip()
            and str(config.get("chat_model") or "").strip()
            and str(config.get("api_key") or "").strip()
        )

    @staticmethod
    def llm_endpoint_ready(config: Mapping[str, Any]) -> bool:
        """Whether a client can be built (local servers may not need a key)."""
        return bool(
            str(config.get("base_url") or "").strip()
            and str(config.get("chat_model") or "").strip()
        )

    # ------------------------------------------------------------------
    # Plugin configuration
    # ------------------------------------------------------------------
    async def _plugin_rows(self) -> dict[str, dict[str, Any]]:
        rows = await self.db.fetchall(
            "SELECT plugin_id, plugin_type, enabled, risk_overrides, "
            "config_json, updated_at FROM plugin_configs"
        )
        return {row["plugin_id"]: dict(row) for row in rows}

    async def _plugin_row(self, plugin_id: str) -> dict[str, Any] | None:
        row = await self.db.fetchone(
            "SELECT plugin_id, plugin_type, enabled, risk_overrides, "
            "config_json, updated_at FROM plugin_configs WHERE plugin_id = ?",
            (plugin_id,),
        )
        return dict(row) if row is not None else None

    def _record_from_row(
        self,
        plugin_id: str,
        row: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        meta = BUILTIN_PLUGIN_META.get(plugin_id)
        if meta is not None:
            plugin_type = "builtin"
            enabled_default = bool(meta["enabled"])
            label = str(meta["label"])
            description = str(meta["description"])
        else:
            plugin_type = (
                str(row["plugin_type"]) if row is not None else "mcp"
            )
            enabled_default = False
            label = plugin_id
            description = "外部 MCP Server"

        stored_config = (
            _parse_json_mapping(row["config_json"])
            if row is not None
            else {}
        )
        try:
            config = merge_config_preserving_secrets(
                self._plugin_config_defaults(plugin_id),
                stored_config,
                self.cipher,
            )
        except CryptoConfigError as exc:
            raise SettingsValidationError(str(exc)) from exc
        except CryptoError as exc:
            raise SettingsStoreError(str(exc)) from exc

        risk_overrides: dict[str, Any] = {}
        if row is not None:
            parsed = _parse_json_mapping(row["risk_overrides"])
            risk_overrides = dict(parsed)

        return {
            "plugin_id": plugin_id,
            "plugin_type": (
                str(row["plugin_type"]) if row is not None else plugin_type
            ),
            "enabled": (
                bool(row["enabled"])
                if row is not None
                else enabled_default
            ),
            "config": config,
            "risk_overrides": risk_overrides,
            "updated_at": row["updated_at"] if row is not None else None,
            "label": label,
            "description": description,
        }

    async def list_plugin_records(self) -> list[dict[str, Any]]:
        """Return built-in records plus every registered MCP server."""
        rows = await self._plugin_rows()
        records: list[dict[str, Any]] = []
        for plugin_id in BUILTIN_PLUGIN_IDS:
            records.append(
                self._record_from_row(plugin_id, rows.get(plugin_id))
            )
        for plugin_id, row in sorted(rows.items()):
            if plugin_id in BUILTIN_PLUGIN_META:
                continue
            if row["plugin_type"] != "mcp":
                continue
            records.append(self._record_from_row(plugin_id, row))
        return records

    async def get_plugin_raw(self, plugin_id: str) -> dict[str, Any] | None:
        """Return one plugin record with secrets still encrypted."""
        if not isinstance(plugin_id, str) or not plugin_id.strip():
            return None
        normalized = plugin_id.strip()
        row = await self._plugin_row(normalized)
        if normalized in BUILTIN_PLUGIN_META:
            return self._record_from_row(normalized, row)
        if row is not None and row["plugin_type"] == "mcp":
            return self._record_from_row(normalized, row)
        return None

    def _mask_record(self, record: Mapping[str, Any]) -> dict[str, Any]:
        masked = dict(record)
        try:
            masked["config"] = mask_sensitive_config(
                record["config"],
                self.cipher,
            )
        except CryptoConfigError as exc:
            raise SettingsStoreError(str(exc)) from exc
        except CryptoError as exc:
            raise SettingsStoreError(str(exc)) from exc
        return masked

    async def list_plugins_masked(self) -> list[dict[str, Any]]:
        return [self._mask_record(record) for record in await self.list_plugin_records()]

    @staticmethod
    def _normalise_risk_overrides(value: Mapping[str, Any]) -> dict[str, str]:
        if not isinstance(value, Mapping):
            raise SettingsValidationError(
                "risk_overrides must be an object of tool name to risk level"
            )
        result: dict[str, str] = {}
        for tool_name, raw_level in value.items():
            if not isinstance(tool_name, str) or not tool_name.strip():
                raise SettingsValidationError(
                    "risk_overrides tool names must be non-empty strings"
                )
            level = str(raw_level).strip().upper()
            if level not in RISK_LEVELS:
                raise SettingsValidationError(
                    f"invalid risk level {raw_level!r} for tool {tool_name!r}"
                )
            result[tool_name.strip()] = level
        return result

    async def update_plugin(
        self,
        plugin_id: str,
        *,
        enabled: bool | None = None,
        config: Mapping[str, Any] | None = None,
        risk_overrides: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Merge and persist a plugin update, preserving stored secrets."""
        record = await self.get_plugin_raw(plugin_id)
        if record is None:
            raise PluginNotFoundError(plugin_id)
        if config is not None and not isinstance(config, Mapping):
            raise SettingsValidationError("plugin config must be an object")

        incoming_config = {} if config is None else dict(config)
        if plugin_id == "nextcloud" and "verify_ssl" in incoming_config:
            if not isinstance(incoming_config["verify_ssl"], bool):
                raise SettingsValidationError(
                    "nextcloud verify_ssl must be a boolean"
                )
        try:
            merged_config = merge_config_preserving_secrets(
                record["config"],
                incoming_config,
                self.cipher,
            )
        except CryptoConfigError as exc:
            raise SettingsValidationError(str(exc)) from exc
        except CryptoError as exc:
            raise SettingsStoreError(str(exc)) from exc

        if risk_overrides is None:
            merged_risk = dict(record["risk_overrides"])
        else:
            merged_risk = self._normalise_risk_overrides(risk_overrides)

        resolved_enabled = (
            bool(record["enabled"]) if enabled is None else bool(enabled)
        )
        try:
            config_json = json.dumps(
                merged_config,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            risk_json = json.dumps(
                merged_risk,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as exc:
            raise SettingsValidationError(
                "plugin configuration is not JSON serialisable"
            ) from exc

        updated_at = self._iso_now()
        await self.db.execute(
            "INSERT INTO plugin_configs "
            "(plugin_id, plugin_type, enabled, risk_overrides, config_json, "
            "updated_at) VALUES (?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(plugin_id) DO UPDATE SET "
            "enabled = excluded.enabled, "
            "risk_overrides = excluded.risk_overrides, "
            "config_json = excluded.config_json, "
            "updated_at = excluded.updated_at",
            (
                record["plugin_id"],
                record["plugin_type"],
                1 if resolved_enabled else 0,
                risk_json,
                config_json,
                updated_at,
            ),
        )
        persisted = {
            **record,
            "enabled": resolved_enabled,
            "config": merged_config,
            "risk_overrides": merged_risk,
            "updated_at": updated_at,
        }
        return self._mask_record(persisted)

    async def create_mcp_server(
        self,
        plugin_id: str,
        *,
        enabled: bool = True,
        config: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Register a new external MCP server configuration."""
        if not plugin_id.startswith(MCP_PLUGIN_PREFIX) or plugin_id in BUILTIN_PLUGIN_META:
            raise SettingsValidationError(
                "MCP plugin ids must start with 'mcp:'"
            )
        if not isinstance(config, Mapping):
            raise SettingsValidationError("MCP config must be an object")
        if await self._plugin_row(plugin_id) is not None:
            raise PluginConflictError(plugin_id)

        try:
            merged_config = merge_config_preserving_secrets(
                {},
                config,
                self.cipher,
            )
        except CryptoConfigError as exc:
            raise SettingsValidationError(str(exc)) from exc
        except CryptoError as exc:
            raise SettingsStoreError(str(exc)) from exc

        try:
            config_json = json.dumps(
                merged_config,
                ensure_ascii=False,
                separators=(",", ":"),
            )
        except (TypeError, ValueError) as exc:
            raise SettingsValidationError(
                "MCP configuration is not JSON serialisable"
            ) from exc

        updated_at = self._iso_now()
        await self.db.execute(
            "INSERT INTO plugin_configs "
            "(plugin_id, plugin_type, enabled, risk_overrides, config_json, "
            "updated_at) VALUES (?, 'mcp', ?, '{}', ?, ?)",
            (
                plugin_id,
                1 if enabled else 0,
                config_json,
                updated_at,
            ),
        )
        record = {
            "plugin_id": plugin_id,
            "plugin_type": "mcp",
            "enabled": bool(enabled),
            "config": merged_config,
            "risk_overrides": {},
            "updated_at": updated_at,
            "label": plugin_id,
            "description": "外部 MCP Server",
        }
        return self._mask_record(record)

    async def delete_mcp_server(self, plugin_id: str) -> bool:
        """Delete an external MCP server row; return whether it existed."""
        row = await self._plugin_row(plugin_id)
        if row is None or row["plugin_type"] != "mcp":
            return False
        await self.db.execute(
            "DELETE FROM plugin_configs WHERE plugin_id = ? AND plugin_type = 'mcp'",
            (plugin_id,),
        )
        return True
