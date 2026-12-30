"""Single-connection EZVIZ RTSP audio/video fan-out.

The camera is reached strictly over the LAN on port 554 (RTSP).  One background
thread owns the single RTSP connection, demuxes video and audio, keeps only the
latest video frame in memory and emits 16 kHz / mono / s16le audio chunks to a
thread-safe queue.  Nothing is ever written to disk.

PyAV is imported lazily so the service can be imported and tested on machines
where the optional media stack is not installed.  The actual RTSP URL (which
contains the camera verification code) is never logged; all status and log
paths use :attr:`EzvizStreamConfig.redacted_rtsp_url`.
"""

from __future__ import annotations

import asyncio
import copy
import io
import logging
import queue
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import quote

from app.core.event_bus import EventBus

logger = logging.getLogger(__name__)

PLUGIN_ID: Final[str] = "ezviz"
MAIN_STREAM_PATH: Final[str] = "/h264/ch1/main/av_stream"
SUB_STREAM_PATH: Final[str] = "/h264/ch1/sub/av_stream"
DEFAULT_STREAM_PATH: Final[str] = MAIN_STREAM_PATH
DEFAULT_RTSP_PORT: Final[int] = 554
DEFAULT_USERNAME: Final[str] = "admin"
AUDIO_SAMPLE_RATE: Final[int] = 16000
AUDIO_CHUNK_SAMPLES: Final[int] = 320  # 20 ms at 16 kHz
AUDIO_CHUNK_BYTES: Final[int] = AUDIO_CHUNK_SAMPLES * 2
AUDIO_QUEUE_MAXSIZE: Final[int] = 64
DEFAULT_MAX_FPS: Final[float] = 15.0
RTSP_OPEN_TIMEOUT_S: Final[float] = 5.0
RECONNECT_DELAYS: Final[tuple[float, ...]] = (2.0, 4.0, 8.0, 16.0, 30.0)
STREAM_STATUS_EVENT: Final[str] = "ezviz.status"

FrameEncoder = Callable[[Any], bytes]
StreamOpener = Callable[["EzvizStreamConfig"], Any]


@dataclass(frozen=True, slots=True)
class EzvizStreamConfig:
    """Runtime EZVIZ stream configuration (verification code is secret)."""

    ip: str = ""
    verification_code: str = field(default="", repr=False)
    enabled: bool = True
    port: int = DEFAULT_RTSP_PORT
    username: str = DEFAULT_USERNAME
    stream_path: str = DEFAULT_STREAM_PATH

    @classmethod
    def from_mapping(
        cls,
        raw: Mapping[str, Any],
        *,
        enabled: bool | None = None,
    ) -> EzvizStreamConfig:
        code_raw = raw.get("verification_code")
        code = code_raw.strip() if isinstance(code_raw, str) else ""
        port_raw = raw.get("port", DEFAULT_RTSP_PORT)
        try:
            port = int(port_raw)
        except (TypeError, ValueError):
            port = DEFAULT_RTSP_PORT
        if port < 1 or port > 65535:
            port = DEFAULT_RTSP_PORT
        return cls(
            ip=str(raw.get("ip") or "").strip(),
            verification_code=code,
            enabled=(
                bool(enabled)
                if enabled is not None
                else bool(raw.get("enabled", True))
            ),
            port=port,
            username=(
                str(raw.get("username") or "").strip()
                or DEFAULT_USERNAME
            ),
            stream_path=(
                str(raw.get("stream_path") or "").strip()
                or DEFAULT_STREAM_PATH
            ),
        )

    @property
    def configured(self) -> bool:
        return bool(self.ip.strip() and self.verification_code.strip())

    @property
    def rtsp_path(self) -> str:
        path = self.stream_path.strip() or DEFAULT_STREAM_PATH
        if not path.startswith("/"):
            path = "/" + path
        return path

    @property
    def rtsp_url(self) -> str:
        user = quote(self.username, safe="")
        code = quote(self.verification_code, safe="")
        return (
            f"rtsp://{user}:{code}@{self.ip}:{self.port}"
            f"{self.rtsp_path}"
        )

    @property
    def redacted_rtsp_url(self) -> str:
        user = quote(self.username, safe="")
        return (
            f"rtsp://{user}:****@{self.ip}:{self.port}"
            f"{self.rtsp_path}"
        )


@dataclass(slots=True)
class StreamConnection:
    """An opened RTSP container plus the transport that succeeded."""

    container: Any
    transport: str


def _rtsp_options(transport: str) -> dict[str, str]:
    return {
        "rtsp_transport": transport,
        "fflags": "nobuffer",
        "flags": "low_delay",
        "max_delay": "0",
        "reorder_queue_size": "0",
        "stimeout": str(int(RTSP_OPEN_TIMEOUT_S * 1_000_000)),
    }


def safe_stream_error(exc: BaseException) -> str:
    """Return a short, secret-free RTSP error category."""
    text = str(exc).lower()
    name = type(exc).__name__
    if isinstance(exc, TimeoutError) or "timed out" in text or "timeout" in text:
        return "RTSP 连接超时"
    if "connection refused" in text:
        return "RTSP 连接被拒绝"
    if "401" in text or "unauthorized" in text:
        return "RTSP 认证失败（401）"
    if "403" in text or "forbidden" in text:
        return "RTSP 无访问权限（403）"
    if "404" in text or "not found" in text:
        return "RTSP 路径不存在（404）"
    if "invalid data found" in text:
        return "RTSP 流格式无法识别"
    return f"RTSP 拉流失败（{name}）"


def _open_rtsp_container(config: EzvizStreamConfig) -> StreamConnection:
    """Open the single RTSP connection, preferring UDP and falling back to TCP."""
    try:
        import av
    except ImportError as exc:  # pragma: no cover - optional media stack
        raise RuntimeError("PyAV 未安装，无法读取 RTSP 流") from exc

    deadline = time.monotonic() + RTSP_OPEN_TIMEOUT_S
    last_error: BaseException | None = None
    for transport in ("udp", "tcp"):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            container = av.open(
                config.rtsp_url,
                mode="r",
                options=_rtsp_options(transport),
                timeout=(remaining, remaining),
            )
            return StreamConnection(container=container, transport=transport)
        except Exception as exc:  # noqa: BLE001 - FFmpeg raises varied types
            last_error = exc
            logger.warning(
                "EZVIZ RTSP %s open failed via %s: %s",
                config.redacted_rtsp_url,
                transport.upper(),
                type(exc).__name__,
            )
    if last_error is not None:
        raise last_error
    raise TimeoutError("RTSP open timeout")


def _close_container(container: Any) -> None:
    close = getattr(container, "close", None)
    if not callable(close):
        return
    try:
        close()
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup
        logger.warning(
            "EZVIZ RTSP close failed: %s",
            type(exc).__name__,
        )


def _default_frame_encoder(frame: Any) -> bytes:
    """Encode the latest RGB frame as JPEG in memory only."""
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - optional media stack
        raise RuntimeError("Pillow 未安装，无法生成 JPEG") from exc
    buffer = io.BytesIO()
    if hasattr(frame, "save"):
        image = frame
    else:
        image = Image.fromarray(frame, mode="RGB")
    image.save(buffer, format="JPEG", quality=80)
    return buffer.getvalue()


def probe_rtsp_stream(
    config: EzvizStreamConfig,
    *,
    timeout_s: float = RTSP_OPEN_TIMEOUT_S,
    stream_opener: StreamOpener | None = None,
) -> dict[str, Any]:
    """Open the RTSP stream once and report stream information.

    The probe accepts a successful container open with at least one stream as
    success ("流信息即通过").  No frame is persisted.
    """
    started = time.monotonic()
    if not config.configured:
        return {
            "ok": False,
            "latency_ms": None,
            "message": "萤石尚未配置 IP 或验证码。",
            "detail": {
                "transport": None,
                "url": config.redacted_rtsp_url,
            },
        }
    opener = stream_opener or _open_rtsp_container
    container: Any = None
    transport: str | None = None
    try:
        opened = opener(config)
        if isinstance(opened, StreamConnection):
            container = opened.container
            transport = opened.transport
        else:
            container = opened
            transport = "unknown"
        video_streams = list(
            getattr(getattr(container, "streams", None), "video", []) or []
        )
        audio_streams = list(
            getattr(getattr(container, "streams", None), "audio", []) or []
        )
        if not video_streams and not audio_streams:
            raise RuntimeError("RTSP 流中没有可用的视频或音频流")
        detail = {
            "transport": transport,
            "url": config.redacted_rtsp_url,
            "streams": {
                "video": bool(video_streams),
                "audio": bool(audio_streams),
            },
        }
    except Exception as exc:
        latency = round((time.perf_counter() - started) * 1000)
        return {
            "ok": False,
            "latency_ms": latency,
            "message": safe_stream_error(exc),
            "detail": {
                "transport": transport,
                "url": config.redacted_rtsp_url,
            },
        }
    finally:
        if container is not None:
            _close_container(container)
    latency = round((time.perf_counter() - started) * 1000)
    return {
        "ok": True,
        "latency_ms": latency,
        "message": "RTSP 拉流正常",
        "detail": detail,
    }


class EzvizStreamService:
    """Own the single EZVIZ RTSP connection and its in-memory buffers."""

    def __init__(
        self,
        *,
        event_bus: EventBus | None = None,
        stream_opener: StreamOpener | None = None,
        frame_encoder: FrameEncoder | None = None,
        clock: Callable[[], float] = time.monotonic,
        reconnect_delays: Sequence[float] = RECONNECT_DELAYS,
        max_fps: float = DEFAULT_MAX_FPS,
    ) -> None:
        self._event_bus = event_bus
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stream_opener: StreamOpener = stream_opener or _open_rtsp_container
        self._frame_encoder: FrameEncoder = (
            frame_encoder or _default_frame_encoder
        )
        self._clock = clock
        self._reconnect_delays = tuple(
            max(0.0, float(value)) for value in reconnect_delays
        ) or RECONNECT_DELAYS
        self._max_fps = max(1.0, float(max_fps))
        self._min_frame_interval = 1.0 / self._max_fps

        self._config: EzvizStreamConfig | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._audio_callback_lock = threading.Lock()

        self._connected = False
        self._last_frame_ts: float | None = None
        self._latest_frame: Any | None = None
        self._latest_jpeg: bytes | None = None
        self._frame_times: deque[float] = deque(maxlen=120)
        self._fps = 0.0
        self._last_error: str | None = None
        self._reconnect_history: list[float] = []

        self._audio_queue: queue.Queue[bytes] = queue.Queue(
            maxsize=AUDIO_QUEUE_MAXSIZE
        )
        self._audio_callbacks: list[Callable[[bytes], Any]] = []

        self._resampler: Any | None = None
        self._audio_buffer = bytearray()

    # ------------------------------------------------------------------
    # Public lifecycle and status
    # ------------------------------------------------------------------
    def set_event_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._loop = loop

    @property
    def config(self) -> EzvizStreamConfig | None:
        return self._config

    @property
    def is_enabled(self) -> bool:
        return bool(self._config and self._config.enabled)

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def reconnect_history(self) -> list[float]:
        return list(self._reconnect_history)

    def start(self, config: EzvizStreamConfig | None = None) -> None:
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
        with self._lifecycle_lock:
            if config is not None:
                self._config = config
            if self._config is None or not self._config.enabled:
                self._stop_unlocked()
                self._set_connected(False, reason="disabled")
                return
            if not self._config.configured:
                self._stop_unlocked()
                self._set_connected(False, reason="not_configured")
                return
            if self._thread is not None and self._thread.is_alive():
                return
            self._start_unlocked()

    def stop(self, timeout: float = 6.0) -> None:
        with self._lifecycle_lock:
            self._stop_unlocked(timeout=timeout)

    def reload(self, config: EzvizStreamConfig) -> None:
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
        with self._lifecycle_lock:
            self._stop_unlocked()
            self._config = config
            if (
                config.enabled
                and config.configured
                and (self._thread is None or not self._thread.is_alive())
            ):
                self._start_unlocked()
            else:
                self._set_connected(False, reason="reloaded")

    async def astop(self, timeout: float = 6.0) -> None:
        await asyncio.to_thread(self.stop, timeout)

    async def areload(self, config: EzvizStreamConfig) -> None:
        await asyncio.to_thread(self.reload, config)

    def get_latest_frame(self) -> Any | None:
        with self._frame_lock:
            frame = self._latest_frame
        if frame is None:
            return None
        copy_method = getattr(frame, "copy", None)
        if callable(copy_method):
            try:
                return copy_method()
            except (TypeError, ValueError):
                pass
        try:
            return copy.deepcopy(frame)
        except Exception:  # noqa: BLE001 - best effort defensive copy
            return frame

    def get_latest_jpeg(self) -> bytes | None:
        with self._frame_lock:
            return self._latest_jpeg

    def get_audio_chunk(self, timeout: float = 0.0) -> bytes | None:
        try:
            return self._audio_queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def add_audio_callback(
        self,
        callback: Callable[[bytes], Any],
    ) -> None:
        with self._audio_callback_lock:
            self._audio_callbacks.append(callback)

    def remove_audio_callback(
        self,
        callback: Callable[[bytes], Any],
    ) -> None:
        with self._audio_callback_lock:
            try:
                self._audio_callbacks.remove(callback)
            except ValueError:
                pass

    def get_status(self) -> dict[str, Any]:
        now = self._clock()
        with self._frame_lock:
            last_ts = self._last_frame_ts
            fps = self._fps
        connected = self._connected
        config = self._config
        latency = None
        audio_size = self._audio_queue.qsize()
        if last_ts is not None:
            latency = max(0.0, now - last_ts)
        return {
            "enabled": bool(config and config.enabled),
            "connected": connected,
            "fps": round(float(fps), 2),
            "last_frame_ts": last_ts,
            "last_frame_age_s": (
                round(latency, 3) if latency is not None else None
            ),
            "audio_queue_size": audio_size,
            "reconnect_attempts": len(self._reconnect_history),
            "last_error": self._last_error,
            "rtsp_url": config.redacted_rtsp_url if config else None,
        }

    async def probe(
        self,
        config: EzvizStreamConfig | None = None,
        *,
        timeout_s: float = RTSP_OPEN_TIMEOUT_S,
    ) -> dict[str, Any]:
        cfg = config or self._config
        if cfg is None:
            return {
                "ok": False,
                "latency_ms": None,
                "message": "萤石尚未配置。",
                "detail": {"transport": None, "url": None},
            }
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(
                    probe_rtsp_stream,
                    cfg,
                    timeout_s=timeout_s,
                    stream_opener=self._stream_opener,
                ),
                timeout=timeout_s + 0.5,
            )
        except TimeoutError:
            return {
                "ok": False,
                "latency_ms": round(timeout_s * 1000),
                "message": f"RTSP 探测超时（{timeout_s:g} 秒）",
                "detail": {
                    "transport": None,
                    "url": cfg.redacted_rtsp_url,
                },
            }

    # ------------------------------------------------------------------
    # Lifecycle internals
    # ------------------------------------------------------------------
    def _start_unlocked(self) -> None:
        assert self._config is not None
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._reconnect_history.clear()
        self._last_error = None
        self._connected = False
        self._last_frame_ts = None
        self._latest_frame = None
        self._latest_jpeg = None
        self._frame_times.clear()
        self._fps = 0.0
        self._resampler = None
        self._audio_buffer.clear()
        self._drain_audio_queue()
        config = self._config
        thread = threading.Thread(
            target=self._stream_loop,
            args=(config,),
            name="ezviz-rtsp",
            daemon=True,
        )
        self._thread = thread
        thread.start()
        self._publish_status(reason="starting")

    def _stop_unlocked(self, timeout: float = 6.0) -> None:
        thread = self._thread
        if thread is None:
            self._set_connected(False, reason="stopped")
            return
        self._stop_event.set()
        if thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning(
                "EZVIZ RTSP stream thread did not stop within %.1fs",
                timeout,
            )
        else:
            self._thread = None
        self._set_connected(False, reason="stopped")

    def _drain_audio_queue(self) -> None:
        while True:
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                return

    # ------------------------------------------------------------------
    # Background stream loop
    # ------------------------------------------------------------------
    def _stream_loop(self, config: EzvizStreamConfig) -> None:
        attempt = 0
        try:
            while not self._stop_event.is_set():
                try:
                    self._run_stream_once(config)
                    if self._stop_event.is_set():
                        break
                    raise EOFError("RTSP stream ended")
                except Exception as exc:  # noqa: BLE001 - FFmpeg varied errors
                    if self._stop_event.is_set():
                        break
                    was_connected = self._connected
                    safe = safe_stream_error(exc)
                    self._set_connected(
                        False,
                        reason="disconnected",
                        error=safe,
                    )
                    if was_connected:
                        attempt = 0
                    index = min(attempt, len(self._reconnect_delays) - 1)
                    delay = self._reconnect_delays[index]
                    attempt += 1
                    self._reconnect_history.append(delay)
                    logger.warning(
                        "EZVIZ RTSP %s disconnected (%s); retrying in %.1fs",
                        config.redacted_rtsp_url,
                        safe,
                        delay,
                    )
                    if self._stop_event.wait(delay):
                        break
        finally:
            self._set_connected(False, reason="stopped")

    def _run_stream_once(self, config: EzvizStreamConfig) -> None:
        opened = self._stream_opener(config)
        if isinstance(opened, StreamConnection):
            container = opened.container
            transport = opened.transport
        else:
            container = opened
            transport = "unknown"
        video_stream = None
        audio_stream = None
        streams = getattr(container, "streams", None)
        try:
            video_list = list(
                getattr(streams, "video", []) or []
            )
            audio_list = list(
                getattr(streams, "audio", []) or []
            )
            video_stream = video_list[0] if video_list else None
            audio_stream = audio_list[0] if audio_list else None
            if video_stream is None and audio_stream is None:
                raise RuntimeError("RTSP 流中没有可用的视频或音频流")
            self._last_error = None
            self._set_connected(True, reason="connected")
            self._resampler = (
                self._build_resampler() if audio_stream is not None else None
            )
            demux_streams = [
                stream
                for stream in (video_stream, audio_stream)
                if stream is not None
            ]
            for packet in container.demux(*demux_streams):
                if self._stop_event.is_set():
                    break
                stream = getattr(packet, "stream", None)
                stream_type = getattr(stream, "type", "")
                try:
                    frames = packet.decode()
                except Exception as exc:  # noqa: BLE001 - decode errors
                    logger.warning(
                        "EZVIZ RTSP packet decode failed (%s): %s",
                        transport,
                        type(exc).__name__,
                    )
                    continue
                for frame in frames:
                    if self._stop_event.is_set():
                        break
                    if stream_type == "video":
                        self._handle_video_frame(frame)
                    elif stream_type == "audio":
                        self._handle_audio_frame(frame)
        finally:
            _close_container(container)
            self._resampler = None
            self._audio_buffer.clear()

    def _build_resampler(self) -> Any | None:
        try:
            import av
        except ImportError:  # pragma: no cover - optional media stack
            logger.warning("PyAV 未安装，EZVIZ 音频分流不可用")
            return None
        try:
            return av.AudioResampler(
                format="s16",
                layout="mono",
                rate=AUDIO_SAMPLE_RATE,
            )
        except Exception as exc:  # noqa: BLE001 - codec/resampler issue
            logger.warning(
                "EZVIZ audio resampler initialisation failed: %s",
                type(exc).__name__,
            )
            return None

    def _handle_video_frame(self, frame: Any) -> None:
        now = self._clock()
        with self._frame_lock:
            last = self._last_frame_ts
        if last is not None and (now - last) < self._min_frame_interval:
            return
        try:
            array = frame.to_ndarray(format="rgb24", copy=True)
        except Exception:  # noqa: BLE001 - already an array-like fake
            array = frame
        try:
            self._store_frame(array, now=now)
        except Exception as exc:  # noqa: BLE001 - encoder failure isolation
            logger.warning(
                "EZVIZ video frame store failed: %s",
                type(exc).__name__,
            )

    def _store_frame(
        self,
        frame: Any,
        *,
        now: float | None = None,
    ) -> bool:
        """Store only the latest frame; shared by tests and the stream thread."""
        if now is None:
            now = self._clock()
        with self._frame_lock:
            last = self._last_frame_ts
            if last is not None and (now - last) < self._min_frame_interval:
                return False
            jpeg = self._frame_encoder(frame)
            self._latest_frame = frame
            self._latest_jpeg = jpeg
            self._last_frame_ts = now
            self._frame_times.append(now)
            cutoff = now - 1.0
            while self._frame_times and self._frame_times[0] < cutoff:
                self._frame_times.popleft()
            self._fps = float(len(self._frame_times))
        return True

    def _handle_audio_frame(self, frame: Any) -> None:
        resampler = self._resampler
        if resampler is None:
            return
        try:
            resampled = resampler.resample(frame)
        except Exception as exc:  # noqa: BLE001 - audio decode issue
            logger.warning(
                "EZVIZ audio resample failed: %s",
                type(exc).__name__,
            )
            return
        if resampled is None:
            return
        for item in resampled:
            try:
                array = item.to_ndarray()
                pcm = array.reshape(-1).astype("<i2", copy=False).tobytes()
            except Exception as exc:  # noqa: BLE001 - audio conversion issue
                logger.warning(
                    "EZVIZ audio frame conversion failed: %s",
                    type(exc).__name__,
                )
                continue
            self._audio_buffer.extend(pcm)
            while len(self._audio_buffer) >= AUDIO_CHUNK_BYTES:
                chunk = bytes(self._audio_buffer[:AUDIO_CHUNK_BYTES])
                del self._audio_buffer[:AUDIO_CHUNK_BYTES]
                if len(chunk) > 0:
                    self._emit_audio(chunk)

    def _emit_audio(self, pcm: bytes) -> None:
        try:
            self._audio_queue.put_nowait(pcm)
        except queue.Full:
            try:
                self._audio_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._audio_queue.put_nowait(pcm)
            except queue.Full:
                pass
        with self._audio_callback_lock:
            callbacks = list(self._audio_callbacks)
        for callback in callbacks:
            try:
                callback(pcm)
            except Exception as exc:  # noqa: BLE001 - isolate T13 consumers
                logger.warning(
                    "EZVIZ audio callback failed: %s",
                    type(exc).__name__,
                )

    # ------------------------------------------------------------------
    # Status event publication
    # ------------------------------------------------------------------
    def _set_connected(
        self,
        connected: bool,
        *,
        reason: str,
        error: str | None = None,
    ) -> bool:
        changed = self._connected != bool(connected)
        self._connected = bool(connected)
        if error is not None:
            self._last_error = error
        if changed:
            self._publish_status(reason=reason)
        return changed

    def _status_payload(self, *, reason: str) -> dict[str, Any]:
        config = self._config
        return {
            "enabled": bool(config and config.enabled),
            "connected": self._connected,
            "fps": round(float(self._fps), 2),
            "last_frame_ts": self._last_frame_ts,
            "reason": reason,
            "last_error": self._last_error,
            "rtsp_url": config.redacted_rtsp_url if config else None,
        }

    def _publish_status(self, *, reason: str) -> None:
        if self._event_bus is None or self._loop is None:
            return
        if self._loop.is_closed():
            return
        payload = self._status_payload(reason=reason)
        try:
            future = asyncio.run_coroutine_threadsafe(
                self._publish_status_async(payload),
                self._loop,
            )
        except RuntimeError:
            return
        future.add_done_callback(_ignore_future_exception)

    async def _publish_status_async(
        self,
        payload: Mapping[str, Any],
    ) -> None:
        if self._event_bus is None:
            return
        try:
            await self._event_bus.publish(
                STREAM_STATUS_EVENT,
                dict(payload),
            )
        except Exception:  # noqa: BLE001 - closed bus during shutdown
            pass


def _ignore_future_exception(future: asyncio.Future[Any]) -> None:
    try:
        future.exception()
    except (asyncio.CancelledError, Exception):
        pass


# Name used by docs/02_BACKEND_SPEC.md section 6.1.
EzvizStreamManager = EzvizStreamService
