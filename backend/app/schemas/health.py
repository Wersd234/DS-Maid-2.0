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
    state: str = "idle"


class VisionComponent(_StrictModel):
    enabled: bool
    user_present: bool | None = None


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
