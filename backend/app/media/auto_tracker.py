"""T17-A: CPU-only, zero-disk auto PTZ tracking engine.

The tracker reads only the newest in-memory RGB frame from
``EzvizStreamService.get_latest_frame()``.  Detectors are pluggable and can be
injected for tests; the production YOLO / YuNet detectors explicitly request
``CPUExecutionProvider`` (ONNX Runtime) or use OpenCV's CPU backend.  No image
is ever written to disk and no CUDA / GPU provider is touched.

PTZ output is deliberately conservative:

* every loss / stop / target switch / stale stream / exception sends STOP;
* a prediction lead brings the camera to rest before overshooting;
* a per-axis deadzone removes jitter;
* commands are debounced and refreshed by a low-frequency heartbeat for the
  HikCameraController watchdog;
* target loss follows TRACKING -> OCCLUSION_HOLD -> EXTRAPOLATE_CHASE ->
  PATROL_SEARCH -> IDLE_LOST, with a final home preset optional.
"""

from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Final

import numpy as np

logger = logging.getLogger(__name__)

TARGET_PERSON: Final[str] = "person"
TARGET_DOG: Final[str] = "dog"
TARGET_FACE: Final[str] = "face"
TARGET_COLOR: Final[str] = "color"
TRACKING_TARGETS: Final[frozenset[str]] = frozenset(
    {TARGET_PERSON, TARGET_DOG, TARGET_FACE, TARGET_COLOR}
)

PHASE_TRACKING: Final[str] = "TRACKING"
PHASE_OCCLUSION_HOLD: Final[str] = "OCCLUSION_HOLD"
PHASE_EXTRAPOLATE_CHASE: Final[str] = "EXTRAPOLATE_CHASE"
PHASE_PATROL_SEARCH: Final[str] = "PATROL_SEARCH"
PHASE_IDLE_LOST: Final[str] = "IDLE_LOST"

FACE_MODEL_GLOB: Final[str] = "face_detection_yunet*.onnx"
YOLO_MODEL_NAMES: Final[tuple[str, ...]] = (
    "yolo26n.onnx",
    "yolov8n.onnx",
)
YOLO_PERSON_CLASS: Final[int] = 0
YOLO_DOG_CLASS: Final[int] = 16
CPU_PROVIDER: Final[str] = "CPUExecutionProvider"

DEFAULT_MAX_FPS: Final[float] = 15.0
DEFAULT_DEADZONE: Final[float] = 0.12
DEFAULT_LEAD_SEC: Final[float] = 0.35
DEFAULT_OCCLUSION_HOLD_S: Final[float] = 1.5
DEFAULT_EXTRAPOLATE_S: Final[float] = 2.0
DEFAULT_PATROL_MAX_S: Final[float] = 15.0
DEFAULT_PATROL_LEG_S: Final[float] = 3.0
DEFAULT_PATROL_SPEED: Final[int] = 2
DEFAULT_CHASE_SPEED: Final[int] = 3
DEFAULT_HEARTBEAT_S: Final[float] = 0.5
DEFAULT_WATCHDOG_TTL_S: Final[float] = 1.0

_COLOR_HUES: Final[dict[str, float]] = {
    "red": 0.0,
    "orange": 0.083,
    "yellow": 0.167,
    "green": 0.333,
    "cyan": 0.5,
    "blue": 0.667,
    "purple": 0.783,
}


def _as_rgb_array(frame: Any) -> np.ndarray | None:
    if frame is None:
        return None
    try:
        array = np.asarray(frame)
    except Exception:  # noqa: BLE001 - malformed frame is treated as empty
        return None
    if array.ndim == 2:
        array = np.stack((array,) * 3, axis=-1)
    if array.ndim != 3 or array.shape[2] < 3 or array.size == 0:
        return None
    return array[..., :3]


def _resize_rgb(
    rgb: np.ndarray,
    width: int,
    height: int,
) -> np.ndarray | None:
    source_height, source_width = rgb.shape[:2]
    if (
        source_height <= 0
        or source_width <= 0
        or width <= 0
        or height <= 0
    ):
        return None
    y_index = np.linspace(0, source_height - 1, height).astype(np.int32)
    x_index = np.linspace(0, source_width - 1, width).astype(np.int32)
    return rgb[np.ix_(y_index, x_index)]


@dataclass(frozen=True, slots=True)
class Detection:
    """One normalized [0, 1] detection box."""

    target: str
    confidence: float
    x1: float
    y1: float
    x2: float
    y2: float

    def clamped(self) -> Detection:
        return replace(
            self,
            x1=min(max(float(self.x1), 0.0), 1.0),
            y1=min(max(float(self.y1), 0.0), 1.0),
            x2=min(max(float(self.x2), 0.0), 1.0),
            y2=min(max(float(self.y2), 0.0), 1.0),
            confidence=min(max(float(self.confidence), 0.0), 1.0),
        )

    @property
    def center_norm(self) -> tuple[float, float]:
        return (
            ((self.x1 + self.x2) * 0.5) * 2.0 - 1.0,
            ((self.y1 + self.y2) * 0.5) * 2.0 - 1.0,
        )


class TrackerDetector(ABC):
    """Synchronous CPU detector; called from a worker thread."""

    name: Final[str] = "detector"
    ready: bool = False
    message: str = ""

    @abstractmethod
    def detect(self, frame: Any) -> Detection | None:
        """Return the best matching target box, or None."""


class UnavailableDetector(TrackerDetector):
    """Friendly placeholder when a requested model / dependency is missing."""

    def __init__(self, name: str, message: str) -> None:
        self.name = name
        self.message = message
        self.ready = False

    def detect(self, frame: Any) -> Detection | None:
        del frame
        return None


class HsvColorDetector(TrackerDetector):
    """Zero-model HSV color blob detector implemented in pure NumPy."""

    def __init__(
        self,
        color: str = "red",
        *,
        min_pixels: int = 24,
        min_ratio: float = 0.0015,
        hue_tolerance: float = 0.065,
    ) -> None:
        normalized = str(color or "red").strip().lower()
        if normalized not in _COLOR_HUES:
            normalized = "red"
        self.color = normalized
        self.name = f"color:{normalized}"
        self.ready = True
        self.message = f"HSV 颜色追踪（{normalized}）"
        self._hue = _COLOR_HUES[normalized]
        self._min_pixels = max(1, int(min_pixels))
        self._min_ratio = max(0.0, float(min_ratio))
        self._hue_tolerance = max(0.01, float(hue_tolerance))

    def detect(self, frame: Any) -> Detection | None:
        rgb = _as_rgb_array(frame)
        if rgb is None:
            return None
        try:
            values = rgb.astype(np.float32) / 255.0
            red = values[..., 0]
            green = values[..., 1]
            blue = values[..., 2]
            maximum = np.max(values, axis=2)
            minimum = np.min(values, axis=2)
            delta = maximum - minimum
            nonzero = delta > 1e-6
            hue = np.zeros_like(maximum)
            red_mask = (maximum == red) & nonzero
            green_mask = (maximum == green) & nonzero & ~red_mask
            blue_mask = nonzero & ~red_mask & ~green_mask
            safe_delta = np.where(nonzero, delta, 1.0)
            hue[red_mask] = (
                (green[red_mask] - blue[red_mask]) / safe_delta[red_mask]
            ) % 6.0
            hue[green_mask] = (
                (blue[green_mask] - red[green_mask])
                / safe_delta[green_mask]
                + 2.0
            )
            hue[blue_mask] = (
                (red[blue_mask] - green[blue_mask])
                / safe_delta[blue_mask]
                + 4.0
            )
            hue = np.where(nonzero, hue / 6.0, 0.0)
            safe_maximum = np.where(maximum > 1e-6, maximum, 1.0)
            saturation = np.where(
                maximum > 1e-6,
                delta / safe_maximum,
                0.0,
            )
            hue_distance = np.abs(
                ((hue - self._hue + 0.5) % 1.0) - 0.5
            )
            mask = (
                (hue_distance <= self._hue_tolerance)
                & (saturation >= 0.35)
                & (maximum >= 0.20)
            )
            count = int(np.count_nonzero(mask))
            total = int(mask.size)
            if count < self._min_pixels or count < total * self._min_ratio:
                return None
            ys, xs = np.nonzero(mask)
            height, width = mask.shape
            return Detection(
                target=TARGET_COLOR,
                confidence=min(1.0, count / max(1.0, total * 0.05)),
                x1=float(xs.min()) / max(1, width),
                y1=float(ys.min()) / max(1, height),
                x2=float(xs.max() + 1) / max(1, width),
                y2=float(ys.max() + 1) / max(1, height),
            ).clamped()
        except Exception:  # noqa: BLE001 - color detector must never crash
            return None


class HaarFaceDetector(TrackerDetector):
    """Lightweight CPU Haar fallback when YuNet is unavailable."""

    name = "haar-face"

    def __init__(self, cv2_module: Any | None = None) -> None:
        try:
            cv2 = cv2_module
            if cv2 is None:
                import cv2 as cv2_module_import  # type: ignore[import-not-found]

                cv2 = cv2_module_import
            cascade_path = (
                Path(cv2.data.haarcascades)
                / "haarcascade_frontalface_default.xml"
            )
            classifier = cv2.CascadeClassifier(str(cascade_path))
            if classifier.empty():
                raise RuntimeError("Haar cascade unavailable")
            self._cv2 = cv2
            self._classifier = classifier
            self.ready = True
            self.message = "YuNet 模型缺失，已回退 OpenCV Haar 人脸检测"
        except Exception as exc:  # noqa: BLE001 - optional cv2
            raise RuntimeError(
                f"Haar fallback unavailable ({type(exc).__name__})"
            ) from exc

    def detect(self, frame: Any) -> Detection | None:
        rgb = _as_rgb_array(frame)
        if rgb is None:
            return None
        try:
            gray = self._cv2.cvtColor(rgb, self._cv2.COLOR_RGB2GRAY)
            faces = self._classifier.detectMultiScale(
                gray,
                scaleFactor=1.1,
                minNeighbors=4,
                minSize=(32, 32),
            )
            if len(faces) == 0:
                return None
            height, width = gray.shape
            x, y, w, h = max(
                faces,
                key=lambda item: int(item[2]) * int(item[3]),
            )
            return Detection(
                target=TARGET_FACE,
                confidence=0.50,
                x1=float(x) / max(1, width),
                y1=float(y) / max(1, height),
                x2=float(x + w) / max(1, width),
                y2=float(y + h) / max(1, height),
            ).clamped()
        except Exception:  # noqa: BLE001 - detector isolation
            return None


class Cv2HogPersonDetector(TrackerDetector):
    """Lightweight CPU HOG people fallback when YOLO is unavailable."""

    name = "hog-person"

    def __init__(self, cv2_module: Any | None = None) -> None:
        try:
            cv2 = cv2_module
            if cv2 is None:
                import cv2 as cv2_module_import  # type: ignore[import-not-found]

                cv2 = cv2_module_import
            hog = cv2.HOGDescriptor()
            hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
            self._cv2 = cv2
            self._hog = hog
            self.ready = True
            self.message = "YOLO 模型缺失，已回退 OpenCV HOG 人形检测"
        except Exception as exc:  # noqa: BLE001 - optional cv2
            raise RuntimeError(
                f"HOG fallback unavailable ({type(exc).__name__})"
            ) from exc

    def detect(self, frame: Any) -> Detection | None:
        rgb = _as_rgb_array(frame)
        if rgb is None:
            return None
        try:
            gray = self._cv2.cvtColor(rgb, self._cv2.COLOR_RGB2GRAY)
            rects, weights = self._hog.detectMultiScale(
                gray,
                winStride=(8, 8),
                padding=(8, 8),
                scale=1.05,
            )
            if len(rects) == 0:
                return None
            best_index = max(
                range(len(rects)),
                key=lambda index: float(weights[index]),
            )
            x, y, w, h = rects[best_index]
            height, width = gray.shape
            return Detection(
                target=TARGET_PERSON,
                confidence=max(0.0, min(1.0, float(weights[best_index]))),
                x1=float(x) / max(1, width),
                y1=float(y) / max(1, height),
                x2=float(x + w) / max(1, width),
                y2=float(y + h) / max(1, height),
            ).clamped()
        except Exception:  # noqa: BLE001 - detector isolation
            return None


class FaceYunetDetector(TrackerDetector):
    """OpenCV FaceDetectorYN CPU detector, including grayscale IR frames."""

    name = "yunet-face"

    def __init__(
        self,
        model_path: str | Path,
        *,
        cv2_module: Any | None = None,
        score_threshold: float = 0.60,
    ) -> None:
        try:
            cv2 = cv2_module
            if cv2 is None:
                import cv2 as cv2_module_import  # type: ignore[import-not-found]

                cv2 = cv2_module_import
            kwargs = {}
            target_id = getattr(getattr(cv2, "dnn", None), "DNN_TARGET_CPU", None)
            backend_id = getattr(
                getattr(cv2, "dnn", None),
                "DNN_BACKEND_OPENCV",
                None,
            )
            if target_id is not None and backend_id is not None:
                kwargs["backend_id"] = backend_id
                kwargs["target_id"] = target_id
            try:
                detector = cv2.FaceDetectorYN.create(
                    str(model_path),
                    "",
                    (320, 320),
                    float(score_threshold),
                    0.3,
                    5000,
                    **kwargs,
                )
            except TypeError:
                detector = cv2.FaceDetectorYN.create(
                    str(model_path),
                    "",
                    (320, 320),
                    float(score_threshold),
                    0.3,
                    5000,
                )
            self._cv2 = cv2
            self._detector = detector
            self._score_threshold = float(score_threshold)
            self.ready = True
            self.message = "OpenCV YuNet CPU 人脸追踪"
        except Exception as exc:  # noqa: BLE001 - optional cv2/model
            raise RuntimeError(
                f"YuNet unavailable ({type(exc).__name__})"
            ) from exc

    def detect(self, frame: Any) -> Detection | None:
        rgb = _as_rgb_array(frame)
        if rgb is None:
            return None
        try:
            bgr = self._cv2.cvtColor(rgb, self._cv2.COLOR_RGB2BGR)
            height, width = bgr.shape[:2]
            self._detector.setInputSize((int(width), int(height)))
            result = self._detector.detect(bgr)
            faces = result[1] if isinstance(result, tuple) else None
            if faces is None or len(faces) == 0:
                return None
            best = max(
                faces,
                key=lambda row: float(row[-1])
                * float(row[2])
                * float(row[3]),
            )
            x, y, w, h = (
                float(best[0]),
                float(best[1]),
                float(best[2]),
                float(best[3]),
            )
            score = float(best[-1])
            return Detection(
                target=TARGET_FACE,
                confidence=score,
                x1=x / max(1, width),
                y1=y / max(1, height),
                x2=(x + w) / max(1, width),
                y2=(y + h) / max(1, height),
            ).clamped()
        except Exception:  # noqa: BLE001 - detector isolation
            return None


class YoloOnnxDetector(TrackerDetector):
    """YOLO person/dog detector running strictly on ONNX CPU."""

    def __init__(
        self,
        model_path: str | Path,
        target: str,
        *,
        onnxruntime_module: Any | None = None,
        input_size: int = 640,
        confidence_threshold: float = 0.35,
        nms_threshold: float = 0.45,
    ) -> None:
        try:
            onnxruntime = onnxruntime_module
            if onnxruntime is None:
                import onnxruntime as onnxruntime_module_import  # type: ignore[import-not-found]

                onnxruntime = onnxruntime_module_import
            self._session = onnxruntime.InferenceSession(
                str(model_path),
                providers=[CPU_PROVIDER],
            )
            inputs = self._session.get_inputs()
            if not inputs:
                raise RuntimeError("ONNX model has no inputs")
            self._input_name = str(inputs[0].name)
            self._input_size = max(160, int(input_size))
            self.model_path = str(model_path)
            self.target = target
            self.name = f"yolo:{target}"
            self.ready = True
            self.message = f"YOLO ONNX CPU（{Path(model_path).name}）"
            self._confidence_threshold = float(confidence_threshold)
            self._nms_threshold = float(nms_threshold)
        except Exception as exc:  # noqa: BLE001 - optional onnxruntime/model
            raise RuntimeError(
                f"YOLO unavailable ({type(exc).__name__})"
            ) from exc

    def _letterbox(self, rgb: np.ndarray) -> tuple[np.ndarray, float, float]:
        height, width = rgb.shape[:2]
        scale = min(
            self._input_size / max(1, width),
            self._input_size / max(1, height),
        )
        new_width = max(1, int(round(width * scale)))
        new_height = max(1, int(round(height * scale)))
        resized = _resize_rgb(rgb, new_width, new_height)
        canvas = np.full(
            (self._input_size, self._input_size, 3),
            114,
            dtype=np.uint8,
        )
        if resized is not None:
            pad_x = (self._input_size - new_width) // 2
            pad_y = (self._input_size - new_height) // 2
            canvas[
                pad_y : pad_y + new_height,
                pad_x : pad_x + new_width,
            ] = resized
        else:
            pad_x, pad_y = 0, 0
        return canvas, float(pad_x), float(pad_y)

    def _to_input(self, rgb: np.ndarray) -> tuple[np.ndarray, float, float]:
        canvas, pad_x, pad_y = self._letterbox(rgb)
        blob = (
            canvas.astype(np.float32)
            .transpose(2, 0, 1)[None, ...]
            / 255.0
        )
        return blob, pad_x, pad_y

    def detect(self, frame: Any) -> Detection | None:
        rgb = _as_rgb_array(frame)
        if rgb is None:
            return None
        try:
            blob, pad_x, pad_y = self._to_input(rgb)
            outputs = self._session.run(None, {self._input_name: blob})
            if not outputs:
                return None
            array = np.asarray(outputs[0])
            if array.ndim == 3:
                array = array[0]
            if array.ndim != 2 or array.size == 0:
                return None
            if array.shape[1] == 6 and array.shape[0] <= 1000:
                return self._decode_end2end(
                    array,
                    rgb.shape,
                    pad_x,
                    pad_y,
                )
            if array.shape[0] == 84 and array.shape[1] != 84:
                array = array.T
            if array.shape[1] < 5:
                return None
            return self._decode_raw(
                array,
                rgb.shape,
                pad_x,
                pad_y,
            )
        except Exception as exc:  # noqa: BLE001 - inference isolation
            logger.warning(
                "YOLO CPU inference failed: %s",
                type(exc).__name__,
            )
            return None

    def _decode_end2end(
        self,
        array: np.ndarray,
        shape: tuple[int, int, int],
        pad_x: float,
        pad_y: float,
    ) -> Detection | None:
        wanted_class = (
            YOLO_PERSON_CLASS if self.target == TARGET_PERSON else YOLO_DOG_CLASS
        )
        candidates: list[tuple[float, np.ndarray]] = []
        for row in array:
            if len(row) < 6:
                continue
            confidence = float(row[4])
            class_id = int(row[5])
            if class_id == wanted_class and confidence >= self._confidence_threshold:
                candidates.append((confidence, np.asarray(row[:4], dtype=float)))
        if not candidates:
            return None
        confidence, box = max(candidates, key=lambda item: item[0])
        return self._box_from_input(
            box,
            confidence,
            shape,
            pad_x,
            pad_y,
        )

    def _decode_raw(
        self,
        array: np.ndarray,
        shape: tuple[int, int, int],
        pad_x: float,
        pad_y: float,
    ) -> Detection | None:
        wanted_class = (
            YOLO_PERSON_CLASS if self.target == TARGET_PERSON else YOLO_DOG_CLASS
        )
        if array.shape[1] <= 4 + wanted_class:
            return None
        scores = array[:, 4 + wanted_class]
        keep = scores >= self._confidence_threshold
        if not np.any(keep):
            return None
        selected = array[keep]
        selected_scores = scores[keep]
        boxes = selected[:, :4]
        center_x = boxes[:, 0]
        center_y = boxes[:, 1]
        width = boxes[:, 2]
        height = boxes[:, 3]
        xyxy = np.stack(
            (
                center_x - width / 2.0,
                center_y - height / 2.0,
                center_x + width / 2.0,
                center_y + height / 2.0,
            ),
            axis=1,
        )
        indices = _nms(xyxy, selected_scores, self._nms_threshold)
        if not indices:
            return None
        best = int(indices[0])
        confidence = float(selected_scores[best])
        return self._box_from_input(
            xyxy[best],
            confidence,
            shape,
            pad_x,
            pad_y,
        )

    def _box_from_input(
        self,
        box: np.ndarray,
        confidence: float,
        shape: tuple[int, int, int],
        pad_x: float,
        pad_y: float,
    ) -> Detection | None:
        height, width = shape[0], shape[1]
        scale_x = width / max(1.0, float(self._input_size - 2 * pad_x))
        scale_y = height / max(1.0, float(self._input_size - 2 * pad_y))
        x1 = (float(box[0]) - pad_x) * scale_x
        y1 = (float(box[1]) - pad_y) * scale_y
        x2 = (float(box[2]) - pad_x) * scale_x
        y2 = (float(box[3]) - pad_y) * scale_y
        return Detection(
            target=self.target,
            confidence=confidence,
            x1=x1 / max(1, width),
            y1=y1 / max(1, height),
            x2=x2 / max(1, width),
            y2=y2 / max(1, height),
        ).clamped()


def _nms(
    boxes: np.ndarray,
    scores: np.ndarray,
    iou_threshold: float,
) -> list[int]:
    if len(boxes) == 0:
        return []
    order = np.argsort(-scores)
    keep: list[int] = []
    while order.size > 0:
        current = int(order[0])
        keep.append(current)
        if order.size == 1:
            break
        rest = order[1:]
        intersection = np.maximum(
            0.0,
            np.minimum(boxes[current, 2], boxes[rest, 2])
            - np.maximum(boxes[current, 0], boxes[rest, 0]),
        ) * np.maximum(
            0.0,
            np.minimum(boxes[current, 3], boxes[rest, 3])
            - np.maximum(boxes[current, 1], boxes[rest, 1]),
        )
        area_current = max(
            0.0,
            float(boxes[current, 2] - boxes[current, 0]),
        ) * max(
            0.0,
            float(boxes[current, 3] - boxes[current, 1]),
        )
        area_rest = np.maximum(
            0.0,
            boxes[rest, 2] - boxes[rest, 0],
        ) * np.maximum(
            0.0,
            boxes[rest, 3] - boxes[rest, 1],
        )
        union = area_current + area_rest - intersection
        with np.errstate(divide="ignore", invalid="ignore"):
            iou = np.where(union > 0.0, intersection / union, 0.0)
        order = rest[iou <= iou_threshold]
    return keep


def _find_face_model(models_dir: Path) -> Path | None:
    matches = sorted(models_dir.glob(FACE_MODEL_GLOB))
    return matches[0] if matches else None


def _find_yolo_model(models_dir: Path) -> Path | None:
    for name in YOLO_MODEL_NAMES:
        candidate = models_dir / name
        if candidate.is_file():
            return candidate
    return None


def create_tracker_detector(
    target: str,
    *,
    models_dir: str | Path,
    color: str = "red",
    cv2_module: Any | None = None,
    onnxruntime_module: Any | None = None,
) -> TrackerDetector:
    """Create a detector, returning a friendly placeholder on missing deps."""
    normalized = str(target or "").strip().lower()
    directory = Path(models_dir)
    if normalized == TARGET_COLOR:
        return HsvColorDetector(color)

    if normalized == TARGET_FACE:
        model = _find_face_model(directory)
        if model is not None:
            try:
                return FaceYunetDetector(model, cv2_module=cv2_module)
            except Exception as exc:  # noqa: BLE001 - model optional
                logger.warning(
                    "YuNet model could not be loaded: %s",
                    type(exc).__name__,
                )
                failure = str(exc)
            else:  # pragma: no cover - defensive
                failure = "unknown"
        else:
            failure = "missing model"
        try:
            fallback = HaarFaceDetector(cv2_module=cv2_module)
            fallback.message = (
                f"未找到 {directory / FACE_MODEL_GLOB}；"
                "已回退 OpenCV Haar 人脸检测。"
                f"请将 face_detection_yunet*.onnx 放入 {directory}。"
            )
            return fallback
        except Exception:  # noqa: BLE001 - fallback optional
            pass
        return UnavailableDetector(
            "face",
            (
                f"未找到人脸模型 {directory / FACE_MODEL_GLOB}。"
                "请将 face_detection_yunet*.onnx 放入 "
                f"{directory}；{failure}。"
            ),
        )

    if normalized in {TARGET_PERSON, TARGET_DOG}:
        model = _find_yolo_model(directory)
        if model is not None:
            try:
                return YoloOnnxDetector(
                    model,
                    normalized,
                    onnxruntime_module=onnxruntime_module,
                )
            except Exception as exc:  # noqa: BLE001 - model optional
                logger.warning(
                    "YOLO model could not be loaded: %s",
                    type(exc).__name__,
                )
                failure = str(exc)
            else:  # pragma: no cover - defensive
                failure = "unknown"
        else:
            failure = "missing model"
        names = " / ".join(YOLO_MODEL_NAMES)
        if normalized == TARGET_PERSON:
            try:
                fallback = Cv2HogPersonDetector(cv2_module=cv2_module)
                fallback.message = (
                    f"未找到 {directory / YOLO_MODEL_NAMES[0]} 或 "
                    f"{directory / YOLO_MODEL_NAMES[1]}；"
                    "已回退 OpenCV HOG 人形检测。"
                    f"请将 {names} 放入 {directory}。"
                )
                return fallback
            except Exception:  # noqa: BLE001 - fallback optional
                pass
        return UnavailableDetector(
            normalized,
            (
                f"未找到目标模型 {directory / YOLO_MODEL_NAMES[0]} "
                f"或 {directory / YOLO_MODEL_NAMES[1]}。"
                f"请将 {names} 放入 {directory}；"
                f"{failure}；可改用 target='color' 轻量颜色追踪。"
            ),
        )

    return UnavailableDetector(
        "unknown",
        f"未知追踪目标 {target!r}，可选 person / dog / face / color。",
    )


def speed_for_prediction(
    pred_x: float,
    pred_y: float,
    vx: float,
    vy: float,
    *,
    deadzone: float = DEFAULT_DEADZONE,
) -> int:
    """Map predicted error + velocity to a smooth 1..7 PTZ speed."""
    distance = max(abs(float(pred_x)), abs(float(pred_y)))
    if distance <= deadzone:
        return 0
    speed = 1.0 + 6.0 * min(1.0, distance / 0.85)
    if distance >= 0.35:
        speed += 2.0 * min(1.0, max(abs(float(vx)), abs(float(vy))) / 1.5)
    return max(1, min(7, int(round(speed))))


def direction_for_prediction(
    pred_x: float,
    pred_y: float,
    *,
    deadzone: float = DEFAULT_DEADZONE,
) -> str | None:
    horizontal: str | None = None
    vertical: str | None = None
    if abs(float(pred_x)) > deadzone:
        horizontal = "right" if pred_x > 0 else "left"
    if abs(float(pred_y)) > deadzone:
        vertical = "down" if pred_y > 0 else "up"
    if horizontal is None and vertical is None:
        return None
    if horizontal is not None and vertical is not None:
        return f"{vertical}_{horizontal}"
    return vertical or horizontal


class AutoTracker:
    """Silky PTZ tracking controller with 4-phase loss recovery."""

    def __init__(
        self,
        *,
        stream: Any,
        hik: Any,
        models_dir: str | Path | None = None,
        detector: TrackerDetector | None = None,
        detector_factory: Callable[..., TrackerDetector] = create_tracker_detector,
        clock: Callable[[], float] = time.monotonic,
        max_fps: float = DEFAULT_MAX_FPS,
        deadzone: float = DEFAULT_DEADZONE,
        lead_sec: float = DEFAULT_LEAD_SEC,
        occlusion_hold_s: float = DEFAULT_OCCLUSION_HOLD_S,
        extrapolate_s: float = DEFAULT_EXTRAPOLATE_S,
        patrol_max_s: float = DEFAULT_PATROL_MAX_S,
        patrol_leg_s: float = DEFAULT_PATROL_LEG_S,
        patrol_speed: int = DEFAULT_PATROL_SPEED,
        chase_speed: int = DEFAULT_CHASE_SPEED,
        heartbeat_s: float = DEFAULT_HEARTBEAT_S,
        watchdog_ttl_s: float = DEFAULT_WATCHDOG_TTL_S,
        frame_stale_s: float = 0.5,
    ) -> None:
        self._stream = stream
        self._hik = hik
        self._models_dir = Path(
            models_dir
            if models_dir is not None
            else "/app/data/models/vision"
        )
        self._detector = detector
        self._injected_detector = detector
        self._detector_factory = detector_factory
        self._clock = clock
        self._max_fps = max(1.0, float(max_fps))
        self._deadzone = max(0.0, float(deadzone))
        self._lead_sec = max(0.0, float(lead_sec))
        self._occlusion_hold_s = max(0.0, float(occlusion_hold_s))
        self._extrapolate_s = max(0.0, float(extrapolate_s))
        self._patrol_max_s = max(0.0, float(patrol_max_s))
        self._patrol_leg_s = max(0.1, float(patrol_leg_s))
        self._patrol_speed = max(1, min(7, int(patrol_speed)))
        self._chase_speed = max(1, min(7, int(chase_speed)))
        self._heartbeat_s = max(0.05, float(heartbeat_s))
        self._watchdog_ttl_s = max(0.2, float(watchdog_ttl_s))
        self._frame_stale_s = max(0.05, float(frame_stale_s))

        self._active = False
        self._target = ""
        self._color = "red"
        self._home_preset: int | None = 1
        self._phase = PHASE_IDLE_LOST
        self._phase_started = 0.0
        self._last_error: str | None = None
        self._detector_name = ""
        self._task: asyncio.Task[Any] | None = None
        self._stop_event = asyncio.Event()

        self._last_cx = 0.0
        self._last_cy = 0.0
        self._vx = 0.0
        self._vy = 0.0
        self._last_target_time: float | None = None
        self._last_direction: str | None = None
        self._last_speed = 0
        self._last_motion_heartbeat = 0.0
        self._stop_confirmed = False
        self._patrol_direction = "left"
        self._patrol_leg_started = 0.0
        self._stream_unavailable = False
        self._stream_last_frame: float | None = None

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def is_active(self) -> bool:
        return self._active

    def get_status(self) -> dict[str, Any]:
        return {
            "active": bool(self._active),
            "target": self._target,
            "phase": self._phase,
            "last_speed": int(self._last_speed),
            "model_ready": bool(
                self._detector is not None
                and getattr(self._detector, "ready", False)
            ),
            "last_direction": self._last_direction,
            "model": self._detector_name,
            "home_preset": self._home_preset,
            "message": self._last_error
            or str(getattr(self._detector, "message", "") or ""),
        }

    def status(self) -> dict[str, Any]:
        return self.get_status()

    async def start(
        self,
        target: str = TARGET_PERSON,
        *,
        home_preset: int | None = 1,
        color: str = "red",
        start_loop: bool = True,
    ) -> dict[str, Any]:
        normalized = str(target or "").strip().lower()
        if normalized not in TRACKING_TARGETS:
            return {
                "ok": False,
                "message": (
                    f"未知追踪目标 {target!r}，可选 person / dog / face / color"
                ),
                "tracking": self.get_status(),
            }
        if self._active:
            await self.stop(return_home=False)
        detector = self._injected_detector
        if detector is None:
            try:
                detector = await asyncio.to_thread(
                    self._detector_factory,
                    normalized,
                    models_dir=self._models_dir,
                    color=color,
                )
            except Exception as exc:  # noqa: BLE001 - model load isolation
                self._detector = None
                self._detector_name = ""
                self._active = False
                self._phase = PHASE_IDLE_LOST
                message = (
                    "追踪模型加载失败"
                    f"（{type(exc).__name__}），"
                    "请检查模型文件和依赖"
                )
                self._last_error = message
                return {
                    "ok": False,
                    "message": message,
                    "tracking": self.get_status(),
                }
        self._detector = detector
        self._detector_name = getattr(detector, "name", normalized)
        self._target = normalized
        self._color = str(color or "red")
        self._home_preset = (
            int(home_preset)
            if home_preset is not None and int(home_preset) > 0
            else None
        )
        if not getattr(detector, "ready", False):
            message = str(
                getattr(detector, "message", "")
                or "追踪模型不可用"
            )
            self._active = False
            self._phase = PHASE_IDLE_LOST
            self._last_error = message
            self._last_speed = 0
            self._last_direction = None
            return {
                "ok": False,
                "message": message,
                "tracking": self.get_status(),
            }
        now = self._clock()
        self._reset(now)
        self._active = True
        self._last_error = None
        self._phase = PHASE_IDLE_LOST
        self._phase_started = now
        self._stop_confirmed = False
        if start_loop:
            self._stop_event.clear()
            self._task = asyncio.create_task(
                self._run_loop(),
                name="auto-tracker",
            )
        return {
            "ok": True,
            "message": str(
                getattr(detector, "message", "")
                or "自动追踪已启动"
            ),
            "tracking": self.get_status(),
        }

    async def stop(self, return_home: bool = False) -> dict[str, Any]:
        self._active = False
        self._stop_event.set()
        task = self._task
        self._task = None
        await self._safe_stop(force=True)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
        if return_home:
            await self._goto_home()
        self._phase = PHASE_IDLE_LOST
        self._phase_started = self._clock()
        return {
            "ok": True,
            "message": "自动追踪已停止",
            "tracking": self.get_status(),
        }

    async def process_frame(
        self,
        frame: Any,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Testable single step; the background loop calls this too."""
        if not self._active:
            return self.get_status()
        current = self._clock() if now is None else float(now)
        if frame is None:
            await self._handle_target_lost(current)
            return self.get_status()
        try:
            detector = self._detector
            if detector is None:
                raise RuntimeError("tracker detector is missing")
            detection = await asyncio.to_thread(detector.detect, frame)
        except Exception as exc:  # noqa: BLE001 - safety stop on detector error
            logger.warning(
                "Auto tracker detector failed: %s",
                type(exc).__name__,
            )
            self._last_error = f"检测器异常（{type(exc).__name__}）"
            await self._safe_stop(force=True)
            self._phase = PHASE_IDLE_LOST
            self._phase_started = current
            return self.get_status()
        if detection is None:
            await self._handle_target_lost(current)
        else:
            await self._handle_target_detected(detection, current)
        return self.get_status()

    async def handle_stream_unavailable(
        self,
        now: float | None = None,
    ) -> dict[str, Any]:
        """Camera stream unavailable: STOP immediately and wait safely."""
        if not self._active:
            return self.get_status()
        current = self._clock() if now is None else float(now)
        await self._safe_stop()
        self._phase = PHASE_IDLE_LOST
        self._phase_started = current
        self._stream_unavailable = True
        self._last_error = "摄像头断流，已急停"
        return self.get_status()

    # ------------------------------------------------------------------
    # Background loop and stream access
    # ------------------------------------------------------------------
    async def _run_loop(self) -> None:
        interval = 1.0 / max(1.0, self._max_fps)
        try:
            while self._active and not self._stop_event.is_set():
                started = self._clock()
                try:
                    frame = await asyncio.to_thread(
                        self._stream.get_latest_frame
                    )
                    now = self._clock()
                    if not self._stream_connected() or frame is None:
                        await self.handle_stream_unavailable(now)
                    else:
                        await self.process_frame(frame)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - safety isolation
                    logger.warning(
                        "Auto tracker loop failed: %s",
                        type(exc).__name__,
                    )
                    self._last_error = f"追踪异常（{type(exc).__name__}）"
                    await self._safe_stop(force=True)
                elapsed = self._clock() - started
                await asyncio.sleep(max(0.0, interval - elapsed))
        except asyncio.CancelledError:
            pass
        finally:
            if self._active:
                await self._safe_stop()

    def _stream_connected(self) -> bool:
        connected = getattr(self._stream, "is_connected", None)
        if connected is None:
            connected_ok = True
        else:
            try:
                connected_ok = bool(connected)
            except Exception:  # noqa: BLE001 - status property isolation
                connected_ok = True
        if not connected_ok:
            return False
        status_getter = getattr(self._stream, "get_status", None)
        if callable(status_getter):
            try:
                age = status_getter().get("last_frame_age_s")
                if age is not None and float(age) > self._frame_stale_s:
                    return False
            except Exception:  # noqa: BLE001 - age check is optional
                pass
        return True

    # ------------------------------------------------------------------
    # Tracking / loss state machine
    # ------------------------------------------------------------------
    def _reset(self, now: float) -> None:
        self._phase = PHASE_IDLE_LOST
        self._phase_started = now
        self._last_cx = 0.0
        self._last_cy = 0.0
        self._vx = 0.0
        self._vy = 0.0
        self._last_target_time = None
        self._last_direction = None
        self._last_speed = 0
        self._last_motion_heartbeat = 0.0
        self._stop_confirmed = False
        self._patrol_direction = "left"
        self._patrol_leg_started = now
        self._stream_unavailable = False
        self._stream_last_frame = None

    async def _handle_target_detected(
        self,
        detection: Detection,
        now: float,
    ) -> None:
        box = detection.clamped()
        center_x, center_y = box.center_norm
        previous_time = self._last_target_time
        if previous_time is not None and now > previous_time:
            delta = now - previous_time
            if delta <= 1.0:
                instant_vx = (center_x - self._last_cx) / delta
                instant_vy = (center_y - self._last_cy) / delta
                alpha = 0.6
                self._vx = (
                    alpha * instant_vx
                    + (1.0 - alpha) * self._vx
                )
                self._vy = (
                    alpha * instant_vy
                    + (1.0 - alpha) * self._vy
                )
            else:
                self._vx = 0.0
                self._vy = 0.0
        else:
            self._vx = 0.0
            self._vy = 0.0
        self._last_cx = center_x
        self._last_cy = center_y
        self._last_target_time = now
        if self._phase != PHASE_TRACKING:
            self._phase = PHASE_TRACKING
            self._phase_started = now
            self._patrol_direction = "left"
            self._stream_unavailable = False
        self._last_error = None

        pred_x = center_x + self._vx * self._lead_sec
        pred_y = center_y + self._vy * self._lead_sec
        if (
            center_x != 0.0
            and self._vx * center_x < 0.0
            and abs(self._vx) * self._lead_sec >= abs(center_x)
        ):
            pred_x = 0.0
        if (
            center_y != 0.0
            and self._vy * center_y < 0.0
            and abs(self._vy) * self._lead_sec >= abs(center_y)
        ):
            pred_y = 0.0
        pred_x = max(-1.0, min(1.0, pred_x))
        pred_y = max(-1.0, min(1.0, pred_y))
        direction = direction_for_prediction(
            pred_x,
            pred_y,
            deadzone=self._deadzone,
        )
        if direction is None:
            await self._stop_motion()
            return
        speed = speed_for_prediction(
            pred_x,
            pred_y,
            self._vx,
            self._vy,
            deadzone=self._deadzone,
        )
        if speed <= 0:
            await self._stop_motion()
            return
        await self._send_motion(direction, speed, now)

    async def _handle_target_lost(self, now: float) -> None:
        if self._phase == PHASE_TRACKING:
            self._phase = PHASE_OCCLUSION_HOLD
            self._phase_started = now
            await self._stop_motion()
            return
        if self._phase == PHASE_OCCLUSION_HOLD:
            if (
                now - self._phase_started + 1e-9
                < self._occlusion_hold_s
            ):
                await self._stop_motion()
                return
            self._phase = PHASE_EXTRAPOLATE_CHASE
            self._phase_started = now
            direction = self._chase_direction()
            if direction is not None:
                await self._send_motion(
                    direction,
                    self._chase_speed,
                    now,
                )
            return
        if self._phase == PHASE_EXTRAPOLATE_CHASE:
            if (
                now - self._phase_started + 1e-9
                < self._extrapolate_s
            ):
                direction = self._chase_direction()
                if direction is not None:
                    await self._send_motion(
                        direction,
                        self._chase_speed,
                        now,
                    )
                return
            self._phase = PHASE_PATROL_SEARCH
            self._phase_started = now
            self._patrol_direction = "left"
            self._patrol_leg_started = now
            await self._send_motion(
                self._patrol_direction,
                self._patrol_speed,
                now,
            )
            return
        if self._phase == PHASE_PATROL_SEARCH:
            if (
                now - self._phase_started + 1e-9
                >= self._patrol_max_s
            ):
                await self._stop_motion()
                await self._goto_home()
                self._phase = PHASE_IDLE_LOST
                self._phase_started = now
                return
            if (
                now - self._patrol_leg_started + 1e-9
                >= self._patrol_leg_s
            ):
                self._patrol_direction = (
                    "right"
                    if self._patrol_direction == "left"
                    else "left"
                )
                self._patrol_leg_started = now
                await self._send_motion(
                    self._patrol_direction,
                    self._patrol_speed,
                    now,
                )
            else:
                await self._send_motion(
                    self._patrol_direction,
                    self._patrol_speed,
                    now,
                )
            return

    def _chase_direction(self) -> str | None:
        if max(abs(self._vx), abs(self._vy)) >= 0.15:
            return direction_for_prediction(
                self._vx,
                self._vy,
                deadzone=0.0,
            )
        if abs(self._last_cx) > 0.05 or abs(self._last_cy) > 0.05:
            return direction_for_prediction(
                self._last_cx,
                self._last_cy,
                deadzone=0.0,
            )
        return None

    # ------------------------------------------------------------------
    # PTZ command debounce + STOP safety
    # ------------------------------------------------------------------
    async def _send_motion(
        self,
        direction: str,
        speed: int,
        now: float,
    ) -> None:
        if not self._active:
            return
        clamped_speed = max(1, min(7, int(speed)))
        changed = (
            direction != self._last_direction
            or clamped_speed != self._last_speed
        )
        heartbeat_due = (
            now - self._last_motion_heartbeat >= self._heartbeat_s
        )
        if changed or heartbeat_due:
            try:
                result = await self._hik.ptz_start_continuous(
                    direction,
                    clamped_speed,
                    ttl_s=self._watchdog_ttl_s,
                )
            except Exception as exc:  # noqa: BLE001 - always fail safe
                logger.warning(
                    "PTZ continuous command failed: %s",
                    type(exc).__name__,
                )
                self._last_error = f"云台指令失败（{type(exc).__name__}）"
                await self._safe_stop(force=True)
                return
            if (
                isinstance(result, dict)
                and result.get("status") == "error"
            ):
                self._last_error = str(
                    result.get("message") or "云台不可用"
                )
                await self._safe_stop(force=True)
                return
            self._last_direction = direction
            self._last_speed = clamped_speed
            self._last_motion_heartbeat = now
            self._stop_confirmed = False

    async def _stop_motion(self, *, force: bool = False) -> None:
        already_stopped = (
            self._last_direction is None
            and self._last_speed == 0
            and self._stop_confirmed
        )
        if not force and already_stopped:
            return
        try:
            await self._hik.ptz_stop()
        except Exception as exc:  # noqa: BLE001 - stop must be best effort
            logger.warning(
                "PTZ STOP command failed: %s",
                type(exc).__name__,
            )
        finally:
            self._last_direction = None
            self._last_speed = 0
            self._last_motion_heartbeat = 0.0
            self._stop_confirmed = True

    async def _safe_stop(self, *, force: bool = False) -> None:
        try:
            await self._stop_motion(force=force)
        except Exception:  # noqa: BLE001 - never raise from safety path
            pass

    async def _goto_home(self) -> None:
        if self._home_preset is None:
            return
        preset = int(self._home_preset)
        if preset <= 0:
            return
        try:
            await self._hik.goto_preset(preset)
        except Exception as exc:  # noqa: BLE001 - optional home move
            logger.warning(
                "PTZ home preset failed: %s",
                type(exc).__name__,
            )
            self._last_error = f"回守护位失败（{type(exc).__name__}）"


def create_auto_tracker(
    *,
    stream: Any,
    hik: Any,
    models_dir: str | Path,
    **kwargs: Any,
) -> AutoTracker:
    """Factory used by ``main`` to keep app wiring easy to inspect."""
    return AutoTracker(
        stream=stream,
        hik=hik,
        models_dir=models_dir,
        **kwargs,
    )
