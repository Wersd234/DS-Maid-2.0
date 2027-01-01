"""T13 CPU-only wake-word, VAD, STT and echo-gated audio pipeline.

The pipeline consumes the 16 kHz / mono / s16le 20 ms PCM chunks emitted by
:class:`app.media.ezviz_stream.EzvizStreamService`, segments speech with a
CPU VAD, transcribes with a CPU STT backend and drives the wake-word /
follow-up state machine.  Heavy imports (``onnxruntime``, ``sherpa_onnx``,
``faster_whisper``, ``numpy``) are lazy so the module can be imported and unit
tested on a machine without the optional media stack.

No model weights are bundled in the repository or Docker image.  The default
model directory is ``/app/data/models/audio`` and is mounted from the host.
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import logging
import math
import queue
import re
import sys
import threading
import time
import wave
from array import array
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import httpx

from app.core.event_bus import EventBus

logger = logging.getLogger(__name__)

AUDIO_SAMPLE_RATE: Final[int] = 16000
AUDIO_SAMPLE_WIDTH: Final[int] = 2
AUDIO_FRAME_MS: Final[int] = 20
AUDIO_FRAME_BYTES: Final[int] = (
    AUDIO_SAMPLE_RATE * AUDIO_FRAME_MS // 1000 * AUDIO_SAMPLE_WIDTH
)
DEFAULT_WAKE_WORDS: Final[tuple[str, ...]] = (
    "大肥鱼",
    "小鲸鱼",
    "deepseek",
    "ds",
    "深汐",
)
DEFAULT_STT_BACKEND: Final[str] = "sensevoice_onnx"
DEFAULT_STT_MODEL_DIR: Final[str] = "/app/data/models/audio"
DEFAULT_VAD_SILENCE_MS: Final[int] = 800
DEFAULT_VAD_SPEECH_MIN_MS: Final[int] = 300
DEFAULT_MAX_SEGMENT_SEC: Final[float] = 15.0
DEFAULT_FOLLOWUP_WINDOW_SEC: Final[float] = 10.0
DEFAULT_ECHO_TAIL_MS: Final[int] = 500
DEFAULT_MAX_TTS_MUTE_SEC: Final[float] = 45.0
DEFAULT_VAD_BACKEND: Final[str] = "auto"
DEFAULT_QUEUE_MAXSIZE: Final[int] = 200

STATE_DISABLED: Final[str] = "disabled"
STATE_STANDBY: Final[str] = "standby"
STATE_SLEEPING: Final[str] = "sleeping"
STATE_LISTENING: Final[str] = "listening"
STATE_PROCESSING: Final[str] = "processing"
STATE_FOLLOWUP: Final[str] = "followup"
STATE_ECHO_MUTED: Final[str] = "echo_muted"

_TRIM_CHARS: Final[str] = (
    " \t\r\n"
    "!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~"
    "，。！？、；：“”‘’（）【】《》〈〉…—·～"
)

# Canonical wake words and their common Chinese/English homophone variants.
_WAKE_VARIANTS: Final[dict[str, tuple[str, ...]]] = {
    "大肥鱼": ("大肥鱼", "大飞鱼", "大非鱼", "大胖鱼"),
    "小鲸鱼": ("小鲸鱼", "小金鱼", "小京鱼", "小今鱼"),
    "deepseek": ("deepseek", "deep seek"),
    "ds": ("ds", "d s"),
    "深汐": ("深汐", "深溪", "深西", "深希"),
}


def _build_variant_to_owner() -> dict[str, str]:
    mapping: dict[str, str] = {}
    for owner, variants in _WAKE_VARIANTS.items():
        for variant in variants:
            mapping[variant.lower()] = owner
    return mapping


_VARIANT_TO_OWNER: Final[dict[str, str]] = _build_variant_to_owner()


def _normalise_stt_backend(value: str) -> str:
    normalized = value.strip().lower()
    if normalized in ("sensevoice", "sensevoice_onnx", "sensevoice-small"):
        return "sensevoice_onnx"
    if normalized in ("faster_whisper", "faster-whisper", "whisper"):
        return "faster_whisper"
    if normalized in (
        "openai_whisper_api",
        "openai_whisper",
        "whisper_api",
        "http",
    ):
        return "openai_whisper_api"
    return normalized or DEFAULT_STT_BACKEND


def _clamp_int(
    value: Any,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _clamp_float(
    value: Any,
    *,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


@dataclass(frozen=True, slots=True)
class AudioPipelineConfig:
    """Runtime configuration for the local wake-word audio pipeline."""

    enabled: bool = False
    wake_words: tuple[str, ...] = DEFAULT_WAKE_WORDS
    wake_sensitivity: float = 0.6
    stt_backend: str = DEFAULT_STT_BACKEND
    stt_model_dir: str = DEFAULT_STT_MODEL_DIR
    stt_api_url: str = ""
    vad_silence_ms: int = DEFAULT_VAD_SILENCE_MS
    vad_speech_min_ms: int = DEFAULT_VAD_SPEECH_MIN_MS
    followup_window_sec: float = DEFAULT_FOLLOWUP_WINDOW_SEC
    echo_tail_ms: int = DEFAULT_ECHO_TAIL_MS
    max_tts_mute_sec: float = DEFAULT_MAX_TTS_MUTE_SEC
    max_segment_sec: float = DEFAULT_MAX_SEGMENT_SEC
    vad_backend: str = DEFAULT_VAD_BACKEND

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        enabled: bool | None = None,
    ) -> AudioPipelineConfig:
        raw_words = raw.get("wake_words")
        if isinstance(raw_words, (list, tuple)):
            words = tuple(
                str(word).strip()
                for word in raw_words
                if str(word).strip()
            )
        else:
            words = DEFAULT_WAKE_WORDS
        backend_raw = str(raw.get("stt_backend") or "").strip()
        provider_raw = str(raw.get("stt_provider") or "").strip()
        backend = _normalise_stt_backend(backend_raw or provider_raw)
        enabled_value = (
            bool(enabled)
            if enabled is not None
            else bool(raw.get("enabled", False))
        )
        echo_raw = raw.get("echo_tail_ms", raw.get("echo_gate_ms", 500))
        return cls(
            enabled=enabled_value,
            wake_words=words,
            wake_sensitivity=_clamp_float(
                raw.get("wake_sensitivity"),
                default=0.6,
                minimum=0.0,
                maximum=1.0,
            ),
            stt_backend=backend,
            stt_model_dir=(
                str(raw.get("stt_model_dir") or "").strip()
                or DEFAULT_STT_MODEL_DIR
            ),
            stt_api_url=str(raw.get("stt_api_url") or "").strip(),
            vad_silence_ms=_clamp_int(
                raw.get("vad_silence_ms"),
                default=DEFAULT_VAD_SILENCE_MS,
                minimum=100,
                maximum=5000,
            ),
            vad_speech_min_ms=_clamp_int(
                raw.get("vad_speech_min_ms"),
                default=DEFAULT_VAD_SPEECH_MIN_MS,
                minimum=0,
                maximum=2000,
            ),
            followup_window_sec=_clamp_float(
                raw.get("followup_window_sec"),
                default=DEFAULT_FOLLOWUP_WINDOW_SEC,
                minimum=0.5,
                maximum=120.0,
            ),
            echo_tail_ms=_clamp_int(
                echo_raw,
                default=DEFAULT_ECHO_TAIL_MS,
                minimum=0,
                maximum=5000,
            ),
            max_tts_mute_sec=_clamp_float(
                raw.get("max_tts_mute_sec"),
                default=DEFAULT_MAX_TTS_MUTE_SEC,
                minimum=1.0,
                maximum=600.0,
            ),
            max_segment_sec=_clamp_float(
                raw.get("max_segment_sec"),
                default=DEFAULT_MAX_SEGMENT_SEC,
                minimum=1.0,
                maximum=60.0,
            ),
            vad_backend=(
                str(raw.get("vad_backend") or "").strip().lower()
                or DEFAULT_VAD_BACKEND
            ),
        )


@dataclass(frozen=True, slots=True)
class WakeMatch:
    """Result of looking for a wake word in one transcript."""

    wake_word: str
    matched: str
    remainder: str
    pure_wake: bool


def _variant_pattern(variant: str) -> re.Pattern[str]:
    escaped = re.escape(variant.strip().lower())
    escaped = escaped.replace(r"\ ", r"\s*")
    if re.search(r"[a-z0-9]", variant.lower()):
        return re.compile(
            rf"(?<![a-z0-9]){escaped}(?![a-z0-9])",
            re.IGNORECASE,
        )
    return re.compile(escaped, re.IGNORECASE)


class WakeWordMatcher:
    """Case-insensitive matcher with common homophone tolerance."""

    def __init__(self, wake_words: Sequence[str]) -> None:
        self._patterns: list[tuple[re.Pattern[str], str]] = []
        seen: set[tuple[str, str]] = set()
        for raw_word in wake_words:
            configured = str(raw_word).strip()
            if not configured:
                continue
            lowered = configured.lower()
            variants = {lowered}
            owner = _VARIANT_TO_OWNER.get(lowered)
            if owner is not None:
                variants.add(owner)
                variants.update(
                    variant.lower()
                    for variant in _WAKE_VARIANTS[owner]
                )
            if lowered in _WAKE_VARIANTS:
                variants.update(
                    variant.lower()
                    for variant in _WAKE_VARIANTS[lowered]
                )
            for variant in variants:
                variant = variant.strip()
                if not variant:
                    continue
                key = (variant, configured)
                if key in seen:
                    continue
                seen.add(key)
                self._patterns.append(
                    (_variant_pattern(variant), configured)
                )

    def match(self, text: str) -> WakeMatch | None:
        best: tuple[int, int, str] | None = None
        for pattern, configured in self._patterns:
            found = pattern.search(text)
            if found is None:
                continue
            start = found.start()
            end = found.end()
            if (
                best is None
                or start < best[0]
                or (start == best[0] and end > best[1])
            ):
                best = (start, end, configured)
        if best is None:
            return None
        start, end, configured = best
        remainder = text[end:].strip(_TRIM_CHARS)
        matched = text[start:end]
        return WakeMatch(
            wake_word=configured,
            matched=matched,
            remainder=remainder,
            pure_wake=not remainder,
        )


def match_wake_word(
    text: str,
    wake_words: Sequence[str],
) -> WakeMatch | None:
    """Convenience wrapper used by tests and small integrations."""
    return WakeWordMatcher(wake_words).match(text)


@dataclass(slots=True)
class SegmentResult:
    """Result of feeding one PCM chunk to :class:`VADSegmenter`."""

    started: bool = False
    completed: bool = False
    segment: bytes | None = None
    active: bool = False


class EnergyVAD:
    """Adaptive RMS VAD used when Silero is unavailable."""

    def __init__(
        self,
        *,
        sensitivity: float = 0.6,
        initial_floor: float = 200.0,
        min_threshold: float = 280.0,
    ) -> None:
        self._sensitivity = max(0.0, min(1.0, float(sensitivity)))
        self._start_multiplier = 4.0 - 2.0 * self._sensitivity
        self._stop_multiplier = 2.2 - 1.0 * self._sensitivity
        self._noise_floor = max(1.0, float(initial_floor))
        self._min_threshold = max(1.0, float(min_threshold))
        self._speaking = False

    @staticmethod
    def _rms(pcm: bytes) -> float:
        usable = len(pcm) - (len(pcm) % 2)
        if usable <= 0:
            return 0.0
        samples = array("h")
        samples.frombytes(pcm[:usable])
        if sys.byteorder != "little":
            samples.byteswap()
        if not samples:
            return 0.0
        total = 0
        for sample in samples:
            total += sample * sample
        return math.sqrt(total / len(samples))

    def is_speech(self, pcm: bytes) -> bool:
        rms = self._rms(pcm)
        if not self._speaking:
            start_threshold = max(
                self._noise_floor * self._start_multiplier,
                self._min_threshold,
            )
            if rms >= start_threshold:
                self._speaking = True
                return True
            self._noise_floor = max(
                1.0,
                0.95 * self._noise_floor + 0.05 * rms,
            )
            return False
        stop_threshold = max(
            self._noise_floor * self._stop_multiplier,
            self._min_threshold * 0.5,
        )
        if rms >= stop_threshold:
            return True
        self._speaking = False
        self._noise_floor = max(
            1.0,
            0.95 * self._noise_floor + 0.05 * rms,
        )
        return False

    def reset(self) -> None:
        self._speaking = False


class SileroVAD:
    """Optional Silero ONNX VAD wrapper (CPUExecutionProvider only)."""

    _WINDOW_SAMPLES = 512

    def __init__(
        self,
        model_path: Path,
        *,
        sample_rate: int = AUDIO_SAMPLE_RATE,
    ) -> None:
        self._model_path = model_path
        self._sample_rate = sample_rate
        self._session: Any | None = None
        self._np: Any | None = None
        self._input_names: set[str] = set()
        self._is_v5 = False
        self._state: Any | None = None
        self._h: Any | None = None
        self._c: Any | None = None
        self._sr: Any | None = None
        self._buffer = bytearray()
        self._last_result = False

    def prewarm(self) -> None:
        self._ensure_loaded()

    def _ensure_loaded(self) -> None:
        if self._session is not None:
            return
        import numpy as np
        import onnxruntime as ort

        options = ort.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        self._session = ort.InferenceSession(
            str(self._model_path),
            sess_options=options,
            providers=["CPUExecutionProvider"],
        )
        self._np = np
        self._input_names = {
            item.name for item in self._session.get_inputs()
        }
        self._is_v5 = "state" in self._input_names
        if self._is_v5:
            self._state = np.zeros(
                (2, 1, 128),
                dtype=np.float32,
            )
            self._sr = np.array(self._sample_rate, dtype=np.int64)
        else:
            self._h = np.zeros((2, 1, 64), dtype=np.float32)
            self._c = np.zeros((2, 1, 64), dtype=np.float32)

    def _infer(self, window: bytes) -> float:
        self._ensure_loaded()
        np = self._np
        session = self._session
        if np is None or session is None:
            return 0.0
        audio = np.frombuffer(window, dtype="<i2").astype(
            np.float32
        ) / 32768.0
        audio = audio.reshape(1, -1)
        if self._is_v5:
            feeds: dict[str, Any] = {
                "input": audio,
                "state": self._state,
            }
            if "sr" in self._input_names:
                feeds["sr"] = self._sr
            outputs = session.run(None, feeds)
            probability = float(outputs[0].reshape(-1)[0])
            if len(outputs) > 1:
                self._state = outputs[1]
            return probability
        feeds = {
            "input": audio,
            "h": self._h,
            "c": self._c,
        }
        outputs = session.run(None, feeds)
        probability = float(outputs[0].reshape(-1)[0])
        if len(outputs) > 1:
            self._h = outputs[1]
        if len(outputs) > 2:
            self._c = outputs[2]
        return probability

    def is_speech(self, pcm: bytes) -> bool:
        self._buffer.extend(pcm)
        window_bytes = self._WINDOW_SAMPLES * AUDIO_SAMPLE_WIDTH
        if len(self._buffer) < window_bytes:
            return self._last_result
        window = bytes(self._buffer[:window_bytes])
        del self._buffer[:window_bytes]
        probability = self._infer(window)
        self._last_result = probability >= 0.5
        return self._last_result

    def reset(self) -> None:
        if self._np is not None:
            if self._is_v5:
                self._state = self._np.zeros(
                    (2, 1, 128),
                    dtype=self._np.float32,
                )
            else:
                self._h = self._np.zeros(
                    (2, 1, 64),
                    dtype=self._np.float32,
                )
                self._c = self._np.zeros(
                    (2, 1, 64),
                    dtype=self._np.float32,
                )
        self._buffer.clear()
        self._last_result = False


class VADSegmenter:
    """Turn a stream of 20 ms PCM chunks into bounded speech segments."""

    def __init__(
        self,
        vad: Any,
        *,
        speech_min_ms: int = DEFAULT_VAD_SPEECH_MIN_MS,
        silence_ms: int = DEFAULT_VAD_SILENCE_MS,
        max_segment_sec: float = DEFAULT_MAX_SEGMENT_SEC,
        sample_rate: int = AUDIO_SAMPLE_RATE,
    ) -> None:
        self._vad = vad
        self._speech_min_ms = max(0, int(speech_min_ms))
        self._silence_ms = max(0, int(silence_ms))
        self._max_segment_ms = max(1, int(max_segment_sec * 1000))
        self._sample_rate = max(1, int(sample_rate))
        self._active = False
        self._buffer = bytearray()
        self._speech_ms = 0.0
        self._silence_ms_acc = 0.0
        self._total_ms = 0.0

    @property
    def active(self) -> bool:
        return self._active

    def feed(self, pcm: bytes) -> SegmentResult:
        if not pcm:
            return SegmentResult(active=self._active)
        duration_ms = (
            (len(pcm) // AUDIO_SAMPLE_WIDTH)
            * 1000.0
            / self._sample_rate
        )
        is_speech = bool(self._vad.is_speech(pcm))
        if not self._active:
            if not is_speech:
                return SegmentResult(active=False)
            self._active = True
            self._buffer = bytearray(pcm)
            self._speech_ms = duration_ms
            self._silence_ms_acc = 0.0
            self._total_ms = duration_ms
            return SegmentResult(
                started=True,
                active=True,
            )
        self._buffer.extend(pcm)
        self._total_ms += duration_ms
        if is_speech:
            self._speech_ms += duration_ms
            self._silence_ms_acc = 0.0
        else:
            self._silence_ms_acc += duration_ms
        if self._total_ms >= self._max_segment_ms:
            segment = self._take_segment()
            return SegmentResult(
                completed=True,
                segment=segment,
                active=False,
            )
        if self._silence_ms_acc >= self._silence_ms:
            segment = self._take_segment()
            return SegmentResult(
                completed=True,
                segment=segment,
                active=False,
            )
        return SegmentResult(active=True)

    def _take_segment(self) -> bytes | None:
        segment = (
            bytes(self._buffer)
            if self._speech_ms >= self._speech_min_ms
            else None
        )
        self.reset()
        return segment

    def reset(self) -> None:
        self._active = False
        self._buffer.clear()
        self._speech_ms = 0.0
        self._silence_ms_acc = 0.0
        self._total_ms = 0.0
        self._vad.reset()


class STTBackend:
    """Minimal duck-typed interface implemented by the CPU backends."""

    name: str = "null"

    @property
    def model_ready(self) -> bool:
        return False

    @property
    def status_detail(self) -> str:
        return ""

    def transcribe(self, pcm: bytes) -> str:
        raise NotImplementedError

    def close(self) -> None:
        return None


class NullSTT(STTBackend):
    """Safe placeholder used when the configured backend is unavailable."""

    def __init__(self, name: str = "null") -> None:
        self.name = name

    @property
    def model_ready(self) -> bool:
        return False

    @property
    def status_detail(self) -> str:
        return f"unknown or unavailable STT backend {self.name!r}"

    def transcribe(self, pcm: bytes) -> str:
        del pcm
        return ""


def _has_module(name: str) -> bool:
    try:
        return importlib.util.find_spec(name) is not None
    except (ImportError, ValueError):
        return False


def _find_sensevoice_files(
    model_dir: Path,
) -> tuple[Path, Path] | None:
    if not model_dir.is_dir():
        return None
    tokens = next(model_dir.rglob("tokens.txt"), None)
    if tokens is None:
        return None
    candidates = sorted(
        path
        for path in model_dir.rglob("*.onnx")
        if "silero" not in path.name.lower()
    )
    if not candidates:
        return None
    preferred = next(
        (
            path
            for path in candidates
            if "int8" in path.name.lower()
        ),
        candidates[0],
    )
    return preferred, tokens


def _find_faster_whisper_model(model_dir: Path) -> Path | None:
    if not model_dir.is_dir():
        return None
    for model_bin in model_dir.rglob("model.bin"):
        if (model_bin.parent / "config.json").is_file():
            return model_bin.parent
    return None


def _find_silero_model(model_dir: Path) -> Path | None:
    if not model_dir.is_dir():
        return None
    for name in ("silero_vad.onnx", "silero_vad_v5.onnx"):
        found = next(model_dir.rglob(name), None)
        if found is not None:
            return found
    return None


class SenseVoiceOnnxSTT(STTBackend):
    """sherpa-onnx SenseVoiceSmall int8 CPU backend."""

    name = "sensevoice_onnx"

    def __init__(self, model_dir: str) -> None:
        self._model_dir = Path(model_dir)
        self._files = _find_sensevoice_files(self._model_dir)
        self._recognizer: Any | None = None
        self._load_failed = False

    @property
    def model_ready(self) -> bool:
        if self._load_failed or self._files is None:
            return False
        return _has_module("sherpa_onnx")

    @property
    def status_detail(self) -> str:
        if self._load_failed:
            return "SenseVoice model load failed"
        if self._files is None:
            return "SenseVoice model files are missing"
        if not _has_module("sherpa_onnx"):
            return "sherpa-onnx is not installed"
        return ""

    def _ensure_loaded(self) -> Any:
        if self._recognizer is not None:
            return self._recognizer
        if self._files is None:
            raise RuntimeError("SenseVoice model files are missing")
        if not _has_module("sherpa_onnx"):
            raise RuntimeError("sherpa-onnx is not installed")
        import sherpa_onnx

        model_path, tokens_path = self._files
        kwargs: dict[str, Any] = {
            "model": str(model_path),
            "tokens": str(tokens_path),
            "num_threads": 2,
            "use_itn": True,
            "debug": False,
            "provider": "cpu",
        }
        try:
            recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                **kwargs
            )
        except TypeError:
            kwargs.pop("provider", None)
            recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                **kwargs
            )
        self._recognizer = recognizer
        return recognizer

    def transcribe(self, pcm: bytes) -> str:
        try:
            recognizer = self._ensure_loaded()
        except Exception as exc:  # noqa: BLE001 - model load isolation
            self._load_failed = True
            raise RuntimeError(
                "SenseVoice model could not be loaded"
                f" ({type(exc).__name__})"
            ) from exc
        try:
            import numpy as np

            samples = np.frombuffer(pcm, dtype="<i2").astype(
                np.float32
            ) / 32768.0
            stream = recognizer.create_stream()
            stream.accept_waveform(AUDIO_SAMPLE_RATE, samples)
            recognizer.decode_stream(stream)
            return str(stream.result.text or "").strip()
        except Exception as exc:  # noqa: BLE001 - transcription isolation
            raise RuntimeError(
                "SenseVoice transcription failed"
                f" ({type(exc).__name__})"
            ) from exc

    def close(self) -> None:
        self._recognizer = None


class FasterWhisperSTT(STTBackend):
    """faster-whisper CPU int8 backend."""

    name = "faster_whisper"

    def __init__(self, model_dir: str) -> None:
        self._model_dir = Path(model_dir)
        self._model_path = _find_faster_whisper_model(self._model_dir)
        self._model: Any | None = None
        self._load_failed = False

    @property
    def model_ready(self) -> bool:
        if self._load_failed or self._model_path is None:
            return False
        return _has_module("faster_whisper")

    @property
    def status_detail(self) -> str:
        if self._load_failed:
            return "faster-whisper model load failed"
        if self._model_path is None:
            return "faster-whisper model files are missing"
        if not _has_module("faster_whisper"):
            return "faster-whisper is not installed"
        return ""

    def _ensure_loaded(self) -> Any:
        if self._model is not None:
            return self._model
        if self._model_path is None:
            raise RuntimeError("faster-whisper model files are missing")
        if not _has_module("faster_whisper"):
            raise RuntimeError("faster-whisper is not installed")
        from faster_whisper import WhisperModel

        self._model = WhisperModel(
            str(self._model_path),
            device="cpu",
            compute_type="int8",
            cpu_threads=4,
        )
        return self._model

    def transcribe(self, pcm: bytes) -> str:
        try:
            model = self._ensure_loaded()
        except Exception as exc:  # noqa: BLE001 - model load isolation
            self._load_failed = True
            raise RuntimeError(
                "faster-whisper model could not be loaded"
                f" ({type(exc).__name__})"
            ) from exc
        try:
            import numpy as np

            samples = np.frombuffer(pcm, dtype="<i2").astype(
                np.float32
            ) / 32768.0
            segments, _info = model.transcribe(
                samples,
                language=None,
                beam_size=1,
                vad_filter=False,
            )
            return "".join(
                str(segment.text or "") for segment in segments
            ).strip()
        except Exception as exc:  # noqa: BLE001 - transcription isolation
            raise RuntimeError(
                "faster-whisper transcription failed"
                f" ({type(exc).__name__})"
            ) from exc

    def close(self) -> None:
        self._model = None


class OpenAIWhisperAPI(STTBackend):
    """OpenAI-compatible LAN STT HTTP backend."""

    name = "openai_whisper_api"

    def __init__(self, api_url: str) -> None:
        self._api_url = api_url.strip()

    @property
    def model_ready(self) -> bool:
        return bool(self._api_url)

    @property
    def status_detail(self) -> str:
        if not self._api_url:
            return "stt_api_url is not configured"
        return ""

    def _endpoint(self) -> str:
        base = self._api_url.rstrip("/")
        if base.endswith("/audio/transcriptions"):
            return base
        if base.endswith("/v1"):
            return f"{base}/audio/transcriptions"
        return f"{base}/v1/audio/transcriptions"

    def transcribe(self, pcm: bytes) -> str:
        if not self._api_url:
            raise RuntimeError("STT API URL is not configured")
        buffer = io.BytesIO()
        with wave.open(buffer, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(AUDIO_SAMPLE_WIDTH)
            wav.setframerate(AUDIO_SAMPLE_RATE)
            wav.writeframes(pcm)
        try:
            with httpx.Client(timeout=20.0) as client:
                response = client.post(
                    self._endpoint(),
                    files={
                        "file": (
                            "audio.wav",
                            buffer.getvalue(),
                            "audio/wav",
                        )
                    },
                    data={
                        "model": "whisper-1",
                        "response_format": "json",
                    },
                )
            if response.status_code != 200:
                raise RuntimeError(
                    f"STT API HTTP {response.status_code}"
                )
            payload = response.json()
            if isinstance(payload, Mapping):
                return str(payload.get("text") or "").strip()
            return ""
        except Exception as exc:  # noqa: BLE001 - remote backend isolation
            raise RuntimeError(
                f"STT API request failed ({type(exc).__name__})"
            ) from exc

    def close(self) -> None:
        return None


def create_stt_backend(config: AudioPipelineConfig) -> STTBackend:
    backend = _normalise_stt_backend(config.stt_backend)
    if backend == "sensevoice_onnx":
        return SenseVoiceOnnxSTT(config.stt_model_dir)
    if backend == "faster_whisper":
        return FasterWhisperSTT(config.stt_model_dir)
    if backend == "openai_whisper_api":
        return OpenAIWhisperAPI(config.stt_api_url)
    logger.warning("Unknown STT backend %r; staying in standby", backend)
    return NullSTT(backend)


def _create_vad(config: AudioPipelineConfig) -> Any:
    if config.vad_backend in ("auto", "silero"):
        if _has_module("onnxruntime"):
            model = _find_silero_model(Path(config.stt_model_dir))
            if model is not None:
                try:
                    return SileroVAD(model)
                except Exception as exc:  # noqa: BLE001 - optional backend
                    logger.warning(
                        "Silero VAD could not be initialised (%s); "
                        "using RMS VAD",
                        type(exc).__name__,
                    )
            elif config.vad_backend == "silero":
                logger.warning(
                    "Silero VAD model was not found; using RMS VAD"
                )
        elif config.vad_backend == "silero":
            logger.warning(
                "onnxruntime is not installed; using RMS VAD"
            )
    return EnergyVAD(sensitivity=config.wake_sensitivity)


def _ignore_future_exception(future: asyncio.Future[Any]) -> None:
    try:
        future.exception()
    except (asyncio.CancelledError, Exception):
        pass


class AudioPipeline:
    """Echo-gated wake-word / VAD / CPU STT pipeline."""

    def __init__(
        self,
        *,
        stream_service: Any = None,
        orchestrator: Any = None,
        event_bus: EventBus | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        stt_backend: Any | None = None,
        vad: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
        event_publisher: (
            Callable[[str, dict[str, Any]], Any] | None
        ) = None,
        turn_scheduler: Callable[[str], Any] | None = None,
        instant_reply_hook: (
            Callable[[dict[str, Any]], Any] | None
        ) = None,
        queue_maxsize: int = DEFAULT_QUEUE_MAXSIZE,
        max_tts_mute_sec: float | None = None,
    ) -> None:
        self._stream_service = stream_service
        self._orchestrator = orchestrator
        self._event_bus = event_bus
        self._loop = loop
        self._injected_stt = stt_backend
        self._injected_vad = vad
        self._clock = clock
        self._event_publisher = event_publisher
        self._turn_scheduler = turn_scheduler
        self._instant_reply_hook = instant_reply_hook
        self._active_playback_getter: Callable[[], bool] | None = None
        self._max_tts_mute_sec_override = (
            None
            if max_tts_mute_sec is None
            else max(0.1, float(max_tts_mute_sec))
        )

        self._config = AudioPipelineConfig()
        self._matcher = WakeWordMatcher(self._config.wake_words)
        self._stt_backend: Any | None = None
        self._backend_name = DEFAULT_STT_BACKEND
        self._model_ready = False
        self._vad: Any | None = None
        self._segmenter: VADSegmenter | None = None
        self._vad_prepared = False
        self._audio_callback = self._on_pcm
        self._stream_attached = False

        self._queue: queue.Queue[bytes] = queue.Queue(
            maxsize=max(1, int(queue_maxsize))
        )
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lifecycle_lock = threading.Lock()
        self._lock = threading.RLock()

        self._state = STATE_DISABLED
        self._state_before_echo = STATE_DISABLED
        self._tts_playing = False
        self._tts_started_at: float | None = None
        self._echo_ended_at: float | None = None
        self._followup_deadline = 0.0
        self._followup_capture = False
        self._vad_reset_pending = False
        self._last_error: str | None = None

    # ------------------------------------------------------------------
    # Public lifecycle and status
    # ------------------------------------------------------------------
    def set_event_loop(
        self,
        loop: asyncio.AbstractEventLoop | None,
    ) -> None:
        self._loop = loop

    @property
    def enabled(self) -> bool:
        return bool(self._config.enabled)

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def max_tts_mute_sec(self) -> float:
        override = self._max_tts_mute_sec_override
        if override is not None:
            return override
        return float(self._config.max_tts_mute_sec)

    def set_active_playback_getter(
        self,
        getter: Callable[[], bool] | None,
    ) -> None:
        """Register a callback reporting whether a client is still playing."""
        self._active_playback_getter = getter

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "enabled": bool(self._config.enabled),
                "state": self._state,
                "stt_backend": self._backend_name,
                "model_ready": bool(self._model_ready),
            }

    def start(
        self,
        config: AudioPipelineConfig | None = None,
    ) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._start_unlocked(config)

    def stop(self, timeout: float = 5.0) -> None:
        with self._lifecycle_lock:
            self._stop_unlocked(timeout=timeout)

    def reload(self, config: AudioPipelineConfig) -> None:
        with self._lifecycle_lock:
            self._stop_unlocked()
            if config.enabled and not self._has_active_playback_clients():
                with self._lock:
                    self._tts_playing = False
                    self._tts_started_at = None
                    self._echo_ended_at = None
                    self._vad_reset_pending = True
            self._start_unlocked(config)

    def _has_active_playback_clients(self) -> bool:
        getter = self._active_playback_getter
        if getter is None:
            return False
        try:
            return bool(getter())
        except Exception as exc:  # noqa: BLE001 - reload must not fail
            logger.warning(
                "Audio pipeline playback activity probe failed (%s); "
                "treating client playback as inactive",
                type(exc).__name__,
            )
            return False

    async def astop(self, timeout: float = 5.0) -> None:
        await asyncio.to_thread(self.stop, timeout)

    async def areload(self, config: AudioPipelineConfig) -> None:
        await asyncio.to_thread(self.reload, config)

    def wait_until_idle(self, timeout: float = 2.0) -> bool:
        """Wait until all queued PCM chunks have been processed."""
        done = threading.Event()

        def _join() -> None:
            self._queue.join()
            done.set()

        thread = threading.Thread(
            target=_join,
            name="audio-idle-wait",
            daemon=True,
        )
        thread.start()
        return done.wait(timeout)

    def wait_for_state(self, state: str, timeout: float = 2.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.state == state:
                return True
            time.sleep(0.02)
        return self.state == state

    # ------------------------------------------------------------------
    # Audio input, echo gate and external control
    # ------------------------------------------------------------------
    def _on_pcm(self, pcm: bytes) -> None:
        self.push_pcm(pcm)

    def push_pcm(self, pcm: bytes) -> None:
        if not pcm or self._stop_event.is_set():
            return
        now = self._clock()
        with self._lock:
            if not self._config.enabled or not self._model_ready:
                return
            if self._gate_active_locked(now):
                return
        try:
            self._queue.put_nowait(pcm)
        except queue.Full:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                pass
            else:
                self._queue.task_done()
            try:
                self._queue.put_nowait(pcm)
            except queue.Full:
                pass

    def set_tts_playing(self, playing: bool) -> None:
        now = self._clock()
        with self._lock:
            if playing:
                if self._state not in (
                    STATE_DISABLED,
                    STATE_STANDBY,
                    STATE_ECHO_MUTED,
                ):
                    self._state_before_echo = self._state
                self._tts_playing = True
                self._tts_started_at = now
                self._echo_ended_at = None
                self._vad_reset_pending = True
                if self._config.enabled and self._model_ready:
                    self._state = STATE_ECHO_MUTED
            else:
                self._tts_playing = False
                self._tts_started_at = None
                self._echo_ended_at = now

    def clear_echo_gate(self) -> None:
        now = self._clock()
        with self._lock:
            self._tts_playing = False
            self._tts_started_at = None
            self._echo_ended_at = None
            self._vad_reset_pending = True
            if self._state == STATE_ECHO_MUTED:
                self._restore_state_locked(now)

    # ------------------------------------------------------------------
    # Lifecycle internals
    # ------------------------------------------------------------------
    def _start_unlocked(
        self,
        config: AudioPipelineConfig | None,
    ) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        if config is not None:
            self._config = config
        self._stop_event.clear()
        self._drain_queue()
        self._stt_backend = self._resolve_stt_backend()
        self._backend_name = str(
            getattr(
                self._stt_backend,
                "name",
                self._config.stt_backend,
            )
        )
        self._model_ready = bool(
            getattr(self._stt_backend, "model_ready", False)
        )
        self._vad = (
            self._injected_vad
            if self._injected_vad is not None
            else _create_vad(self._config)
        )
        self._segmenter = self._make_segmenter()
        self._vad_prepared = False
        self._matcher = WakeWordMatcher(self._config.wake_words)
        self._followup_deadline = 0.0
        self._followup_capture = False
        self._vad_reset_pending = False
        if self._config.enabled and not self._model_ready:
            ready_detail = (
                getattr(self._stt_backend, "status_detail", "")
                or (
                    "stt_api_url is not configured"
                    if self._backend_name == "openai_whisper_api"
                    else f"model_dir={self._config.stt_model_dir}"
                )
            )
            logger.warning(
                "Audio pipeline standby: STT backend %s is not ready (%s)",
                self._backend_name,
                ready_detail,
            )
        with self._lock:
            if not self._config.enabled:
                self._state = STATE_DISABLED
            elif not self._model_ready:
                self._state = STATE_STANDBY
            else:
                self._state = STATE_SLEEPING
            self._state_before_echo = self._state
            if (
                self._state in (STATE_SLEEPING, STATE_FOLLOWUP)
                and self._gate_active_locked(self._clock())
            ):
                self._state_before_echo = self._state
                self._state = STATE_ECHO_MUTED
                self._vad_reset_pending = True
        self._attach_stream()
        thread = threading.Thread(
            target=self._worker_loop,
            name="audio-pipeline",
            daemon=True,
        )
        self._thread = thread
        thread.start()

    def _stop_unlocked(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._detach_stream()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if thread is not None and thread.is_alive():
            logger.warning(
                "Audio pipeline worker did not stop within %.1fs",
                timeout,
            )
        else:
            self._thread = None
        with self._lock:
            self._state = STATE_DISABLED
            self._followup_capture = False
        if thread is None or not thread.is_alive():
            self._drain_queue()

    def _resolve_stt_backend(self) -> Any:
        if self._injected_stt is not None:
            return self._injected_stt
        try:
            return create_stt_backend(self._config)
        except Exception as exc:  # noqa: BLE001 - backend isolation
            logger.warning(
                "STT backend could not be initialised (%s); "
                "staying in standby",
                type(exc).__name__,
            )
            return NullSTT(self._config.stt_backend)

    def _make_segmenter(self) -> VADSegmenter:
        assert self._vad is not None
        return VADSegmenter(
            self._vad,
            speech_min_ms=self._config.vad_speech_min_ms,
            silence_ms=self._config.vad_silence_ms,
            max_segment_sec=self._config.max_segment_sec,
        )

    def _attach_stream(self) -> None:
        if self._stream_service is None or self._stream_attached:
            return
        add = getattr(
            self._stream_service,
            "add_audio_callback",
            None,
        )
        if callable(add):
            add(self._audio_callback)
            self._stream_attached = True

    def _detach_stream(self) -> None:
        if self._stream_service is None or not self._stream_attached:
            return
        remove = getattr(
            self._stream_service,
            "remove_audio_callback",
            None,
        )
        if callable(remove):
            remove(self._audio_callback)
        self._stream_attached = False

    def _drain_queue(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                return
            else:
                self._queue.task_done()

    # ------------------------------------------------------------------
    # Worker thread
    # ------------------------------------------------------------------
    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            now = self._clock()
            with self._lock:
                enabled = self._config.enabled
                ready = self._model_ready
                gate = self._gate_active_locked(now)
            if not enabled or not ready:
                with self._lock:
                    self._state = (
                        STATE_DISABLED if not enabled else STATE_STANDBY
                    )
                    self._followup_capture = False
                self._drain_queue()
                self._stop_event.wait(0.05)
                continue
            if gate:
                self._enter_echo_muted()
                self._drain_queue()
                self._stop_event.wait(0.02)
                continue
            if not self._vad_prepared:
                self._prepare_vad()
                self._vad_prepared = True
            with self._lock:
                reset_pending = self._vad_reset_pending
                self._vad_reset_pending = False
            if reset_pending:
                self._reset_segmenter()
            self._leave_echo_muted_if_needed()
            self._expire_followup()
            try:
                pcm = self._queue.get(timeout=0.05)
            except queue.Empty:
                continue
            try:
                if self._stop_event.is_set():
                    continue
                if self._gate_active() or not self._is_ready():
                    self._reset_segmenter()
                    continue
                self._process_pcm(pcm)
            finally:
                self._queue.task_done()

    def _prepare_vad(self) -> None:
        vad = self._vad
        prewarm = getattr(vad, "prewarm", None)
        if not callable(prewarm):
            return
        try:
            prewarm()
        except Exception as exc:  # noqa: BLE001 - optional Silero VAD
            logger.warning(
                "Silero VAD unavailable (%s); falling back to RMS VAD",
                type(exc).__name__,
            )
            self._vad = EnergyVAD(
                sensitivity=self._config.wake_sensitivity
            )
            self._segmenter = self._make_segmenter()

    def _fallback_vad(self) -> None:
        self._vad = EnergyVAD(
            sensitivity=self._config.wake_sensitivity
        )
        self._segmenter = self._make_segmenter()

    def _reset_segmenter(self) -> None:
        if self._segmenter is not None:
            self._segmenter.reset()

    def _gate_active(self) -> bool:
        with self._lock:
            return self._gate_active_locked(self._clock())

    def _is_ready(self) -> bool:
        with self._lock:
            return bool(self._config.enabled and self._model_ready)

    def _gate_active_locked(self, now: float) -> bool:
        if self._tts_playing:
            started_at = self._tts_started_at
            if started_at is None:
                started_at = now
                self._tts_started_at = now
            max_mute_sec = self.max_tts_mute_sec
            if (now - started_at) > max_mute_sec:
                logger.warning(
                    "Echo gate watchdog auto-released TTS mute after "
                    "%.1fs (limit %.1fs)",
                    now - started_at,
                    max_mute_sec,
                )
                self._tts_playing = False
                self._tts_started_at = None
                self._echo_ended_at = None
                self._vad_reset_pending = True
                if self._state == STATE_ECHO_MUTED:
                    self._restore_state_locked(now)
                return False
            return True
        if self._echo_ended_at is None:
            return False
        tail_sec = self._config.echo_tail_ms / 1000.0
        return (now - self._echo_ended_at) < tail_sec

    def _enter_echo_muted(self) -> None:
        with self._lock:
            reset = False
            if self._state != STATE_ECHO_MUTED:
                if self._state not in (
                    STATE_DISABLED,
                    STATE_STANDBY,
                ):
                    self._state_before_echo = self._state
                self._state = STATE_ECHO_MUTED
                reset = True
            else:
                reset = self._vad_reset_pending
            self._vad_reset_pending = False
        if reset:
            self._reset_segmenter()

    def _leave_echo_muted_if_needed(self) -> None:
        with self._lock:
            if self._state != STATE_ECHO_MUTED:
                return
            self._restore_state_locked(self._clock())
        self._reset_segmenter()

    def _restore_state_locked(self, now: float) -> None:
        previous = self._state_before_echo
        if not self._config.enabled:
            self._state = STATE_DISABLED
        elif not self._model_ready:
            self._state = STATE_STANDBY
        elif previous in (
            STATE_FOLLOWUP,
            STATE_LISTENING,
            STATE_PROCESSING,
        ):
            self._state = STATE_FOLLOWUP
            self._followup_deadline = (
                now + self._config.followup_window_sec
            )
        elif previous == STATE_SLEEPING:
            self._state = STATE_SLEEPING
        else:
            self._state = STATE_SLEEPING
        self._followup_capture = False

    def _expire_followup(self) -> None:
        now = self._clock()
        with self._lock:
            if (
                self._state == STATE_FOLLOWUP
                and now >= self._followup_deadline
            ):
                self._state = STATE_SLEEPING
                self._followup_capture = False

    def _process_pcm(self, pcm: bytes) -> None:
        if self._segmenter is None:
            return
        try:
            result = self._segmenter.feed(pcm)
        except Exception as exc:  # noqa: BLE001 - optional VAD isolation
            logger.warning(
                "VAD inference failed (%s); falling back to RMS VAD",
                type(exc).__name__,
            )
            self._fallback_vad()
            return
        if result.started:
            with self._lock:
                if self._state == STATE_FOLLOWUP:
                    self._followup_capture = True
                elif self._state == STATE_SLEEPING:
                    self._followup_capture = False
                self._state = STATE_LISTENING
        if result.completed:
            if result.segment is None:
                self._restore_after_discard()
            else:
                self._process_segment(result.segment)

    def _restore_after_discard(self) -> None:
        now = self._clock()
        with self._lock:
            if (
                self._followup_capture
                and now <= self._followup_deadline
            ):
                self._state = STATE_FOLLOWUP
            else:
                self._state = STATE_SLEEPING
            self._followup_capture = False

    def _process_segment(self, segment: bytes) -> None:
        with self._lock:
            if self._gate_active_locked(self._clock()):
                return
            self._state = STATE_PROCESSING
            followup_context = self._followup_capture
        backend = self._stt_backend
        if backend is None:
            self._after_stt_failure(followup_context)
            return
        try:
            text = str(backend.transcribe(segment) or "")
        except Exception as exc:  # noqa: BLE001 - backend isolation
            logger.warning(
                "STT transcription failed (%s): %s",
                self._backend_name,
                type(exc).__name__,
            )
            self._after_stt_failure(followup_context)
            return
        if self._stop_event.is_set():
            return
        with self._lock:
            if self._gate_active_locked(self._clock()):
                return
            self._followup_capture = False
        if not text.strip():
            with self._lock:
                if followup_context:
                    self._state = STATE_FOLLOWUP
                else:
                    self._state = STATE_SLEEPING
            return
        self._handle_transcript(text, followup_context)

    def _after_stt_failure(self, followup_context: bool) -> None:
        with self._lock:
            self._state = (
                STATE_FOLLOWUP if followup_context else STATE_SLEEPING
            )
            self._followup_capture = False
            backend = self._stt_backend
            ready = bool(
                getattr(backend, "model_ready", False)
            )
            if not ready:
                self._model_ready = False
                self._state = STATE_STANDBY
        if not self._model_ready:
            detail = getattr(
                self._stt_backend,
                "status_detail",
                "",
            )
            logger.warning(
                "STT backend %s is not ready (%s); audio pipeline standby",
                self._backend_name,
                detail,
            )

    # ------------------------------------------------------------------
    # Wake word and follow-up state machine
    # ------------------------------------------------------------------
    def _handle_transcript(
        self,
        text: str,
        followup_context: bool,
    ) -> None:
        match = self._matcher.match(text)
        now = self._clock()
        if followup_context:
            if match is not None:
                self._emit_wake(match)
                if match.pure_wake:
                    self._emit_instant_reply(match)
                    self._set_followup(now)
                else:
                    self._submit_turn(match.remainder)
                    self._set_followup(now)
            else:
                self._submit_turn(text)
                self._set_followup(now)
            return
        if match is None:
            with self._lock:
                self._state = STATE_SLEEPING
                self._followup_capture = False
            return
        self._emit_wake(match)
        if match.pure_wake:
            self._emit_instant_reply(match)
        else:
            self._submit_turn(match.remainder)
        self._set_followup(now)

    def _set_followup(self, now: float) -> None:
        with self._lock:
            self._followup_deadline = (
                now + self._config.followup_window_sec
            )
            self._state = STATE_FOLLOWUP
            self._followup_capture = False

    def _wake_payload(self, match: WakeMatch) -> dict[str, Any]:
        return {
            "wake_word": match.wake_word,
            "matched": match.matched,
            "text": match.remainder,
            "pure_wake": match.pure_wake,
            "source": "voice",
        }

    def _emit_wake(self, match: WakeMatch) -> None:
        self._publish_event("audio.wake", self._wake_payload(match))
        self._publish_event(
            "presence.update",
            {
                "status": "present",
                "away_minutes": 0,
                "continuous_sit_minutes": 0,
            },
        )

    def _emit_instant_reply(self, match: WakeMatch) -> None:
        payload = {
            "status": "pending",
            "hook": "T14",
            **self._wake_payload(match),
        }
        if self._instant_reply_hook is not None:
            try:
                self._instant_reply_hook(payload)
            except Exception as exc:  # noqa: BLE001 - T14 hook isolation
                logger.warning(
                    "Instant reply hook failed: %s",
                    type(exc).__name__,
                )
        self._publish_event("audio.instant_reply", payload)

    def _submit_turn(self, text: str) -> None:
        if not text.strip() or self._stop_event.is_set():
            return
        if self._turn_scheduler is not None:
            try:
                self._turn_scheduler(text)
            except Exception as exc:  # noqa: BLE001 - test hook isolation
                logger.warning(
                    "Audio turn scheduler failed: %s",
                    type(exc).__name__,
                )
            return
        orchestrator = self._orchestrator
        if orchestrator is None:
            return
        loop = self._loop
        if loop is None:
            try:
                orchestrator.schedule_user_message(
                    text,
                    "web_voice",
                    session_id="main",
                    enable_tts=True,
                )
            except Exception as exc:  # noqa: BLE001 - orchestrator closed
                logger.warning(
                    "Audio turn could not be scheduled: %s",
                    type(exc).__name__,
                )
            return
        if loop.is_closed():
            return

        def _schedule() -> None:
            try:
                task = orchestrator.schedule_user_message(
                    text,
                    "web_voice",
                    session_id="main",
                    enable_tts=True,
                )
            except Exception as exc:  # noqa: BLE001 - orchestrator closed
                logger.warning(
                    "Audio turn could not be scheduled: %s",
                    type(exc).__name__,
                )
                return
            if task is not None and hasattr(task, "add_done_callback"):
                task.add_done_callback(self._on_turn_done)

        try:
            loop.call_soon_threadsafe(_schedule)
        except RuntimeError:
            pass

    def _on_turn_done(self, task: Any) -> None:
        if self._stop_event.is_set():
            return
        try:
            if not task.cancelled():
                failure = task.exception()
                if failure is not None:
                    logger.warning(
                        "Audio conversation turn failed: %s",
                        type(failure).__name__,
                    )
        except Exception:  # noqa: BLE001 - diagnostics only
            pass
        now = self._clock()
        with self._lock:
            if not self._config.enabled or not self._model_ready:
                return
            if self._state in (STATE_SLEEPING, STATE_FOLLOWUP):
                self._state = STATE_FOLLOWUP
                self._followup_deadline = (
                    now + self._config.followup_window_sec
                )
                self._followup_capture = False

    # ------------------------------------------------------------------
    # Event publication
    # ------------------------------------------------------------------
    def _publish_event(
        self,
        event_type: str,
        payload: dict[str, Any],
    ) -> None:
        if self._event_publisher is not None:
            try:
                self._event_publisher(event_type, payload)
            except Exception as exc:  # noqa: BLE001 - event isolation
                logger.warning(
                    "Audio event publisher failed: %s",
                    type(exc).__name__,
                )
            return
        if self._event_bus is None:
            return
        loop = self._loop
        if loop is None or loop.is_closed():
            return
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._event_bus.publish(event_type, payload),
                loop,
            )
        except RuntimeError:
            return
        future.add_done_callback(_ignore_future_exception)
