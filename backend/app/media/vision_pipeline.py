"""L1 CPU presence and sedentary detection for the EZVIZ camera.

The pipeline only reads the newest in-memory RGB frame from
``EzvizStreamService.get_latest_frame()``.  It never encodes or writes camera
images to disk, and every NumPy/detector computation runs in a worker thread
via ``asyncio.to_thread`` so the FastAPI event loop stays responsive.
"""

from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

import numpy as np

logger = logging.getLogger(__name__)

DEFAULT_SAMPLE_INTERVAL_SEC: Final[float] = 15.0
DEFAULT_SEDENTARY_THRESHOLD_MIN: Final[float] = 60.0
DEFAULT_AWAY_TIMEOUT_MIN: Final[float] = 3.0
DEFAULT_FRAME_MAX_AGE_SEC: Final[float] = 30.0
DEFAULT_DEBOUNCE_SAMPLES: Final[int] = 2
DEFAULT_INFRARED_DIFF_THRESHOLD: Final[float] = 6.0

PRESENCE_STATUS_UNKNOWN: Final[str] = "unknown"
PRESENCE_STATUS_PRESENT: Final[str] = "present"
PRESENCE_STATUS_AWAY: Final[str] = "away"


def _as_rgb_array(frame: Any) -> np.ndarray | None:
    if frame is None:
        return None
    try:
        array = np.asarray(frame)
    except Exception:  # noqa: BLE001 - invalid frame is treated as empty
        return None
    if array.ndim == 2:
        array = np.stack((array,) * 3, axis=-1)
    if array.ndim != 3 or array.shape[2] < 3 or array.size == 0:
        return None
    return array[..., :3]


def _small_gray(frame: Any, max_side: int = 96) -> np.ndarray | None:
    rgb = _as_rgb_array(frame)
    if rgb is None:
        return None
    try:
        gray = (
            0.299 * rgb[..., 0].astype(np.float32)
            + 0.587 * rgb[..., 1].astype(np.float32)
            + 0.114 * rgb[..., 2].astype(np.float32)
        )
    except Exception:  # noqa: BLE001 - malformed dtype
        return None
    height, width = gray.shape
    step = max(1, max(height, width) // max(1, int(max_side)))
    if step > 1:
        gray = gray[::step, ::step]
    return gray


def is_infrared_night(
    frame: Any,
    *,
    diff_threshold: float = DEFAULT_INFRARED_DIFF_THRESHOLD,
) -> bool:
    """Return True for a near-grayscale frame.

    Matches the contract: ``mean(|R-G| + |G-B| + |R-B|) / 3 < 6.0``.
    """
    rgb = _as_rgb_array(frame)
    if rgb is None:
        return False
    try:
        values = rgb.astype(np.float32)
        difference = (
            np.abs(values[..., 0] - values[..., 1])
            + np.abs(values[..., 1] - values[..., 2])
            + np.abs(values[..., 2] - values[..., 0])
        ) / 3.0
        return bool(float(difference.mean()) < float(diff_threshold))
    except Exception:  # noqa: BLE001 - malformed frame
        return False


def _resize_rgb(
    frame: Any,
    width: int,
    height: int,
) -> np.ndarray | None:
    rgb = _as_rgb_array(frame)
    if rgb is None or width <= 0 or height <= 0:
        return None
    source_height, source_width = rgb.shape[:2]
    if source_height <= 0 or source_width <= 0:
        return None
    y_index = np.linspace(0, source_height - 1, height).astype(np.int32)
    x_index = np.linspace(0, source_width - 1, width).astype(np.int32)
    return rgb[np.ix_(y_index, x_index)]


def _softmax(values: np.ndarray) -> np.ndarray:
    shifted = values - np.max(values)
    exponent = np.exp(shifted)
    total = float(exponent.sum())
    if total <= 0.0:
        return np.zeros_like(values)
    return exponent / total


class PresenceDetector(ABC):
    """Pluggable synchronous CPU detector called from a worker thread."""

    def reset(self) -> None:  # noqa: B027 - optional hook
        """Clear detector state when the source or debug model changes."""

    @abstractmethod
    def detect(self, frame: Any) -> bool:
        """Return whether a person is present in the RGB frame."""


class AdaptiveFrameDiffDetector(PresenceDetector):
    """Zero-dependency NumPy fallback based on adaptive frame difference.

    A slow EMA background absorbs exposure/lighting drift, while the fraction
    of changed pixels and mean difference provide foreground activity.  This
    is intentionally a fallback; production deployments can inject a face or
    person model without touching the pipeline.
    """

    def __init__(
        self,
        *,
        pixel_threshold: float = 18.0,
        foreground_ratio: float = 0.015,
        mean_threshold: float = 2.5,
        background_alpha: float = 0.02,
        max_side: int = 96,
    ) -> None:
        self._pixel_threshold = float(pixel_threshold)
        self._foreground_ratio = float(foreground_ratio)
        self._mean_threshold = float(mean_threshold)
        self._background_alpha = float(background_alpha)
        self._max_side = int(max_side)
        self._background: np.ndarray | None = None

    def reset(self) -> None:
        self._background = None

    def detect(self, frame: Any) -> bool:
        gray = _small_gray(frame, self._max_side)
        if gray is None:
            return False
        if self._background is None or self._background.shape != gray.shape:
            self._background = gray.astype(np.float32, copy=True)
            return False
        try:
            difference = np.abs(gray - self._background)
            foreground_ratio = float(
                np.mean(difference > self._pixel_threshold)
            )
            mean_difference = float(np.mean(difference))
            present = (
                foreground_ratio >= self._foreground_ratio
                or mean_difference >= self._mean_threshold
            )
            alpha = self._background_alpha
            if present:
                alpha *= 0.25
            self._background = (
                self._background * (1.0 - alpha) + gray * alpha
            ).astype(np.float32, copy=False)
            return bool(present)
        except Exception:  # noqa: BLE001 - detector must never crash L1
            return False


class Cv2FacePresenceDetector(PresenceDetector):
    """Optional CPU OpenCV Haar face detector; no GPU is requested."""

    def __init__(self, cascade_path: str | None = None) -> None:
        import cv2  # type: ignore[import-not-found]

        self._cv2 = cv2
        path = cascade_path or str(
            Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml"
        )
        classifier = cv2.CascadeClassifier(path)
        if classifier.empty():
            raise RuntimeError("OpenCV Haar cascade is unavailable")
        self._classifier = classifier

    def detect(self, frame: Any) -> bool:
        rgb = _as_rgb_array(frame)
        if rgb is None:
            return False
        try:
            gray = self._cv2.cvtColor(rgb, self._cv2.COLOR_RGB2GRAY)
            faces = self._classifier.detectMultiScale(
                gray,
                scaleFactor=1.1,
                minNeighbors=4,
                minSize=(32, 32),
            )
            return bool(len(faces) > 0)
        except Exception:  # noqa: BLE001 - detector must never crash L1
            return False


class OnnxPresenceDetector(PresenceDetector):
    """Optional CPU ONNX person/face classifier.

    The model contract is intentionally simple: input ``[1, 3, H, W]`` with
    RGB values in ``[0, 1]``; output either ``[1, 2]`` (class 1 = person) or
    ``[1]`` / scalar person probability.  ``onnxruntime`` is requested with
    ``CPUExecutionProvider`` only.
    """

    def __init__(
        self,
        model_path: str | Path,
        *,
        input_size: tuple[int, int] = (64, 64),
        threshold: float = 0.5,
    ) -> None:
        import onnxruntime as ort  # type: ignore[import-not-found]

        path = Path(model_path)
        if not path.is_file():
            raise FileNotFoundError(str(path))
        self._session = ort.InferenceSession(
            str(path),
            providers=["CPUExecutionProvider"],
        )
        inputs = self._session.get_inputs()
        if not inputs:
            raise RuntimeError("ONNX detector has no inputs")
        self._input_name = str(inputs[0].name)
        self._input_size = (int(input_size[1]), int(input_size[0]))
        self._threshold = float(threshold)

    def detect(self, frame: Any) -> bool:
        image = _resize_rgb(frame, *self._input_size)
        if image is None:
            return False
        try:
            tensor = (
                image.astype(np.float32) / 255.0
            ).transpose(2, 0, 1)[np.newaxis, ...]
            outputs = self._session.run(
                None,
                {self._input_name: tensor},
            )
            if not outputs:
                return False
            result = np.asarray(outputs[0], dtype=np.float32).reshape(-1)
            if result.size == 0:
                return False
            if result.size == 2:
                return bool(
                    float(_softmax(result)[1]) >= self._threshold
                )
            return bool(float(result[0]) >= self._threshold)
        except Exception:  # noqa: BLE001 - detector must never crash L1
            return False


def create_default_detector(
    model_path: str | Path = "",
) -> PresenceDetector:
    """Prefer an ONNX model / OpenCV face detector, else NumPy fallback."""
    path = str(model_path or "").strip()
    if path:
        try:
            return OnnxPresenceDetector(path)
        except Exception as exc:  # noqa: BLE001 - missing optional runtime
            logger.info(
                "VISION ONNX detector unavailable (%s); trying cv2/NumPy",
                type(exc).__name__,
            )
    try:
        return Cv2FacePresenceDetector()
    except Exception:  # noqa: BLE001 - cv2 is optional
        return AdaptiveFrameDiffDetector()


@dataclass(frozen=True, slots=True)
class VisionPipelineConfig:
    enabled: bool = False
    sample_interval_sec: float = DEFAULT_SAMPLE_INTERVAL_SEC
    sedentary_threshold_min: float = DEFAULT_SEDENTARY_THRESHOLD_MIN
    away_timeout_min: float = DEFAULT_AWAY_TIMEOUT_MIN
    frame_max_age_sec: float = DEFAULT_FRAME_MAX_AGE_SEC
    presence_debounce_samples: int = DEFAULT_DEBOUNCE_SAMPLES
    infrared_diff_threshold: float = DEFAULT_INFRARED_DIFF_THRESHOLD
    detector_model_path: str = ""

    @classmethod
    def from_mapping(
        cls,
        vision: Mapping[str, Any] | None,
        display_eco: Mapping[str, Any] | None = None,
        settings: Any | None = None,
    ) -> VisionPipelineConfig:
        vision_data = dict(vision or {})
        display_data = dict(display_eco or {})

        def pick(
            data: Mapping[str, Any],
            key: str,
            fallback: Any,
        ) -> Any:
            value = data.get(key)
            return fallback if value is None else value

        sample_interval = pick(
            vision_data,
            "sample_interval_sec",
            getattr(settings, "vision_sample_interval_sec", DEFAULT_SAMPLE_INTERVAL_SEC),
        )
        sedentary = pick(
            vision_data,
            "sit_remind_minutes",
            getattr(
                settings,
                "vision_sedentary_threshold_min",
                DEFAULT_SEDENTARY_THRESHOLD_MIN,
            ),
        )
        away = pick(
            display_data,
            "eco_away_timeout_min",
            DEFAULT_AWAY_TIMEOUT_MIN,
        )
        frame_max_age = getattr(
            settings,
            "vision_frame_max_age_sec",
            DEFAULT_FRAME_MAX_AGE_SEC,
        )
        debounce = getattr(
            settings,
            "vision_presence_debounce_samples",
            DEFAULT_DEBOUNCE_SAMPLES,
        )
        enabled = bool(
            pick(
                vision_data,
                "enabled",
                getattr(settings, "enable_vision", False),
            )
        )
        try:
            sample_interval = max(0.05, float(sample_interval))
        except (TypeError, ValueError):
            sample_interval = DEFAULT_SAMPLE_INTERVAL_SEC
        try:
            sedentary = max(0.0, float(sedentary))
        except (TypeError, ValueError):
            sedentary = DEFAULT_SEDENTARY_THRESHOLD_MIN
        try:
            away = max(0.0, float(away))
        except (TypeError, ValueError):
            away = DEFAULT_AWAY_TIMEOUT_MIN
        try:
            frame_max_age = max(0.1, float(frame_max_age))
        except (TypeError, ValueError):
            frame_max_age = DEFAULT_FRAME_MAX_AGE_SEC
        try:
            debounce = max(1, int(debounce))
        except (TypeError, ValueError):
            debounce = DEFAULT_DEBOUNCE_SAMPLES
        model_path = str(
            vision_data.get("detector_model")
            or getattr(settings, "vision_detector_model", "")
            or ""
        ).strip()
        return cls(
            enabled=enabled,
            sample_interval_sec=sample_interval,
            sedentary_threshold_min=sedentary,
            away_timeout_min=away,
            frame_max_age_sec=frame_max_age,
            presence_debounce_samples=debounce,
            detector_model_path=model_path,
        )


class VisionPipeline:
    """L1 presence/sedentary state machine with L2 frame JPEG pass-through."""

    def __init__(
        self,
        *,
        stream: Any | None,
        ws_manager: Any | None = None,
        event_bus: Any | None = None,
        config: VisionPipelineConfig | None = None,
        detector: PresenceDetector | None = None,
        clock: Any = time.monotonic,
        settings: Any | None = None,
    ) -> None:
        self._stream = stream
        self._ws_manager = ws_manager
        self._event_bus = event_bus
        self._config = config or VisionPipelineConfig()
        self._settings = settings
        self._clock = clock
        self._detector = detector or create_default_detector(
            self._config.detector_model_path
        )
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._state = "disabled" if not self._config.enabled else "standby"
        self._user_present: bool | None = None
        self._presence_status = PRESENCE_STATUS_UNKNOWN
        self._continuous_sit_minutes = 0.0
        self._away_minutes = 0.0
        self._last_away_duration_minutes = 0.0
        self._is_infrared_night = False
        self._last_sample_ts: float | None = None
        self._last_frame_age_s: float | None = None
        self._pending_present: bool | None = None
        self._pending_count = 0
        self._confirmed_present: bool | None = None
        self._sedentary_notified = False
        self._started = False

    # ------------------------------------------------------------------
    # Lifecycle / config
    # ------------------------------------------------------------------
    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._started = True
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run(), name="vision-l1")

    async def stop(self) -> None:
        self._started = False
        self._stop_event.set()
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def reload(self, config: VisionPipelineConfig) -> None:
        previous = self._config
        self._config = config
        if not config.enabled:
            self._state = "disabled"
            self._enter_unknown()
            return
        if not previous.enabled:
            self._state = "standby"
            self._enter_unknown()
        if previous.detector_model_path != config.detector_model_path:
            try:
                self._detector = create_default_detector(
                    config.detector_model_path
                )
            except Exception:  # noqa: BLE001 - keep previous detector
                self._detector.reset()

    async def areload(self, config: VisionPipelineConfig) -> None:
        self.reload(config)

    def set_event_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        del loop

    # ------------------------------------------------------------------
    # Public snapshots / L2 pass-through
    # ------------------------------------------------------------------
    def get_status(self) -> dict[str, Any]:
        stream_status: dict[str, Any] = {}
        if self._stream is not None:
            getter = getattr(self._stream, "get_status", None)
            if callable(getter):
                try:
                    raw = getter()
                    if isinstance(raw, Mapping):
                        stream_status = dict(raw)
                except Exception:  # noqa: BLE001 - health must not fail
                    stream_status = {}
        stream_enabled = bool(stream_status.get("enabled", True))
        return {
            "enabled": bool(self._config.enabled),
            "state": self._state,
            "stream_enabled": stream_enabled,
            "stream_connected": bool(stream_status.get("connected", False)),
            "user_present": self._user_present,
            "presence_status": self._presence_status,
            "continuous_sit_minutes": round(
                self._continuous_sit_minutes,
                2,
            ),
            "away_minutes": round(self._away_minutes, 2),
            "last_away_duration_minutes": round(
                self._last_away_duration_minutes,
                2,
            ),
            "is_infrared_night": self._is_infrared_night,
            "last_frame_age_s": self._last_frame_age_s,
            "sample_interval_sec": self._config.sample_interval_sec,
            "sedentary_threshold_min": self._config.sedentary_threshold_min,
            "away_timeout_min": self._config.away_timeout_min,
            "detector": type(self._detector).__name__,
        }

    def get_latest_frame_jpeg(self) -> bytes | None:
        """Pass through the stream's in-memory JPEG (no frame file writes)."""
        if self._stream is None:
            return None
        getter = getattr(self._stream, "get_latest_jpeg", None)
        if not callable(getter):
            return None
        try:
            frame = getter()
        except Exception:  # noqa: BLE001 - T16 best effort
            return None
        return frame if isinstance(frame, bytes) else None

    def get_latest_frame(self) -> Any | None:
        if self._stream is None:
            return None
        getter = getattr(self._stream, "get_latest_frame", None)
        if not callable(getter):
            return None
        try:
            return getter()
        except Exception:  # noqa: BLE001 - T16 best effort
            return None

    # ------------------------------------------------------------------
    # Sampling loop
    # ------------------------------------------------------------------
    async def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.sample_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - never kill the loop
                logger.warning(
                    "VISION L1 sample failed: %s",
                    type(exc).__name__,
                )
            interval = max(0.05, float(self._config.sample_interval_sec))
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise

    async def sample_once(self) -> dict[str, Any]:
        """Run one sample; also called directly by deterministic tests."""
        if not self._config.enabled:
            self._state = "disabled"
            self._enter_unknown()
            return self.get_status()

        stream = self._stream
        if stream is None:
            self._state = "standby"
            self._enter_unknown()
            return self.get_status()

        status = self._stream_status()
        self._last_frame_age_s = self._coerce_float(
            status.get("last_frame_age_s")
        )
        if not status.get("enabled", True) or not status.get(
            "connected", False
        ):
            self._state = "standby"
            self._enter_unknown()
            return self.get_status()

        getter = getattr(stream, "get_latest_frame", None)
        if not callable(getter):
            self._state = "standby"
            self._enter_unknown()
            return self.get_status()
        try:
            frame = getter()
        except Exception:  # noqa: BLE001 - stream disconnected mid-read
            self._state = "standby"
            self._enter_unknown()
            return self.get_status()
        if frame is None:
            self._state = "standby"
            return self.get_status()
        age = self._last_frame_age_s
        if age is not None and age > self._config.frame_max_age_sec:
            # No new picture: skip the state machine entirely.
            self._state = "standby"
            return self.get_status()

        detected, infrared = await asyncio.to_thread(
            self._analyze_frame,
            frame,
        )
        now = self._clock()
        previous_ts = self._last_sample_ts
        dt_minutes = 0.0
        if previous_ts is not None:
            dt_minutes = max(0.0, (now - previous_ts) / 60.0)
        self._last_sample_ts = now
        self._last_frame_age_s = age
        self._is_infrared_night = infrared
        self._state = "running"
        await self._apply_detection(detected, dt_minutes)
        return self.get_status()

    # ------------------------------------------------------------------
    # CPU-only frame analysis
    # ------------------------------------------------------------------
    def _analyze_frame(self, frame: Any) -> tuple[bool, bool]:
        infrared = is_infrared_night(
            frame,
            diff_threshold=self._config.infrared_diff_threshold,
        )
        try:
            noticed = bool(self._detector.detect(frame))
        except Exception as exc:  # noqa: BLE001 - detector isolation
            logger.warning(
                "VISION detector failed: %s",
                type(exc).__name__,
            )
            noticed = False
        return noticed, infrared

    async def _apply_detection(
        self,
        detected: bool,
        dt_minutes: float,
    ) -> None:
        if self._pending_present is None or detected != self._pending_present:
            self._pending_present = detected
            self._pending_count = 1
        else:
            self._pending_count += 1
        if self._pending_count >= self._config.presence_debounce_samples:
            self._confirmed_present = self._pending_present
        confirmed = self._confirmed_present
        if confirmed is None:
            self._user_present = None
            return

        self._user_present = bool(confirmed)
        if confirmed:
            await self._on_present(dt_minutes)
        else:
            await self._on_absent(dt_minutes)

    async def _on_present(self, dt_minutes: float) -> None:
        previous = self._presence_status
        away_duration = self._away_minutes
        if previous == PRESENCE_STATUS_AWAY:
            # The long away already reset the sit timer; the return starts a
            # fresh continuous sitting period.
            away_duration += max(0.0, dt_minutes)
            self._continuous_sit_minutes = 0.0
            self._last_away_duration_minutes = away_duration
        else:
            self._continuous_sit_minutes += max(0.0, dt_minutes)
        self._away_minutes = 0.0
        self._presence_status = PRESENCE_STATUS_PRESENT
        self._state = "running"

        if previous == PRESENCE_STATUS_AWAY:
            returned_after = away_duration
            await self._broadcast_presence(
                "present",
                returned_after_minutes=returned_after,
            )
            await self._publish_event(
                "vision.presence_changed",
                {
                    "status": PRESENCE_STATUS_PRESENT,
                    "user_present": True,
                    "away_minutes": 0.0,
                    "returned_after_minutes": returned_after,
                    "continuous_sit_minutes": round(
                        self._continuous_sit_minutes,
                        2,
                    ),
                    "is_infrared_night": self._is_infrared_night,
                },
            )
            await self._publish_event(
                "vision.user_returned",
                {
                    "away_minutes": returned_after,
                    "returned_after_minutes": returned_after,
                    "continuous_sit_minutes": round(
                        self._continuous_sit_minutes,
                        2,
                    ),
                    "is_infrared_night": self._is_infrared_night,
                },
            )
        elif previous == PRESENCE_STATUS_UNKNOWN:
            await self._publish_event(
                "vision.presence_changed",
                {
                    "status": PRESENCE_STATUS_PRESENT,
                    "user_present": True,
                    "away_minutes": 0.0,
                    "continuous_sit_minutes": round(
                        self._continuous_sit_minutes,
                        2,
                    ),
                    "is_infrared_night": self._is_infrared_night,
                },
            )

        await self._maybe_sedentary()

    async def _on_absent(self, dt_minutes: float) -> None:
        previous = self._presence_status
        self._away_minutes += max(0.0, dt_minutes)
        if previous == PRESENCE_STATUS_AWAY:
            return
        if (
            previous != PRESENCE_STATUS_AWAY
            and self._away_minutes >= self._config.away_timeout_min
        ):
            self._presence_status = PRESENCE_STATUS_AWAY
            self._continuous_sit_minutes = 0.0
            self._sedentary_notified = False
            await self._broadcast_presence("away")
            await self._publish_event(
                "vision.presence_changed",
                {
                    "status": PRESENCE_STATUS_AWAY,
                    "user_present": False,
                    "away_minutes": round(self._away_minutes, 2),
                    "continuous_sit_minutes": 0.0,
                    "is_infrared_night": self._is_infrared_night,
                },
            )

    async def _maybe_sedentary(self) -> None:
        if self._sedentary_notified:
            return
        if (
            self._continuous_sit_minutes
            < self._config.sedentary_threshold_min
        ):
            return
        self._sedentary_notified = True
        await self._publish_event(
            "vision.sedentary_threshold",
            {
                "continuous_sit_minutes": round(
                    self._continuous_sit_minutes,
                    2,
                ),
                "threshold_minutes": self._config.sedentary_threshold_min,
                "is_infrared_night": self._is_infrared_night,
                "user_present": True,
            },
        )

    async def _broadcast_presence(
        self,
        status: str,
        *,
        returned_after_minutes: float | None = None,
    ) -> None:
        if self._ws_manager is None:
            return
        payload: dict[str, Any] = {
            "status": status,
            "away_minutes": (
                0.0
                if status == "present"
                else round(self._away_minutes, 2)
            ),
            "continuous_sit_minutes": round(
                self._continuous_sit_minutes,
                2,
            ),
            "is_infrared_night": self._is_infrared_night,
        }
        if returned_after_minutes is not None:
            payload["returned_after_minutes"] = round(
                returned_after_minutes,
                2,
            )
        try:
            await self._ws_manager.broadcast("presence.update", payload)
        except Exception as exc:  # noqa: BLE001 - event isolation
            logger.warning(
                "VISION presence broadcast failed: %s",
                type(exc).__name__,
            )

    async def _publish_event(
        self,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> None:
        if self._event_bus is None:
            return
        try:
            await self._event_bus.publish(event_type, dict(payload))
        except Exception as exc:  # noqa: BLE001 - event isolation
            logger.warning(
                "VISION event %s failed: %s",
                event_type,
                type(exc).__name__,
            )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _stream_status(self) -> dict[str, Any]:
        if self._stream is None:
            return {}
        getter = getattr(self._stream, "get_status", None)
        if not callable(getter):
            return {}
        try:
            raw = getter()
        except Exception:  # noqa: BLE001 - treat as disconnected
            return {}
        return dict(raw) if isinstance(raw, Mapping) else {}

    def _enter_unknown(self) -> None:
        self._user_present = None
        self._presence_status = PRESENCE_STATUS_UNKNOWN
        self._away_minutes = 0.0
        self._pending_present = None
        self._pending_count = 0
        self._confirmed_present = None
        self._last_sample_ts = None

    @staticmethod
    def _coerce_float(value: Any) -> float | None:
        if value is None:
            return None
        try:
            return float(value)
        except (TypeError, ValueError):
            return None
