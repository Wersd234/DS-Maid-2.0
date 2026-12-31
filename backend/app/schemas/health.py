"""Pydantic response models for GET /api/health (contract section 2.1)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LlmComponent(_StrictModel):
    configured: bool
    connected: bool
    model: str


class EzvizComponent(_StrictModel):
    enabled: bool
    connected: bool


class AudioWakeComponent(_StrictModel):
    enabled: bool
    state: str = "disabled"
    stt_backend: str = "sensevoice_onnx"
    model_ready: bool = False


class VisionComponent(_StrictModel):
    enabled: bool
    user_present: bool | None = None
    presence_status: Literal["unknown", "present", "away"] = "unknown"
    continuous_sit_minutes: float = 0.0
    away_minutes: float = 0.0
    is_infrared_night: bool = False


class TrackingComponent(_StrictModel):
    active: bool = False
    target: str = ""
    phase: str = "IDLE_LOST"
    last_speed: int = 0
    model_ready: bool = False


class DiscordComponent(_StrictModel):
    enabled: bool
    connected: bool


class NextcloudComponent(_StrictModel):
    enabled: bool
    connected: bool


class HealthComponents(_StrictModel):
    llm: LlmComponent
    ezviz: EzvizComponent
    audio_wake: AudioWakeComponent
    vision: VisionComponent
    discord: DiscordComponent
    nextcloud: NextcloudComponent


class HealthResponse(_StrictModel):
    status: Literal["ok"] = "ok"
    version: str
    components: HealthComponents
    active_visual_clients: int = Field(default=0, ge=0)
    dnd_until: datetime | None = None
    tracking: TrackingComponent | None = None
