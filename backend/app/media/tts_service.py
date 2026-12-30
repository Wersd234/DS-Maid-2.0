"""TTS synthesis for the Jingjing voice, with fast circuit-breaker fallback.

Three providers are supported:

* ``jingjing_breeze`` – Breeze TTS 2 exposed by ``mynya/jingjing-voice`` as an
  OpenAI-compatible ``/v1/audio/speech`` endpoint.
* ``jingjing_qwen`` – optional Qwen3-TTS HTTP wrapper.
* ``edge_tts`` – zero-VRAM fallback using the lightweight ``edge-tts`` package.
* ``disabled`` / ``silent`` – intentionally produce no audio.

The 5090 box that hosts Breeze may be powered off at night.  Connecting to it
uses a 1.5 s connect timeout and a 60 s circuit breaker; once the breaker trips
the next calls skip the dead host entirely and go straight to the fallback.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx

from app.agent.tag_parser import sanitize_for_tts

logger = logging.getLogger(__name__)

DEFAULT_BREEZE_URL: Final[str] = (
    "http://host.docker.internal:8772/v1/audio/speech"
)
DEFAULT_EDGE_VOICE: Final[str] = "zh-CN-XiaoyiNeural"
DEFAULT_EDGE_SPEED: Final[float] = 1.05
DEFAULT_EDGE_PITCH: Final[str] = "+2Hz"
DEFAULT_FALLBACK_PROVIDER: Final[str] = "edge_tts"
DEFAULT_CFG_CAP: Final[float] = 2.0
CONNECT_TIMEOUT_SEC: Final[float] = 1.5
READ_TIMEOUT_SEC: Final[float] = 25.0
WRITE_TIMEOUT_SEC: Final[float] = 5.0
POOL_TIMEOUT_SEC: Final[float] = 2.0
CIRCUIT_COOLDOWN_SEC: Final[float] = 60.0
AUDIO_CACHE_DIRNAME: Final[str] = "audio_cache"
AUDIO_URL_PREFIX: Final[str] = "/assets-static/audio_cache"
CACHE_KEEP_DEFAULT: Final[int] = 50
WAKE_PREFIX: Final[str] = "wake_"
TEST_MESSAGE_ID: Final[str] = "test_tts"
TEST_TTS_TEXT: Final[str] = "测试一下，喂，听得见吗？"
WAKE_REPLY_FALLBACK: Final[str] = "嗯？叫我干嘛"

PROVIDERS: Final[frozenset[str]] = frozenset(
    {"jingjing_breeze", "jingjing_qwen", "edge_tts", "disabled"}
)
FALLBACK_PROVIDERS: Final[frozenset[str]] = frozenset(
    {"edge_tts", "silent", "jingjing_qwen", "jingjing_breeze"}
)
MOODS: Final[tuple[str, ...]] = (
    "normal",
    "happy",
    "thinking",
    "worried",
    "pout",
    "sleepy",
)

# Safe built-in mapping used when no persona card is loaded.  The persona card
# overrides this via avatar_binding.tts.jingjing_breeze.mood_to_style.
DEFAULT_MOOD_STYLES: Final[dict[str, tuple[str, str, float]]] = {
    "normal": ("natural", "daily", 1.0),
    "happy": ("happy", "xie", 2.0),
    "thinking": ("natural", "daily", 1.0),
    "worried": ("sad", "daily", 2.0),
    "pout": ("tease", "xie", 2.0),
    "sleepy": ("cling", "daily", 1.5),
}

# Mode and emotional instruction copied from mynya/jingjing-voice breeze.py.
STYLE_PRESETS: Final[dict[str, tuple[str, str]]] = {
    "natural": ("clone", ""),
    "tease": (
        "direction",
        "慵懒漫不经心的大姐姐语气，带着点坏笑、调侃和很屑的得意感，"
        "尾音自然微微上挑，不赶不急。",
    ),
    "happy": (
        "direction",
        "前半句特别开心惊喜、带笑意，后半句转成亲昵俏皮的撒娇，"
        "语速自然不赶，像和熟悉的人聊天。",
    ),
    "shy": (
        "direction",
        "原本想保持慵懒傲娇、带点屑感的嘴硬，中间稍微有点害羞卡顿，"
        "最后又软下来轻轻撒娇，保留原音色。",
    ),
    "cling": (
        "direction",
        "有点舍不得对方走，慵懒亲昵地轻轻撒娇，语气柔软，尾音自然放松。",
    ),
    "sad": (
        "direction",
        "先轻声松口气，接着带着委屈、犹豫和轻微哽咽的哭腔，"
        "停顿自然有呼吸感，尾音柔软。",
    ),
}

REFERENCE_FILES: Final[dict[str, str]] = {
    "xie": "ref_jing_xie_10s.wav",
    "daily": "ref_jing_10s.wav",
}
REFERENCE_TEXT: Final[dict[str, str]] = {
    "xie": (
        "现在真来了，你又不乐意了？现在的观众就爱看这个！"
        "我又不是故意偷看的。好想你能天天陪着我。"
    ),
    "daily": (
        "好想你能天天陪着我。现在真来了，你又不乐意了？"
        "我又不是故意偷看的。怎么能想这么危险的事呢？"
    ),
}
_STYLE_KEYS: Final[frozenset[str]] = frozenset(STYLE_PRESETS)

# A tiny attribute/mapping reader keeps this module usable with both the real
# Pydantic persona models and lightweight test doubles.
def _get(value: Any, key: str, default: Any = None) -> Any:
    if value is None:
        return default
    if isinstance(value, Mapping):
        return value.get(key, default)
    return getattr(value, key, default)


@dataclass(frozen=True, slots=True)
class MoodStyleSelection:
    mood: str
    style: str
    ref: str
    cfg_scale: float
    mode: str
    instruction: str
    ref_text: str
    ref_file: str


def resolve_mood_style(
    mood: str,
    card_tts: Any | None = None,
    *,
    cfg_cap: float = DEFAULT_CFG_CAP,
    default_ref: str = "xie",
) -> MoodStyleSelection:
    """Resolve style/ref/cfg_scale with a hard [0.5, 2.0] cfg clamp."""
    normalized = str(mood or "normal").strip().lower()
    if normalized not in DEFAULT_MOOD_STYLES:
        normalized = "normal"
    fallback_style, fallback_ref, fallback_cfg = DEFAULT_MOOD_STYLES[
        normalized
    ]
    style = fallback_style
    ref = fallback_ref
    cfg = fallback_cfg
    breeze = _get(card_tts, "jingjing_breeze")
    mood_map = _get(breeze, "mood_to_style") or {}
    card_entry = _get(mood_map, normalized) if mood_map else None
    if card_entry is not None:
        style = str(_get(card_entry, "style", style))
        ref = str(_get(card_entry, "ref", ref) or ref)
        rank_cfg = _get(card_entry, "cfg_scale", cfg)
        try:
            cfg = float(rank_cfg)
        except (TypeError, ValueError):
            cfg = fallback_cfg
    style = style if style in _STYLE_KEYS else "natural"
    ref = ref or str(default_ref or "xie") or "xie"
    mode, instruction = STYLE_PRESETS[style]
    cap = DEFAULT_CFG_CAP if cfg_cap is None else float(cfg_cap)
    cap = min(DEFAULT_CFG_CAP, max(0.5, cap))
    cfg = min(max(float(cfg), 0.5), cap)
    ref_file = REFERENCE_FILES.get(
        ref,
        ref if ref.endswith(".wav") else f"ref_jing_{ref}_10s.wav",
    )
    return MoodStyleSelection(
        mood=normalized,
        style=style,
        ref=ref,
        cfg_scale=cfg,
        mode=mode,
        instruction=instruction,
        ref_text=REFERENCE_TEXT.get(ref, ""),
        ref_file=ref_file,
    )


@dataclass(slots=True)
class TTSRuntime:
    enabled: bool
    provider: str
    fallback_provider: str
    base_url: str
    edge_voice: str
    edge_speed: float
    edge_pitch: str
    cfg_cap: float
    default_ref: str
    speaker_enabled: bool
    card_tts: Any | None
    qwen_config: dict[str, Any]


@dataclass(slots=True)
class TTSResult:
    ok: bool = False
    latency_ms: int = 0
    provider_used: str = "disabled"
    fallback_used: bool = False
    audio_url: str | None = None
    audio_path: str | None = None
    message: str = ""
    message_id: str = ""
    text: str = ""
    mood: str = "normal"
    cached: bool = False
    is_instant_wake: bool = False


class PrimaryTTSError(RuntimeError):
    """A local TTS backend failed; open_circuit means it looked powered off."""

    def __init__(self, message: str, *, open_circuit: bool = False) -> None:
        super().__init__(message)
        self.open_circuit = open_circuit


class TTSService:
    """Provider-agnostic TTS with cache, LRU, circuit breaker and wake events."""

    def __init__(
        self,
        *,
        settings_store: Any | None = None,
        persona: Any | None = None,
        settings: Any | None = None,
        event_bus: Any | None = None,
        ws_manager: Any | None = None,
        hik_controller: Any | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        clock: Callable[[], float] = time.monotonic,
        client_factory: Callable[..., Any] | None = None,
        edge_synthesizer: Callable[..., Awaitable[None]] | None = None,
        dnd_getter: Callable[[], Any] | None = None,
        cache_dir: str | Path | None = None,
        refs_dir: str | Path | None = None,
        cache_keep: int = CACHE_KEEP_DEFAULT,
        circuit_cooldown_sec: float = CIRCUIT_COOLDOWN_SEC,
        connect_timeout_sec: float = CONNECT_TIMEOUT_SEC,
        read_timeout_sec: float = READ_TIMEOUT_SEC,
        write_timeout_sec: float = WRITE_TIMEOUT_SEC,
        pool_timeout_sec: float = POOL_TIMEOUT_SEC,
    ) -> None:
        self._settings_store = settings_store
        self._persona = persona
        self._settings = settings
        self._event_bus = event_bus
        self._ws_manager = ws_manager
        self._hik_controller = hik_controller
        self._loop = loop
        self._clock = clock
        self._client_factory = client_factory or httpx.AsyncClient
        self._edge_synthesizer = edge_synthesizer
        self._dnd_getter = dnd_getter
        self._cache_keep = max(0, int(cache_keep))
        self._circuit_cooldown_sec = max(0.0, float(circuit_cooldown_sec))
        self._connect_timeout = float(connect_timeout_sec)
        self._read_timeout = float(read_timeout_sec)
        self._write_timeout = float(write_timeout_sec)
        self._pool_timeout = float(pool_timeout_sec)
        assets_dir = _get(settings, "assets_dir")
        data_dir = _get(settings, "data_dir")
        self._cache_dir = Path(
            cache_dir
            if cache_dir is not None
            else (
                Path(assets_dir) / AUDIO_CACHE_DIRNAME
                if assets_dir
                else Path.cwd() / "data" / "assets" / AUDIO_CACHE_DIRNAME
            )
        )
        self._refs_dir = Path(
            refs_dir
            if refs_dir is not None
            else (
                Path(data_dir) / "tts_refs"
                if data_dir
                else Path("/app/data/tts_refs")
            )
        )
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._audio_pipeline: Any | None = None
        self._subscription: Any | None = None
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._pending_wake_keys: set[str] = set()
        self._circuit_open_until = 0.0
        self._started = False
        self._closed = False

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    @property
    def cache_dir(self) -> Path:
        return self._cache_dir

    @property
    def refs_dir(self) -> Path:
        return self._refs_dir

    @property
    def circuit_open_until(self) -> float:
        return self._circuit_open_until

    def set_audio_pipeline(self, pipeline: Any | None) -> None:
        self._audio_pipeline = pipeline

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self._closed = False
        if self._event_bus is not None:
            try:
                self._subscription = self._event_bus.subscribe(
                    "audio.instant_reply",
                    self._on_instant_reply,
                )
            except Exception as exc:  # noqa: BLE001 - startup must not fail
                logger.warning(
                    "TTS instant-reply subscription failed: %s",
                    type(exc).__name__,
                )

    async def stop(self) -> None:
        self._started = False
        self._closed = True
        subscription = self._subscription
        self._subscription = None
        if subscription is not None:
            try:
                subscription.cancel()
            except Exception:  # noqa: BLE001 - best effort
                pass
        tasks = [task for task in self._background_tasks if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._background_tasks.clear()
        self._pending_wake_keys.clear()

    def reset_circuit(self) -> None:
        self._circuit_open_until = 0.0

    # ------------------------------------------------------------------
    # Public synthesis
    # ------------------------------------------------------------------
    async def synthesize(
        self,
        text: str,
        *,
        message_id: str | None = None,
        mood: str = "normal",
        provider: str | None = None,
        fallback_provider: str | None = None,
        force: bool = False,
        use_cache: bool = True,
        permanent: bool = False,
        push_speaker: bool | None = None,
        proactive: bool = False,
        bypass_dnd: bool = False,
        is_instant_wake: bool = False,
    ) -> TTSResult:
        del permanent  # The wake_ filename prefix is the permanent marker.
        started = time.perf_counter()
        if self._closed:
            return TTSResult(
                ok=False,
                latency_ms=self._elapsed_ms(started),
                provider_used="disabled",
                message="TTS 服务已停止",
                message_id=message_id or "",
                text=text or "",
                mood=str(mood or "normal"),
                is_instant_wake=is_instant_wake,
            )
        runtime = await self._runtime_config()
        selected = self._normalize_provider(provider or runtime.provider)
        fallback = self._normalize_fallback(
            fallback_provider or runtime.fallback_provider
        )
        reply_id = message_id or str(uuid.uuid4())
        safe_id = self._safe_message_id(reply_id)
        normalized_mood = (
            str(mood or "normal").strip().lower()
            if str(mood or "normal").strip().lower() in DEFAULT_MOOD_STYLES
            else "normal"
        )
        original_text = text or ""

        def failed(
            provider_used: str,
            message: str,
            *,
            used_fallback: bool = False,
        ) -> TTSResult:
            return TTSResult(
                ok=False,
                latency_ms=self._elapsed_ms(started),
                provider_used=provider_used,
                fallback_used=used_fallback,
                message=message,
                message_id=reply_id,
                text=original_text,
                mood=normalized_mood,
                is_instant_wake=is_instant_wake,
            )

        if not runtime.enabled or selected == "disabled":
            return failed("disabled", "语音合成已关闭")
        if proactive and not bypass_dnd and self._dnd_active():
            return failed("dnd", "勿扰中，跳过主动播报")
        if not original_text.strip():
            return failed(selected, "没有可朗读的文本")

        if not force and use_cache:
            cached = self._find_cached(safe_id)
            if cached is not None:
                provider_used, fallback_used = self._infer_cached_provider(
                    cached, selected
                )
                self._schedule_speaker_push(cached, runtime, push_speaker)
                return TTSResult(
                    ok=True,
                    latency_ms=0,
                    provider_used=provider_used,
                    fallback_used=fallback_used,
                    audio_url=self._audio_url(cached),
                    audio_path=str(cached),
                    message="使用已缓存音频",
                    message_id=reply_id,
                    text=original_text,
                    mood=normalized_mood,
                    cached=True,
                    is_instant_wake=is_instant_wake,
                )

        sanitized = sanitize_for_tts(original_text, selected)
        if not sanitized:
            return failed(selected, "清洗后没有可朗读的文本")

        if selected in {"jingjing_breeze", "jingjing_qwen"}:
            if self._circuit_is_open():
                return await self._fallback(
                    original_text,
                    selected,
                    fallback,
                    runtime,
                    reply_id,
                    safe_id,
                    normalized_mood,
                    started,
                    push_speaker,
                    is_instant_wake,
                    reason="熔断冷却中",
                )
            try:
                path = await self._synthesize_jingjing(
                    selected,
                    sanitized,
                    runtime,
                    safe_id,
                    normalized_mood,
                )
            except PrimaryTTSError as exc:
                if exc.open_circuit:
                    self._circuit_open_until = (
                        self._clock() + self._circuit_cooldown_sec
                    )
                logger.warning(
                    "Primary TTS %s failed: %s",
                    selected,
                    str(exc)[:200],
                )
                return await self._fallback(
                    original_text,
                    selected,
                    fallback,
                    runtime,
                    reply_id,
                    safe_id,
                    normalized_mood,
                    started,
                    push_speaker,
                    is_instant_wake,
                    reason="主引擎不可用",
                )
            except Exception as exc:  # noqa: BLE001 - never break chat
                logger.warning(
                    "Primary TTS %s failed: %s",
                    selected,
                    type(exc).__name__,
                )
                return await self._fallback(
                    original_text,
                    selected,
                    fallback,
                    runtime,
                    reply_id,
                    safe_id,
                    normalized_mood,
                    started,
                    push_speaker,
                    is_instant_wake,
                    reason="主引擎不可用",
                )
            self._circuit_open_until = 0.0
            return self._success(
                path,
                selected,
                False,
                runtime,
                reply_id,
                original_text,
                normalized_mood,
                started,
                push_speaker,
                is_instant_wake,
            )

        if selected == "edge_tts":
            try:
                path = await self._synthesize_edge(
                    sanitized,
                    runtime,
                    safe_id,
                )
            except Exception as exc:  # noqa: BLE001 - edge network failure
                logger.warning(
                    "edge_tts synthesis failed: %s",
                    type(exc).__name__,
                )
                return await self._fallback(
                    original_text,
                    selected,
                    fallback,
                    runtime,
                    reply_id,
                    safe_id,
                    normalized_mood,
                    started,
                    push_speaker,
                    is_instant_wake,
                    reason="edge_tts 不可用",
                )
            return self._success(
                path,
                "edge_tts",
                False,
                runtime,
                reply_id,
                original_text,
                normalized_mood,
                started,
                push_speaker,
                is_instant_wake,
            )

        return failed(selected, "未知 TTS 引擎")

    # ------------------------------------------------------------------
    # Provider resolution
    # ------------------------------------------------------------------
    async def _runtime_config(self) -> TTSRuntime:
        audio: dict[str, Any] = {}
        if self._settings_store is not None:
            try:
                raw = await self._settings_store.get_audio_runtime()
                if isinstance(raw, Mapping):
                    audio = dict(raw)
            except Exception as exc:  # noqa: BLE001 - fall back to defaults
                logger.warning(
                    "Unable to read audio settings for TTS: %s",
                    type(exc).__name__,
                )
        card = None
        if self._persona is not None:
            try:
                card = self._persona.card()
            except Exception:  # noqa: BLE001 - persona may not be loaded
                card = None
        binding = _get(card, "avatar_binding")
        card_tts = _get(binding, "tts")
        breeze = _get(card_tts, "jingjing_breeze")
        edge = _get(card_tts, "edge_tts")
        enabled = bool(audio.get("tts_enabled", True))
        provider = self._normalize_provider(
            str(
                audio.get("tts_provider")
                or _get(card_tts, "provider")
                or "jingjing_breeze"
            )
        )
        raw_fallback = audio.get("tts_fallback_provider")
        if not raw_fallback and "tts_fallback_edge" in audio:
            raw_fallback = (
                "edge_tts" if bool(audio.get("tts_fallback_edge")) else "silent"
            )
        if not raw_fallback:
            raw_fallback = _get(
                card_tts, "fallback_provider", DEFAULT_FALLBACK_PROVIDER
            )
        fallback = self._normalize_fallback(str(raw_fallback or "edge_tts"))
        base_url = str(
            audio.get("tts_base_url")
            or _get(breeze, "base_url")
            or DEFAULT_BREEZE_URL
        ).strip() or DEFAULT_BREEZE_URL
        edge_voice = (
            str(
                audio.get("edge_tts_voice")
                or audio.get("tts_voice_id")
                or _get(edge, "voice_id")
                or DEFAULT_EDGE_VOICE
            ).strip()
            or DEFAULT_EDGE_VOICE
        )
        try:
            edge_speed = float(
                audio.get("edge_tts_speed")
                or _get(edge, "speed")
                or DEFAULT_EDGE_SPEED
            )
        except (TypeError, ValueError):
            edge_speed = DEFAULT_EDGE_SPEED
        edge_pitch = str(
            audio.get("edge_tts_pitch")
            or _get(edge, "pitch")
            or DEFAULT_EDGE_PITCH
        )
        try:
            cfg_cap = float(audio.get("jingjing_cfg_scale") or DEFAULT_CFG_CAP)
        except (TypeError, ValueError):
            cfg_cap = DEFAULT_CFG_CAP
        cfg_cap = min(DEFAULT_CFG_CAP, max(0.5, cfg_cap))
        default_ref = (
            str(
                audio.get("jingjing_default_ref")
                or _get(breeze, "default_ref")
                or "xie"
            ).strip()
            or "xie"
        )
        speaker_enabled = bool(
            audio.get("ezviz_speaker_enabled", False)
        )
        qwen = _get(card_tts, "jingjing_qwen")
        qwen_config = dict(qwen) if isinstance(qwen, Mapping) else {}
        return TTSRuntime(
            enabled=enabled,
            provider=provider,
            fallback_provider=fallback,
            base_url=base_url,
            edge_voice=edge_voice,
            edge_speed=edge_speed,
            edge_pitch=edge_pitch,
            cfg_cap=cfg_cap,
            default_ref=default_ref,
            speaker_enabled=speaker_enabled,
            card_tts=card_tts,
            qwen_config=qwen_config,
        )

    @staticmethod
    def _normalize_provider(value: str) -> str:
        normalized = str(value or "jingjing_breeze").strip().lower()
        aliases = {
            "breeze": "jingjing_breeze",
            "jingjing-voice": "jingjing_breeze",
            "jingjing_voice": "jingjing_breeze",
            "qwen": "jingjing_qwen",
            "qwen3-tts": "jingjing_qwen",
            "edge": "edge_tts",
            "edge-tts": "edge_tts",
            "off": "disabled",
            "none": "disabled",
            "silent": "disabled",
        }
        normalized = aliases.get(normalized, normalized)
        return normalized if normalized in PROVIDERS else "jingjing_breeze"

    @staticmethod
    def _normalize_fallback(value: str) -> str:
        normalized = str(value or "edge_tts").strip().lower()
        aliases = {
            "edge": "edge_tts",
            "edge-tts": "edge_tts",
            "off": "silent",
            "none": "silent",
            "disabled": "silent",
        }
        normalized = aliases.get(normalized, normalized)
        return normalized if normalized in FALLBACK_PROVIDERS else "edge_tts"

    # ------------------------------------------------------------------
    # Synthesis backends
    # ------------------------------------------------------------------
    async def _synthesize_jingjing(
        self,
        provider: str,
        text: str,
        runtime: TTSRuntime,
        safe_id: str,
        mood: str,
    ) -> Path:
        if provider == "jingjing_qwen":
            return await self._synthesize_qwen(
                text,
                runtime,
                safe_id,
            )
        return await self._synthesize_breeze(
            text,
            runtime,
            safe_id,
            mood,
        )

    async def _synthesize_breeze(
        self,
        text: str,
        runtime: TTSRuntime,
        safe_id: str,
        mood: str,
    ) -> Path:
        selection = resolve_mood_style(
            mood,
            runtime.card_tts,
            cfg_cap=runtime.cfg_cap,
            default_ref=runtime.default_ref,
        )
        fields: dict[str, str] = {
            "text": text,
            "ref_text": selection.ref_text,
            "mode": selection.mode,
            "cfg_scale": str(selection.cfg_scale),
            "seed": "42",
            "response_format": "wav",
        }
        if selection.instruction:
            fields["instruction"] = selection.instruction
        ref_path = self._refs_dir / selection.ref_file
        files: dict[str, tuple[str, bytes, str]] | None = None
        if ref_path.is_file():
            try:
                files = {
                    "ref_audio": (
                        ref_path.name,
                        ref_path.read_bytes(),
                        "audio/wav",
                    )
                }
            except OSError:
                files = None
        if files is None:
            # Some deployments can resolve the built-in reference by key even
            # when the Docker volume is not mounted.
            fields["ref"] = selection.ref
        content = await self._post_breeze(
            runtime.base_url,
            fields,
            files,
        )
        path = self._cache_dir / f"{safe_id}.wav"
        self._write_atomic(path, content)
        return path

    async def _synthesize_qwen(
        self,
        text: str,
        runtime: TTSRuntime,
        safe_id: str,
    ) -> Path:
        config = runtime.qwen_config
        url = str(
            config.get("base_url")
            or config.get("api_url")
            or runtime.base_url
            or DEFAULT_BREEZE_URL
        )
        payload: dict[str, Any] = {
            "model": str(config.get("model") or "qwen3-tts"),
            "input": text,
            "voice": str(config.get("voice") or "clear"),
            "style": str(config.get("style") or "natural"),
            "response_format": "wav",
            "dtype": str(config.get("dtype") or "bfloat16"),
            "mode": str(config.get("mode") or "c"),
        }
        timeout = self._http_timeout()
        headers = {"Accept": "audio/wav"}
        api_key = os.getenv("JINGJING_QWEN_API_KEY", "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            async with self._client_factory(timeout=timeout) as client:
                response = await client.post(
                    url,
                    json=payload,
                    headers=headers,
                )
        except httpx.HTTPError as exc:
            raise self._primary_http_error(exc) from exc
        content = self._check_audio_response(response)
        path = self._cache_dir / f"{safe_id}.wav"
        self._write_atomic(path, content)
        return path

    async def _post_breeze(
        self,
        url: str,
        fields: Mapping[str, str],
        files: Mapping[str, tuple[str, bytes, str]] | None,
    ) -> bytes:
        timeout = self._http_timeout()
        headers = {"Accept": "audio/wav"}
        api_key = os.getenv("BREEZE_API_KEY", "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            async with self._client_factory(timeout=timeout) as client:
                if files:
                    response = await client.post(
                        url,
                        data=dict(fields),
                        files=dict(files),
                        headers=headers,
                    )
                else:
                    response = await client.post(
                        url,
                        data=dict(fields),
                        headers=headers,
                    )
        except httpx.HTTPError as exc:
            raise self._primary_http_error(exc) from exc
        return self._check_audio_response(response)

    @staticmethod
    def _check_audio_response(response: Any) -> bytes:
        status = int(getattr(response, "status_code", 0) or 0)
        if status >= 500:
            raise PrimaryTTSError(
                f"TTS 服务返回 {status}",
                open_circuit=True,
            )
        if status != 200:
            raise PrimaryTTSError(
                f"TTS 服务返回 {status}",
                open_circuit=False,
            )
        content = bytes(getattr(response, "content", b"") or b"")
        if len(content) < 44:
            raise PrimaryTTSError(
                "TTS 返回的音频为空",
                open_circuit=False,
            )
        return content

    @staticmethod
    def _primary_http_error(exc: httpx.HTTPError) -> PrimaryTTSError:
        open_circuit = isinstance(
            exc,
            (httpx.ConnectError, httpx.ConnectTimeout),
        )
        return PrimaryTTSError(
            f"{type(exc).__name__}",
            open_circuit=open_circuit,
        )

    def _http_timeout(self) -> httpx.Timeout:
        return httpx.Timeout(
            connect=self._connect_timeout,
            read=self._read_timeout,
            write=self._write_timeout,
            pool=self._pool_timeout,
        )

    async def _synthesize_edge(
        self,
        text: str,
        runtime: TTSRuntime,
        safe_id: str,
    ) -> Path:
        sanitized = sanitize_for_tts(text, "edge_tts")
        if not sanitized:
            raise ValueError("empty edge text")
        path = self._cache_dir / f"{safe_id}.mp3"
        rate = self._edge_rate(runtime.edge_speed)
        synthesizer = self._edge_synthesizer or self._default_edge_synthesizer
        await synthesizer(
            sanitized,
            runtime.edge_voice,
            rate,
            runtime.edge_pitch,
            path,
        )
        if not path.is_file() or path.stat().st_size < 2:
            raise RuntimeError("edge_tts produced no audio")
        return path

    async def _default_edge_synthesizer(
        self,
        text: str,
        voice: str,
        rate: str,
        pitch: str,
        path: Path,
    ) -> None:
        import edge_tts  # imported lazily for testability

        communicate = edge_tts.Communicate(
            text,
            voice,
            rate=rate,
            pitch=pitch,
        )
        await communicate.save(str(path))

    @staticmethod
    def _edge_rate(speed: float) -> str:
        delta = round((float(speed) - 1.0) * 100)
        return f"{delta:+d}%"

    async def _fallback(
        self,
        original_text: str,
        primary: str,
        fallback: str,
        runtime: TTSRuntime,
        reply_id: str,
        safe_id: str,
        mood: str,
        started: float,
        push_speaker: bool | None,
        is_instant_wake: bool,
        *,
        reason: str,
    ) -> TTSResult:
        if fallback == "silent" or fallback == primary:
            if fallback == "silent":
                return TTSResult(
                    ok=True,
                    latency_ms=self._elapsed_ms(started),
                    provider_used="silent",
                    fallback_used=True,
                    audio_url=None,
                    audio_path=None,
                    message=f"{reason}，已降级静音",
                    message_id=reply_id,
                    text=original_text,
                    mood=mood,
                    is_instant_wake=is_instant_wake,
                )
            return TTSResult(
                ok=False,
                latency_ms=self._elapsed_ms(started),
                provider_used=primary,
                fallback_used=True,
                message=f"{reason}，语音合成失败",
                message_id=reply_id,
                text=original_text,
                mood=mood,
                is_instant_wake=is_instant_wake,
            )
        if fallback == "edge_tts":
            try:
                sanitized = sanitize_for_tts(original_text, "edge_tts")
                path = await self._synthesize_edge(
                    sanitized,
                    runtime,
                    safe_id,
                )
            except Exception as exc:  # noqa: BLE001 - edge network failure
                logger.warning(
                    "Fallback edge_tts failed: %s",
                    type(exc).__name__,
                )
                return TTSResult(
                    ok=False,
                    latency_ms=self._elapsed_ms(started),
                    provider_used="edge_tts",
                    fallback_used=True,
                    message=f"{reason}，edge_tts 也失败",
                    message_id=reply_id,
                    text=original_text,
                    mood=mood,
                    is_instant_wake=is_instant_wake,
                )
            return self._success(
                path,
                "edge_tts",
                True,
                runtime,
                reply_id,
                original_text,
                mood,
                started,
                push_speaker,
                is_instant_wake,
                message=f"{reason}，已降级 edge_tts",
            )
        try:
            if fallback == "jingjing_qwen":
                path = await self._synthesize_qwen(
                    sanitize_for_tts(original_text, "jingjing_qwen"),
                    runtime,
                    safe_id,
                )
            else:
                path = await self._synthesize_breeze(
                    sanitize_for_tts(original_text, "jingjing_breeze"),
                    runtime,
                    safe_id,
                    mood,
                )
        except Exception as exc:  # noqa: BLE001 - never break chat
            if isinstance(exc, PrimaryTTSError) and exc.open_circuit:
                self._circuit_open_until = (
                    self._clock() + self._circuit_cooldown_sec
                )
            return TTSResult(
                ok=False,
                latency_ms=self._elapsed_ms(started),
                provider_used=fallback,
                fallback_used=True,
                message=f"{reason}，{fallback} 也失败",
                message_id=reply_id,
                text=original_text,
                mood=mood,
                is_instant_wake=is_instant_wake,
            )
        return self._success(
            path,
            fallback,
            True,
            runtime,
            reply_id,
            original_text,
            mood,
            started,
            push_speaker,
            is_instant_wake,
            message=f"{reason}，已切换 {fallback}",
        )

    def _success(
        self,
        path: Path,
        provider_used: str,
        fallback_used: bool,
        runtime: TTSRuntime,
        reply_id: str,
        text: str,
        mood: str,
        started: float,
        push_speaker: bool | None,
        is_instant_wake: bool,
        *,
        message: str = "语音合成成功",
    ) -> TTSResult:
        self.prune_cache()
        self._schedule_speaker_push(path, runtime, push_speaker)
        return TTSResult(
            ok=True,
            latency_ms=self._elapsed_ms(started),
            provider_used=provider_used,
            fallback_used=fallback_used,
            audio_url=self._audio_url(path),
            audio_path=str(path),
            message=message,
            message_id=reply_id,
            text=text,
            mood=mood,
            cached=False,
            is_instant_wake=is_instant_wake,
        )

    # ------------------------------------------------------------------
    # Cache
    # ------------------------------------------------------------------
    def _find_cached(self, safe_id: str) -> Path | None:
        for suffix in (".wav", ".mp3"):
            candidate = self._cache_dir / f"{safe_id}{suffix}"
            if candidate.is_file():
                return candidate
        return None

    def _infer_cached_provider(
        self,
        path: Path,
        primary: str,
    ) -> tuple[str, bool]:
        if path.suffix.lower() == ".mp3":
            if primary == "edge_tts":
                return "edge_tts", False
            return "edge_tts", True
        return (primary if primary.startswith("jingjing_") else "jingjing_breeze"), False

    def _audio_url(self, path: Path) -> str:
        return f"{AUDIO_URL_PREFIX}/{path.name}"

    def _write_atomic(self, path: Path, content: bytes) -> None:
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        try:
            temporary.write_bytes(content)
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                try:
                    temporary.unlink()
                except OSError:
                    pass

    def prune_cache(self) -> int:
        """Keep the newest 50 non-wake clips; wake_* clips are permanent."""
        if not self._cache_dir.is_dir():
            return 0
        files: list[Path] = []
        for candidate in self._cache_dir.iterdir():
            if candidate.is_file() and candidate.suffix.lower() in {".wav", ".mp3"}:
                files.append(candidate)
        regular = [
            item for item in files if not item.name.startswith(WAKE_PREFIX)
        ]
        regular.sort(key=lambda item: item.stat().st_mtime, reverse=True)
        removed = 0
        for item in regular[self._cache_keep :]:
            try:
                item.unlink()
                removed += 1
            except OSError:
                continue
        return removed

    @staticmethod
    def _safe_message_id(message_id: str) -> str:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", message_id).strip("._-")
        return (safe or "audio")[:120]

    @staticmethod
    def _elapsed_ms(started: float) -> int:
        return int(round((time.perf_counter() - started) * 1000))

    # ------------------------------------------------------------------
    # Circuit breaker and DND
    # ------------------------------------------------------------------
    def _circuit_is_open(self) -> bool:
        return self._clock() < self._circuit_open_until

    def _dnd_active(self) -> bool:
        if self._dnd_getter is None:
            return False
        try:
            value = self._dnd_getter()
        except Exception:  # noqa: BLE001 - DND is advisory
            return False
        if not value:
            return False
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return False
        if not isinstance(value, datetime):
            return False
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value > datetime.now(UTC)

    # ------------------------------------------------------------------
    # Camera speaker hook
    # ------------------------------------------------------------------
    def _schedule_speaker_push(
        self,
        path: Path,
        runtime: TTSRuntime,
        push_speaker: bool | None,
    ) -> None:
        enabled = runtime.speaker_enabled if push_speaker is None else push_speaker
        if self._closed or not enabled or self._hik_controller is None:
            return
        mode = str(getattr(self._hik_controller, "mode", "rtsp_only"))
        if mode == "rtsp_only":
            return
        task = asyncio.create_task(
            self._push_speaker(path),
            name="tts-camera-speaker",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        task.add_done_callback(self._log_background_failure)

    async def _push_speaker(self, path: Path) -> None:
        pipeline = self._audio_pipeline
        if pipeline is not None:
            pipeline.set_tts_playing(True)
        try:
            result = self._hik_controller.play_audio_file(path)
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001 - optional speaker path
            logger.warning(
                "Camera speaker playback failed: %s",
                type(exc).__name__,
            )
        finally:
            if pipeline is not None:
                pipeline.set_tts_playing(False)

    @staticmethod
    def _log_background_failure(task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is not None:
            logger.warning(
                "TTS background task failed: %s",
                type(exc).__name__,
            )

    # ------------------------------------------------------------------
    # Wake instant replies
    # ------------------------------------------------------------------
    async def _on_instant_reply(self, event: Any) -> None:
        payload = getattr(event, "payload", None)
        if self._closed:
            return
        if not isinstance(payload, Mapping):
            return
        if not payload.get("pure_wake", True):
            return
        runtime = await self._runtime_config()
        if not runtime.enabled or runtime.provider == "disabled":
            return
        wake_word = str(payload.get("wake_word") or "")
        matched = str(payload.get("matched") or "")
        text, mood = self._wake_reply(wake_word, matched)
        wake_key = self._wake_key(runtime, text, mood)
        cached = self._find_cached(wake_key)
        if cached is not None:
            provider_used, fallback_used = self._infer_cached_provider(
                cached,
                runtime.provider,
            )
            result = TTSResult(
                ok=True,
                latency_ms=0,
                provider_used=provider_used,
                fallback_used=fallback_used,
                audio_url=self._audio_url(cached),
                audio_path=str(cached),
                message="使用已缓存唤醒应答",
                message_id=wake_key,
                text=text,
                mood=mood,
                cached=True,
                is_instant_wake=True,
            )
            self._schedule_speaker_push(cached, runtime, None)
            await self._broadcast_audio_play(result)
            return
        if wake_key in self._pending_wake_keys:
            return
        self._pending_wake_keys.add(wake_key)
        task = asyncio.create_task(
            self._synthesize_wake_and_play(
                wake_key,
                text,
                mood,
                runtime,
            ),
            name="tts-wake-instant-reply",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        task.add_done_callback(self._log_background_failure)

    async def _synthesize_wake_and_play(
        self,
        wake_key: str,
        text: str,
        mood: str,
        runtime: TTSRuntime,
    ) -> None:
        del runtime
        try:
            result = await self.synthesize(
                text,
                message_id=wake_key,
                mood=mood,
                is_instant_wake=True,
            )
            if result.ok and result.audio_url:
                await self._broadcast_audio_play(result)
        finally:
            self._pending_wake_keys.discard(wake_key)

    def _wake_reply(self, wake_word: str, matched: str) -> tuple[str, str]:
        card = None
        if self._persona is not None:
            try:
                card = self._persona.card()
            except Exception:  # noqa: BLE001 - fall back to phrase
                card = None
        triggers = _get(card, "triggers")
        replies = _get(triggers, "wake_word_instant_replies") or {}
        candidates = [wake_word, matched, "default"]
        for candidate in candidates:
            entries = _get(replies, candidate) if candidate else None
            if entries:
                entry = entries[0]
                text = str(_get(entry, "text", "") or "").strip()
                mood = str(_get(entry, "mood", "normal") or "normal")
                if text:
                    return text, mood
        return WAKE_REPLY_FALLBACK, "normal"

    def _wake_key(
        self,
        runtime: TTSRuntime,
        text: str,
        mood: str,
    ) -> str:
        digest = hashlib.sha1(
            "|".join(
                (
                    runtime.provider,
                    runtime.fallback_provider,
                    runtime.base_url,
                    runtime.edge_voice,
                    text,
                    mood,
                )
            ).encode("utf-8", errors="replace")
        ).hexdigest()[:16]
        return f"{WAKE_PREFIX}{digest}"

    async def _broadcast_audio_play(self, result: TTSResult) -> None:
        if self._ws_manager is None or not result.audio_url:
            return
        try:
            await self._ws_manager.broadcast(
                "audio.play",
                {
                    "message_id": result.message_id,
                    "audio_url": result.audio_url,
                    "text": result.text,
                    "mood": result.mood,
                    "provider": result.provider_used,
                    "fallback_used": result.fallback_used,
                    "is_instant_wake": result.is_instant_wake,
                },
            )
        except Exception as exc:  # noqa: BLE001 - broadcast is best effort
            logger.warning(
                "TTS audio.play broadcast failed: %s",
                type(exc).__name__,
            )
