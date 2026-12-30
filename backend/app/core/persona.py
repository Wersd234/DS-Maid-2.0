"""YAML persona-card loading, schema validation and prompt assembly.

The card schema follows ``docs/02_BACKEND_SPEC.md`` section 3: seven top-level
blocks (``meta``, ``identity``, ``personality``, ``channel_styles``,
``prompts``, ``triggers``, ``avatar_binding``) plus ``schema_version``.
``reload`` swaps a successfully validated card atomically; an invalid reload
leaves the previously active card untouched so a bad edit cannot break live
chat.
"""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Final, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.agent.tag_parser import (
    ALLOWED_ACTIONS,
    ALLOWED_MOODS,
    ActionType,
    MoodType,
)
from app.core.event_bus import EventBus, EventBusClosedError

logger = logging.getLogger(__name__)

DEFAULT_CARD_FILENAME: Final[str] = "deepseek_maid.yaml"
CARD_FILE_SUFFIXES: Final[tuple[str, ...]] = (".yaml", ".yml")
STATIC_TIME_PLACEHOLDER: Final[str] = (
    "（请以最新一条用户消息开头的时间标注为准）"
)

_WEEKDAY_NAMES: Final[tuple[str, ...]] = (
    "星期一",
    "星期二",
    "星期三",
    "星期四",
    "星期五",
    "星期六",
    "星期日",
)

CHANNEL_STYLE_ALIASES: Final[dict[str, str]] = {
    "web_voice": "web_voice",
    "web_text": "web_voice",
    "web": "web_voice",
    "im_chat": "im_chat",
    "im_discord": "im_chat",
    "im_qq": "im_chat",
    "discord": "im_chat",
    "qq": "im_chat",
    "proactive": "proactive_alert",
    "proactive_alert": "proactive_alert",
}

_REQUIRED_MOODS: Final[frozenset[str]] = ALLOWED_MOODS
_REQUIRED_ACTIONS: Final[frozenset[str]] = ALLOWED_ACTIONS


class PersonaError(RuntimeError):
    """Base exception for persona loading/validation failures."""


class PersonaNotLoadedError(PersonaError):
    """Raised when prompt building is requested before a card is loaded."""


class PersonaCardNotFoundError(PersonaError):
    """Raised when a card filename or card id cannot be resolved."""


class PersonaValidationError(PersonaError):
    """Raised when YAML syntax or the persona schema is invalid."""


class PersonaChannelError(PersonaError):
    """Raised for an unsupported channel identifier."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class VrmCredit(_StrictModel):
    original_character: str
    derivative_design: str


class Live2dCredit(_StrictModel):
    model_name: str
    illustrator_and_layers: str
    live2d_rigger: str
    source: str


class VoiceCredit(_StrictModel):
    model_name: str
    author: str
    source_repo: str
    upstream_license: str


class MetaCredits(_StrictModel):
    vrm_3d: VrmCredit
    live2d: Live2dCredit
    voice_tts: VoiceCredit
    license_note: str


class Meta(_StrictModel):
    card_id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    aliases: list[str] = Field(default_factory=list)
    credits: MetaCredits
    language: str = Field(default="zh-CN", min_length=1)


class Identity(_StrictModel):
    role: str
    residence: str
    default_user_title: str = Field(default="主人", min_length=1)
    appearance_summary: str


class Personality(_StrictModel):
    traits: list[str]
    speech_habits: list[str]
    forbidden_behaviors: list[str]


class ChannelStyle(_StrictModel):
    description: str
    max_sentences: int = Field(ge=1)
    allow_markdown: bool = False
    require_emotion_tags: bool = False
    instruction: str = Field(min_length=1)


class ChannelStyles(_StrictModel):
    web_voice: ChannelStyle
    im_chat: ChannelStyle
    proactive_alert: ChannelStyle


class FewShotExample(_StrictModel):
    channel: str
    user: str
    assistant: str


class Prompts(_StrictModel):
    base_system_prompt: str = Field(min_length=1)
    few_shot_examples: list[FewShotExample] = Field(default_factory=list)


class WakeReply(_StrictModel):
    text: str
    mood: MoodType
    action: ActionType


class Triggers(_StrictModel):
    wake_word_instant_replies: dict[str, list[WakeReply]]
    eco_wakeup_greetings: list[WakeReply]
    barge_in_reply: str


class MoodMapping(_StrictModel):
    vrm_blendshape: str
    live2d_expression: str


class ActionMapping(_StrictModel):
    vrm_animation: str
    live2d_motion_group: str


class MoodStyle(_StrictModel):
    style: Literal["tease", "natural", "happy", "shy", "cling", "sad"]
    ref: str = Field(min_length=1)
    cfg_scale: float = Field(gt=0.0, lt=4.0)


class JingjingBreezeConfig(_StrictModel):
    base_url: str = Field(min_length=1)
    default_ref: str = Field(default="xie", min_length=1)
    allow_inline_events: list[str] = Field(default_factory=list)
    mood_to_style: dict[MoodType, MoodStyle]

    @model_validator(mode="after")
    def _validate_mood_styles(self) -> JingjingBreezeConfig:
        _require_keys(
            self.mood_to_style,
            _REQUIRED_MOODS,
            "avatar_binding.tts.jingjing_breeze.mood_to_style",
        )
        return self


class EdgeTtsConfig(_StrictModel):
    voice_id: str = Field(min_length=1)
    speed: float = Field(gt=0.0)
    pitch: str


class TtsConfig(_StrictModel):
    provider: Literal["jingjing_breeze", "jingjing_qwen", "edge_tts"] = (
        "jingjing_breeze"
    )
    fallback_provider: Literal["jingjing_breeze", "jingjing_qwen", "edge_tts"] = (
        "edge_tts"
    )
    jingjing_breeze: JingjingBreezeConfig
    edge_tts: EdgeTtsConfig
    jingjing_qwen: dict[str, Any] | None = None


class AvatarBinding(_StrictModel):
    tts: TtsConfig
    mood_map: dict[MoodType, MoodMapping]
    action_map: dict[ActionType, ActionMapping]

    @model_validator(mode="after")
    def _validate_maps(self) -> AvatarBinding:
        _require_keys(
            self.mood_map,
            _REQUIRED_MOODS,
            "avatar_binding.mood_map",
        )
        _require_keys(
            self.action_map,
            _REQUIRED_ACTIONS,
            "avatar_binding.action_map",
        )
        return self


class PersonaCard(_StrictModel):
    schema_version: str
    meta: Meta
    identity: Identity
    personality: Personality
    channel_styles: ChannelStyles
    prompts: Prompts
    triggers: Triggers
    avatar_binding: AvatarBinding


def _require_keys(
    mapping: Mapping[str, Any],
    expected: frozenset[str],
    field_name: str,
) -> None:
    missing = expected - frozenset(mapping.keys())
    if missing:
        raise ValueError(
            f"{field_name} is missing required keys: {sorted(missing)}"
        )


class PersonaManager:
    """Load, validate and hot-reload the active persona card."""

    def __init__(
        self,
        cards_dir: str | Path,
        *,
        event_bus: EventBus | None = None,
        timezone: str | None = None,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._cards_dir = Path(cards_dir)
        self._event_bus = event_bus
        self._now_fn = now_fn
        self._lock = asyncio.Lock()
        self._card: PersonaCard | None = None
        self._active_filename: str | None = None

        if timezone is None:
            timezone = os.getenv("TZ", "UTC")
        try:
            self._tzinfo: ZoneInfo | None = (
                ZoneInfo(timezone) if timezone else None
            )
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Unknown persona timezone %r; falling back to local time",
                timezone,
            )
            self._tzinfo = None

    @property
    def card(self) -> PersonaCard | None:
        return self._card

    @property
    def active_filename(self) -> str | None:
        return self._active_filename

    @property
    def active_card_id(self) -> str | None:
        return self._card.meta.card_id if self._card is not None else None

    @property
    def loaded(self) -> bool:
        return self._card is not None

    @property
    def cards_dir(self) -> Path:
        return self._cards_dir

    async def load_default(self) -> PersonaCard:
        """Load the default ``deepseek_maid.yaml`` card."""
        return await self.reload(DEFAULT_CARD_FILENAME)

    async def reload(self, card_id: str | None = None) -> PersonaCard:
        """Load and validate a card, then atomically swap it in.

        ``card_id`` may be a YAML filename (``deepseek_maid.yaml``), a filename
        stem, or the card's ``meta.card_id``.  When omitted, the currently
        active card is reloaded from disk.
        """
        requested = (
            card_id
            if card_id is not None
            else (self._active_filename or DEFAULT_CARD_FILENAME)
        )
        if not isinstance(requested, str) or not requested.strip():
            raise PersonaCardNotFoundError("persona card id must not be empty")

        async with self._lock:
            filename, card = await asyncio.to_thread(
                self._load_card,
                requested.strip(),
            )
            self._card = card
            self._active_filename = filename

        payload = {
            "card_id": card.meta.card_id,
            "avatar_binding": card.avatar_binding.model_dump(mode="json"),
        }
        if self._event_bus is not None:
            try:
                await self._event_bus.publish("persona.reloaded", payload)
            except EventBusClosedError:
                logger.warning(
                    "Persona reload event was skipped because the event bus is closed"
                )
        return card

    def build_system_prompt(
        self,
        channel: str,
        user_title: str | None = None,
        memories: list[str] | None = None,
        vision_context: str | None = None,
        *,
        include_current_time: bool = True,
    ) -> str:
        """Assemble the channel-specific system prompt from the active card.

        ``include_current_time=False`` keeps the prefix cache stable: the
        exact minute is attached to the latest user message by the
        orchestrator instead of being embedded in the system prompt.
        """
        card = self._require_card()
        style_key = self._resolve_channel(channel)
        style = getattr(card.channel_styles, style_key)

        resolved_title = (
            user_title.strip()
            if isinstance(user_title, str) and user_title.strip()
            else card.identity.default_user_title
        )
        memory_lines = [
            str(memory).strip()
            for memory in (memories or [])
            if str(memory).strip()
        ]
        memory_text = (
            "\n".join(f"- {line}" for line in memory_lines)
            if memory_lines
            else "（暂无长期记忆）"
        )
        vision_text = (
            vision_context.strip()
            if isinstance(vision_context, str) and vision_context.strip()
            else "（暂无视觉环境摘要）"
        )

        prompt = card.prompts.base_system_prompt
        if not include_current_time:
            # The caller places the exact timestamp on the latest user message
            # so the system prefix remains cacheable across turns.
            prompt = "\n".join(
                line
                for line in prompt.splitlines()
                if "{{current_time}}" not in line
            )
        replacements = {
            "{{char_name}}": card.meta.name,
            "{{user_title}}": resolved_title,
            "{{current_time}}": (
                self._current_time_text()
                if include_current_time
                else STATIC_TIME_PLACEHOLDER
            ),
            "{{channel_name}}": style_key,
            "{{user_memory}}": memory_text,
            "{{vision_context}}": vision_text,
        }
        for placeholder, replacement in replacements.items():
            prompt = prompt.replace(placeholder, replacement)

        instruction = style.instruction.strip()
        if instruction:
            prompt = prompt.rstrip() + "\n\n" + instruction
        return prompt

    def build_static_system_prompt(
        self,
        channel: str,
        user_title: str | None = None,
        memories: list[str] | None = None,
        vision_context: str | None = None,
    ) -> str:
        """Build a prompt whose prefix stays stable across turns."""
        return self.build_system_prompt(
            channel,
            user_title,
            memories,
            vision_context,
            include_current_time=False,
        )

    def avatar_binding_payload(self) -> dict[str, Any]:
        """Return the current avatar binding mapping as JSON-ready data."""
        return self._require_card().avatar_binding.model_dump(mode="json")

    def _require_card(self) -> PersonaCard:
        if self._card is None:
            raise PersonaNotLoadedError("no persona card has been loaded")
        return self._card

    def _resolve_channel(self, channel: str) -> str:
        if not isinstance(channel, str) or not channel.strip():
            raise PersonaChannelError("channel must be a non-empty string")
        style_key = CHANNEL_STYLE_ALIASES.get(channel.strip().lower())
        if style_key is None:
            raise PersonaChannelError(f"unsupported channel {channel!r}")
        return style_key

    def _current_time_text(self) -> str:
        if self._now_fn is not None:
            now = self._now_fn()
        elif self._tzinfo is not None:
            now = datetime.now(self._tzinfo)
        else:
            now = datetime.now().astimezone()

        if now.tzinfo is None:
            now = (
                now.replace(tzinfo=self._tzinfo)
                if self._tzinfo is not None
                else now.astimezone()
            )
        elif self._tzinfo is not None:
            now = now.astimezone(self._tzinfo)

        weekday = _WEEKDAY_NAMES[now.weekday()]
        tz_name = now.tzname() or (
            self._tzinfo.key if self._tzinfo is not None else "local"
        )
        return (
            f"{now.strftime('%Y-%m-%d %H:%M')} {weekday}（{tz_name}）"
        )

    def _resolve_card_path(self, requested: str) -> Path:
        if (
            not requested
            or requested in {".", ".."}
            or any(sep in requested for sep in ("/", "\\", ":"))
        ):
            raise PersonaCardNotFoundError(
                "persona card id must be a filename, not a path"
            )

        cards_root = self._cards_dir.resolve()
        suffix = Path(requested).suffix.lower()

        if suffix in CARD_FILE_SUFFIXES:
            candidate = self._cards_dir / requested
            try:
                resolved = candidate.resolve()
                resolved.relative_to(cards_root)
            except (OSError, ValueError) as exc:
                raise PersonaCardNotFoundError(
                    f"persona card {requested!r} was not found"
                ) from exc
            if resolved.is_file():
                return resolved
            raise PersonaCardNotFoundError(
                f"persona card {requested!r} was not found"
            )

        # Allow a filename stem such as ``deepseek_maid``.
        for candidate in (
            self._cards_dir / f"{requested}.yaml",
            self._cards_dir / f"{requested}.yml",
        ):
            try:
                resolved = candidate.resolve()
                resolved.relative_to(cards_root)
            except (OSError, ValueError):
                continue
            if resolved.is_file():
                return resolved

        # Finally treat the argument as meta.card_id and scan YAML files.
        if self._cards_dir.is_dir():
            for candidate in sorted(
                self._cards_dir.iterdir(),
                key=lambda path: path.name,
            ):
                if (
                    candidate.suffix.lower() not in CARD_FILE_SUFFIXES
                    or not candidate.is_file()
                ):
                    continue
                try:
                    loaded = yaml.safe_load(
                        candidate.read_text(encoding="utf-8")
                    )
                except (OSError, yaml.YAMLError):
                    continue
                meta = loaded.get("meta") if isinstance(loaded, dict) else None
                if (
                    isinstance(meta, dict)
                    and meta.get("card_id") == requested
                ):
                    return candidate.resolve()

        raise PersonaCardNotFoundError(
            f"persona card {requested!r} was not found"
        )

    def _load_card(self, requested: str) -> tuple[str, PersonaCard]:
        path = self._resolve_card_path(requested)
        try:
            raw_text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise PersonaCardNotFoundError(
                f"could not read persona card {path.name!r}"
            ) from exc

        try:
            data = yaml.safe_load(raw_text)
        except yaml.YAMLError as exc:
            raise PersonaValidationError(
                f"persona card {path.name!r} is not valid YAML"
            ) from exc

        if not isinstance(data, dict):
            raise PersonaValidationError(
                f"persona card {path.name!r} must be a YAML mapping"
            )

        try:
            card = PersonaCard.model_validate(data)
        except ValidationError as exc:
            raise PersonaValidationError(
                f"persona card {path.name!r} failed schema validation: {exc}"
            ) from exc
        return path.name, card
