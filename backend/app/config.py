"""Application configuration loaded from environment variables and .env files."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Final

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

APP_NAME: Final[str] = "deepseek-maid"
APP_VERSION: Final[str] = "0.1.0"

_REPO_ROOT = Path(__file__).resolve().parents[2]
_DEFAULT_DATA_DIR = _REPO_ROOT / "data"


def _default_timezone() -> str:
    return os.getenv("TZ", "UTC")


class Settings(BaseSettings):
    """Runtime settings.

    Container deployments inject paths through ``docker-compose.yml``; local
    development falls back to the repository's ``./data`` directory. Secrets use
    ``SecretStr`` so they are never rendered by ``repr``/logs accidentally.
    """

    model_config = SettingsConfigDict(
        env_file=(_REPO_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Deployment
    maid_port: int = Field(default=8080, ge=1, le=65535)
    tz: str = Field(default_factory=_default_timezone)
    maid_master_key: SecretStr = SecretStr("")

    # Runtime mount paths
    data_dir: Path = _DEFAULT_DATA_DIR
    character_cards_dir: Path = _DEFAULT_DATA_DIR / "character_cards"
    assets_dir: Path = _DEFAULT_DATA_DIR / "assets"
    models_cache_dir: Path = _DEFAULT_DATA_DIR / "models_cache"
    host_proc: str = "/host/proc"
    host_sys: str = "/host/sys"
    host_rootfs: str = "/host/rootfs"
    docker_proxy_url: str = "http://docker-socket-proxy:2375"

    # Default LLM connection (overridable in the settings UI later)
    default_llm_base_url: str = "http://host.docker.internal:11434/v1"
    default_llm_api_key: SecretStr = SecretStr("ollama")
    default_llm_model: str = "qwen2.5:14b"
    llm_temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    llm_timeout_s: float = Field(default=60.0, gt=0.0, le=600.0)
    max_context_messages: int = Field(default=20, ge=1, le=200)
    llm_top_memories: int = Field(default=10, ge=1, le=100)
    llm_probe_timeout_s: float = Field(default=1.0, ge=0.1, le=5.0)
    llm_probe_cache_ttl_s: float = Field(default=15.0, ge=0.0, le=300.0)
    tool_confirm_timeout_s: float = Field(default=120.0, gt=0.0, le=600.0)
    idle_ai_interval_min_s: float = Field(default=25.0, gt=0.0)
    idle_ai_interval_max_s: float = Field(default=45.0, gt=0.0)

    # jingjing-voice (Breeze TTS 2) local OpenAI-compatible endpoint
    jingjing_tts_base_url: str = "http://host.docker.internal:8772/v1/audio/speech"
    jingjing_tts_default_ref: str = "xie"
    jingjing_tts_cfg_scale: float = 2.0

    # EZVIZ CS-C6CN-3B2WFR (local LAN only; never ONVIF/cloud API)
    ezviz_ip: str = ""
    ezviz_user: str = "admin"
    ezviz_verification_code: SecretStr = SecretStr("")
    hik_bridge_url: str = "http://host.docker.internal:8001"
    hik_bridge_token: SecretStr = SecretStr("")
    hik_sdk_dir: str = "/app/sdk"

    # Feature switches
    install_media_ml: bool = False
    enable_audio_wake: bool = False
    enable_vision: bool = False
    vision_sample_interval_sec: float = Field(default=15.0, gt=0.0)
    vision_sedentary_threshold_min: int = Field(default=60, ge=0)
    vision_frame_max_age_sec: float = Field(default=30.0, gt=0.0)
    vision_presence_debounce_samples: int = Field(default=2, ge=1)
    vision_detector_model: str = ""
    proactive_cooldown_min: int = Field(default=60, ge=0)
    proactive_return_greeting_min: int = Field(default=30, ge=0)
    proactive_late_night_start: str = "00:30"
    proactive_late_night_end: str = "05:00"
    proactive_gpu_temp_c: float = Field(default=85.0, gt=0.0)
    proactive_cpu_temp_c: float = Field(default=90.0, gt=0.0)
    proactive_memory_percent: float = Field(default=95.0, gt=0.0, le=100.0)
    proactive_power_watts: float = Field(default=1200.0, gt=0.0)

    @property
    def llm_configured(self) -> bool:
        """Whether a usable LLM endpoint/model/key configuration exists."""
        api_key = self.default_llm_api_key.get_secret_value().strip()
        return bool(
            self.default_llm_base_url.strip()
            and self.default_llm_model.strip()
            and api_key
        )

    @property
    def ezviz_enabled(self) -> bool:
        """Enabled only when a real IP and non-placeholder verification code exist."""
        code = self.ezviz_verification_code.get_secret_value().strip()
        placeholder = code.upper() == "YOUR_6_CHAR_CODE"
        return bool(self.ezviz_ip.strip() and code and not placeholder)

    @staticmethod
    def _pick_probe_dir(configured: str, marker: str, fallback: str) -> Path:
        """Use the host probe only when it contains the expected marker file.

        On Windows Docker Desktop the Linux-only ``/proc`` and ``/sys`` mounts
        are not present by default, so this gracefully falls back to the
        container's own view instead of failing at runtime.
        """
        candidate = Path(configured)
        try:
            if (candidate / marker).exists():
                return candidate
        except OSError:
            pass
        return Path(fallback)

    def effective_proc_dir(self) -> Path:
        return self._pick_probe_dir(self.host_proc, "stat", "/proc")

    def effective_sys_dir(self) -> Path:
        return self._pick_probe_dir(self.host_sys, "class", "/sys")

    def prepare_runtime_dirs(self) -> None:
        """Create mounted runtime directories if they are missing."""
        for directory in (
            self.data_dir,
            self.data_dir / "db",
            self.character_cards_dir,
            self.assets_dir,
            self.models_cache_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
