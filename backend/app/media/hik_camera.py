"""Hikvision private-protocol PTZ control for the EZVIZ CS-C6CN-3B2WFR.

Two transport modes are supported:

* ``linux_sdk`` — load the mounted Linux x64 ``libhcnetsdk.so`` and call the
  private 8000-port API through ``ctypes``;
* ``bridge`` — forward commands to the optional Windows 64-bit bridge process
  (``scripts/win_hik_bridge.py``) with a shared token;
* ``rtsp_only`` — graceful fallback when neither transport is available.

All PTZ calls run on one dedicated worker thread fed by a ``queue.Queue``.  The
FastAPI event loop is never blocked by a blocking SDK call.  Every move sends an
explicit STOP after the bounded duration and during shutdown.

The camera verification code and the bridge token are never logged or included
in tool/status responses.
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import logging
import os
import queue
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

import httpx

logger = logging.getLogger(__name__)

PLUGIN_ID: Final[str] = "ezviz"
DEFAULT_PTZ_PORT: Final[int] = 8000
DURATION_MIN_MS: Final[int] = 100
DURATION_MAX_MS: Final[int] = 3000
SPEED_MIN: Final[int] = 1
SPEED_MAX: Final[int] = 7
BRIDGE_TOKEN_HEADER: Final[str] = "X-Bridge-Token"
DEFAULT_BRIDGE_TIMEOUT_S: Final[float] = 2.0
DEFAULT_CONTINUOUS_TTL_S: Final[float] = 0.8
WATCHDOG_POLL_S: Final[float] = 0.05

PTZ_COMMANDS: Final[dict[str, int]] = {
    "up": 21,
    "down": 22,
    "left": 23,
    "right": 24,
    "up_left": 25,
    "up_right": 26,
    "down_left": 27,
    "down_right": 28,
}
PRESET_COMMANDS: Final[dict[str, int]] = {
    "set": 8,
    "clear": 9,
    "goto": 39,
}

LONG = ctypes.c_int32
DWORD = ctypes.c_uint32
WORD = ctypes.c_uint16
BOOL = ctypes.c_int


class HikError(RuntimeError):
    """Base error for the private-protocol camera controller."""


class HikSDKUnavailable(HikError):
    """The Linux HCNetSDK shared library is not available."""


class HikSDKError(HikError):
    """The HCNetSDK returned an error or was used before initialisation."""


class HikLoginError(HikError):
    """Camera login failed; the message only contains the numeric error code."""


def fallback_local_password(verification_code: str) -> bytes:
    """Return the firmware fallback password ``md5(code)[8:24]``."""
    digest = hashlib.md5(
        verification_code.encode("utf-8")
    ).hexdigest()
    return digest[8:24].encode("ascii")


def clamp_duration_ms(value: Any) -> int:
    try:
        duration = int(value)
    except (TypeError, ValueError):
        duration = 500
    return max(DURATION_MIN_MS, min(DURATION_MAX_MS, duration))


def clamp_speed(value: Any) -> int:
    try:
        speed = int(value)
    except (TypeError, ValueError):
        speed = 4
    return max(SPEED_MIN, min(SPEED_MAX, speed))


@dataclass(frozen=True, slots=True)
class HikCameraConfig:
    """Camera credentials and transport paths for PTZ control."""

    camera_ip: str = ""
    username: str = "admin"
    verification_code: str = field(default="", repr=False)
    ptz_port: int = DEFAULT_PTZ_PORT
    sdk_dir: str = ""
    bridge_url: str = ""
    bridge_token: str = field(default="", repr=False)
    bridge_timeout_s: float = DEFAULT_BRIDGE_TIMEOUT_S
    enabled: bool = True

    @classmethod
    def from_settings(
        cls,
        settings: Any,
        ezviz: Mapping[str, Any],
    ) -> HikCameraConfig:
        raw_token = getattr(settings, "hik_bridge_token", "")
        token = (
            raw_token.get_secret_value()
            if hasattr(raw_token, "get_secret_value")
            else raw_token
        )
        return cls(
            camera_ip=str(ezviz.get("ip") or "").strip(),
            username=(
                str(ezviz.get("username") or "").strip() or "admin"
            ),
            verification_code=str(
                ezviz.get("verification_code") or ""
            ),
            ptz_port=DEFAULT_PTZ_PORT,
            sdk_dir=str(getattr(settings, "hik_sdk_dir", "") or "").strip(),
            bridge_url=(
                str(getattr(settings, "hik_bridge_url", "") or "")
                .strip()
                .rstrip("/")
            ),
            bridge_token=str(token or "").strip(),
            bridge_timeout_s=float(
                getattr(
                    settings,
                    "hik_bridge_timeout_s",
                    DEFAULT_BRIDGE_TIMEOUT_S,
                )
            ),
            enabled=bool(ezviz.get("enabled", True)),
        )

    @property
    def configured(self) -> bool:
        return bool(
            self.camera_ip.strip()
            and self.verification_code.strip()
        )


class HikLinuxSDK:
    """Thin ctypes wrapper around the Linux x64 HCNetSDK."""

    def __init__(
        self,
        sdk_dir: str = "",
        *,
        library: Any | None = None,
    ) -> None:
        self._sdk_dir = str(sdk_dir or "").strip()
        self._lib: Any | None = library
        self._user_id = -1
        self._channel = 1
        self._device_info: Any | None = None
        self._initialized = False
        self._logged_in = False

    def load(self) -> None:
        if self._lib is not None:
            return
        if not self._sdk_dir:
            raise HikSDKUnavailable("HIK_SDK_DIR is empty")
        sdk_root = Path(self._sdk_dir)
        library_path = sdk_root / "libhcnetsdk.so"
        if not library_path.is_file():
            raise HikSDKUnavailable(
                "libhcnetsdk.so is not mounted in HIK_SDK_DIR"
            )
        paths = [
            str(sdk_root),
            str(sdk_root / "HCNetSDKCom"),
        ]
        current = os.environ.get("LD_LIBRARY_PATH", "")
        existing = [part for part in current.split(":") if part]
        for path in reversed(paths):
            if path not in existing:
                existing.insert(0, path)
        os.environ["LD_LIBRARY_PATH"] = ":".join(existing)
        try:
            self._lib = ctypes.CDLL(str(library_path))
        except OSError as exc:
            raise HikSDKUnavailable(
                "HCNetSDK shared library could not be loaded"
            ) from exc
        self._bind_signatures()

    def _bind_signatures(self) -> None:
        lib = self._lib
        if lib is None:
            raise HikSDKUnavailable("HCNetSDK is not loaded")
        try:
            lib.NET_DVR_Init.argtypes = []
            lib.NET_DVR_Init.restype = BOOL
            lib.NET_DVR_SetConnectTime.argtypes = [DWORD, DWORD]
            lib.NET_DVR_SetConnectTime.restype = BOOL
            lib.NET_DVR_Login_V30.argtypes = [
                ctypes.c_char_p,
                WORD,
                ctypes.c_char_p,
                ctypes.c_char_p,
                ctypes.c_void_p,
            ]
            lib.NET_DVR_Login_V30.restype = LONG
            lib.NET_DVR_GetLastError.argtypes = []
            lib.NET_DVR_GetLastError.restype = DWORD
            lib.NET_DVR_PTZControlWithSpeed_Other.argtypes = [
                LONG,
                LONG,
                DWORD,
                DWORD,
                DWORD,
            ]
            lib.NET_DVR_PTZControlWithSpeed_Other.restype = BOOL
            lib.NET_DVR_PTZControl_Other.argtypes = [
                LONG,
                LONG,
                DWORD,
                DWORD,
            ]
            lib.NET_DVR_PTZControl_Other.restype = BOOL
            lib.NET_DVR_PTZPreset_Other.argtypes = [
                LONG,
                LONG,
                DWORD,
                DWORD,
            ]
            lib.NET_DVR_PTZPreset_Other.restype = BOOL
            lib.NET_DVR_Logout.argtypes = [LONG]
            lib.NET_DVR_Logout.restype = BOOL
            lib.NET_DVR_Cleanup.argtypes = []
            lib.NET_DVR_Cleanup.restype = BOOL
        except AttributeError as exc:
            raise HikSDKUnavailable(
                "required HCNetSDK symbol is missing"
            ) from exc

    def initialize(self) -> None:
        lib = self._lib
        if lib is None:
            raise HikSDKUnavailable("HCNetSDK is not loaded")
        if not lib.NET_DVR_Init():
            raise HikSDKError(
                f"NET_DVR_Init failed (error={self.get_last_error()})"
            )
        lib.NET_DVR_SetConnectTime(3000, 1)
        self._initialized = True

    def login(
        self,
        camera_ip: str,
        username: str,
        verification_code: str,
        port: int = DEFAULT_PTZ_PORT,
        *,
        device_info: Any | None = None,
    ) -> int:
        lib = self._lib
        if lib is None:
            raise HikSDKUnavailable("HCNetSDK is not loaded")
        info = (
            device_info
            if device_info is not None
            else ctypes.create_string_buffer(256)
        )
        self._device_info = info
        try:
            user_id = int(
                lib.NET_DVR_Login_V30(
                    camera_ip.encode("utf-8"),
                    int(port),
                    username.encode("utf-8"),
                    verification_code.encode("utf-8"),
                    info,
                )
            )
            if user_id < 0 and int(lib.NET_DVR_GetLastError()) == 1:
                fallback = fallback_local_password(verification_code)
                user_id = int(
                    lib.NET_DVR_Login_V30(
                        camera_ip.encode("utf-8"),
                        int(port),
                        b"EZ_LOCAL_USER",
                        fallback,
                        info,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - never expose raw SDK args
            raise HikLoginError(
                f"HCNetSDK login call failed ({type(exc).__name__})"
            ) from exc
        if user_id < 0:
            error_code = self.get_last_error()
            raise HikLoginError(
                f"HCNetSDK login failed (error={error_code})"
            )
        self._user_id = user_id
        raw = getattr(info, "raw", b"")
        channel = 1
        if isinstance(raw, (bytes, bytearray)) and len(raw) > 53:
            channel = int(raw[53]) or 1
        self._channel = channel
        self._logged_in = True
        return user_id

    def ptz_move(
        self,
        direction: str,
        *,
        speed: int = 4,
        stop: bool = False,
    ) -> bool:
        lib = self._require_logged_in()
        command = PTZ_COMMANDS.get(direction.strip().lower())
        if command is None:
            raise ValueError(f"unknown PTZ direction {direction!r}")
        speed_value = clamp_speed(speed)
        dw_stop = 1 if stop else 0
        ok = bool(
            lib.NET_DVR_PTZControlWithSpeed_Other(
                self._user_id,
                self._channel,
                command,
                dw_stop,
                speed_value,
            )
        )
        if not ok:
            ok = bool(
                lib.NET_DVR_PTZControl_Other(
                    self._user_id,
                    self._channel,
                    command,
                    dw_stop,
                )
            )
        return ok

    def ptz_preset(self, action: str, preset_index: int) -> bool:
        lib = self._require_logged_in()
        command = PRESET_COMMANDS.get(action.strip().lower())
        if command is None:
            raise ValueError(f"unknown PTZ preset action {action!r}")
        index = int(preset_index)
        if index < 1 or index > 256:
            raise ValueError("preset_index must be between 1 and 256")
        return bool(
            lib.NET_DVR_PTZPreset_Other(
                self._user_id,
                self._channel,
                command,
                index,
            )
        )

    def get_last_error(self) -> int:
        lib = self._lib
        if lib is None:
            return 0
        try:
            return int(lib.NET_DVR_GetLastError())
        except Exception:  # noqa: BLE001 - defensive SDK call
            return 0

    def logout(self) -> None:
        if self._logged_in and self._lib is not None:
            try:
                self._lib.NET_DVR_Logout(self._user_id)
            except Exception:  # noqa: BLE001 - best effort
                pass
        self._logged_in = False
        self._user_id = -1

    def cleanup(self) -> None:
        if self._initialized and self._lib is not None:
            try:
                self._lib.NET_DVR_Cleanup()
            except Exception:  # noqa: BLE001 - best effort
                pass
        self._initialized = False

    def shutdown(self) -> None:
        self.logout()
        self.cleanup()

    def _require_logged_in(self) -> Any:
        if self._lib is None:
            raise HikSDKUnavailable("HCNetSDK is not loaded")
        if not self._logged_in:
            raise HikSDKError("HCNetSDK is not logged in")
        return self._lib


# Name used by CAMERA_SDK_GUIDE.md / docs/02_BACKEND_SPEC.md section 6.1.1.
HikCameraSDK = HikLinuxSDK


@dataclass(slots=True)
class _PtzCommand:
    action: str
    payload: dict[str, Any]
    future: asyncio.Future[dict[str, Any]] | None = None


def _resolve_future(
    future: asyncio.Future[dict[str, Any]] | None,
    result: dict[str, Any],
) -> None:
    if future is None or future.done():
        return
    loop = future.get_loop()
    if loop.is_closed():
        return
    try:
        loop.call_soon_threadsafe(_set_future_result, future, result)
    except RuntimeError:
        pass


def _set_future_result(
    future: asyncio.Future[dict[str, Any]],
    result: dict[str, Any],
) -> None:
    if not future.done():
        future.set_result(result)


class HikCameraController:
    """Serial async PTZ controller with automatic transport degradation."""

    def __init__(
        self,
        config: HikCameraConfig | None = None,
        *,
        sdk_factory: Callable[[HikCameraConfig], Any] | None = None,
        bridge_client_factory: Callable[..., Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._sdk_factory = sdk_factory
        self._bridge_client_factory = (
            bridge_client_factory or httpx.Client
        )
        self._clock = clock
        self._loop: asyncio.AbstractEventLoop | None = None
        self._queue: queue.Queue[_PtzCommand] = queue.Queue()
        self._worker: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lifecycle_lock = threading.Lock()
        self._initialized = threading.Event()
        self._sdk: Any | None = None
        self._mode = self._detect_initial_mode(config)
        self._available = False
        self._last_error: str | None = None
        self._active_direction: str | None = None
        self._active_speed = 4
        self._continuous_direction: str | None = None
        self._continuous_speed = 4
        self._continuous_deadline = 0.0

    # ------------------------------------------------------------------
    # Public state
    # ------------------------------------------------------------------
    @property
    def mode(self) -> str:
        return self._mode

    @property
    def available(self) -> bool:
        return self._available

    @property
    def is_enabled(self) -> bool:
        return bool(self._config and self._config.enabled)

    def set_event_loop(self, loop: asyncio.AbstractEventLoop | None) -> None:
        self._loop = loop

    def status(self) -> dict[str, Any]:
        return {
            "mode": self._mode,
            "available": self._available,
            "enabled": bool(self._config and self._config.enabled),
            "worker_alive": bool(
                self._worker is not None and self._worker.is_alive()
            ),
            "initialized": self._initialized.is_set(),
            "last_error": self._last_error,
            "continuous_direction": self._continuous_direction,
            "continuous_speed": self._continuous_speed,
            "continuous_active": self._continuous_direction is not None,
        }

    def start(self, config: HikCameraConfig | None = None) -> None:
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
        with self._lifecycle_lock:
            if config is not None:
                self._config = config
            if self._config is None:
                self._mode = "rtsp_only"
                self._available = False
                return
            if self._worker is not None and self._worker.is_alive():
                return
            self._start_unlocked()

    def stop(self, timeout: float = 6.0) -> None:
        with self._lifecycle_lock:
            self._stop_unlocked(timeout=timeout)

    def reload(self, config: HikCameraConfig) -> None:
        if self._loop is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                pass
        with self._lifecycle_lock:
            self._stop_unlocked()
            self._config = config
            if self._worker is None or not self._worker.is_alive():
                self._start_unlocked()

    async def astop(self, timeout: float = 6.0) -> None:
        await asyncio.to_thread(self.stop, timeout)

    async def areload(self, config: HikCameraConfig) -> None:
        await asyncio.to_thread(self.reload, config)

    async def play_audio_file(self, path: str | Path) -> dict[str, Any]:
        """Reserved camera-speaker hook for TTS playback.

        The hook is deliberately safe: ``rtsp_only`` returns immediately, and
        SDK/bridge modes receive the audio bytes without blocking the PTZ
        worker.  Actual Hikvision voice forwarding is completed on the
        transport side; failures stay non-fatal for TTS.
        """
        mode = self._mode
        if mode == "rtsp_only":
            return {
                "ok": False,
                "mode": mode,
                "skipped": True,
                "message": "云台仅 RTSP 模式，跳过摄像头喇叭播报",
            }
        if self._config is None:
            return {
                "ok": False,
                "mode": mode,
                "skipped": True,
                "message": "摄像头尚未配置",
            }
        audio_path = Path(path)
        if not audio_path.is_file():
            return {
                "ok": False,
                "mode": mode,
                "skipped": True,
                "message": "待播报音频文件不存在",
            }
        if mode == "bridge":
            try:
                audio_bytes = await asyncio.to_thread(
                    audio_path.read_bytes
                )
                payload = {
                    "filename": audio_path.name,
                    "audio_base64": base64.b64encode(audio_bytes).decode(
                        "ascii"
                    ),
                }
                result = await asyncio.to_thread(
                    self._bridge_request,
                    "/voice",
                    payload,
                    timeout=max(self._bridge_timeout(), 5.0),
                )
            except Exception as exc:  # noqa: BLE001 - optional speaker path
                logger.warning(
                    "HIK bridge voice playback failed: %s",
                    type(exc).__name__,
                )
                return {
                    "ok": False,
                    "mode": "bridge",
                    "message": "Windows Bridge 语音喊话失败",
                }
            return {
                "ok": bool(result.get("ok")),
                "mode": "bridge",
                "message": str(
                    result.get("message")
                    or "Windows Bridge 语音喊话不可用"
                ),
            }
        if mode == "linux_sdk":
            sdk = self._sdk
            voice_play = getattr(sdk, "play_audio_file", None)
            if not callable(voice_play):
                return {
                    "ok": False,
                    "mode": "linux_sdk",
                    "skipped": True,
                    "message": "HCNetSDK 语音喊话尚未启用",
                }
            try:
                result = await asyncio.to_thread(
                    voice_play,
                    str(audio_path),
                )
            except Exception as exc:  # noqa: BLE001 - optional speaker path
                logger.warning(
                    "HIK SDK voice playback failed: %s",
                    type(exc).__name__,
                )
                return {
                    "ok": False,
                    "mode": "linux_sdk",
                    "message": "HCNetSDK 语音喊话失败",
                }
            return {
                "ok": bool(result),
                "mode": "linux_sdk",
                "message": "HCNetSDK 语音喊话",
            }
        return {
            "ok": False,
            "mode": mode,
            "skipped": True,
            "message": "未知云台模式，跳过喇叭播报",
        }

    async def probe(self) -> dict[str, Any]:
        if not self._initialized.is_set():
            await asyncio.to_thread(self._initialized.wait, 2.0)
        mode = self._mode
        if mode == "linux_sdk":
            if self._sdk is not None and self._available:
                return {
                    "mode": "linux_sdk",
                    "available": True,
                    "detail": "Linux HCNetSDK 已登录",
                }
            return {
                "mode": "linux_sdk",
                "available": False,
                "detail": self._last_error
                or "Linux HCNetSDK 未登录",
            }
        if mode == "bridge":
            health = await asyncio.to_thread(self._probe_bridge_sync)
            if health.get("ok") and health.get("logged_in", True):
                self._available = True
                self._last_error = None
                return {
                    "mode": "bridge",
                    "available": True,
                    "detail": "Windows Bridge 可用",
                }
            self._mode = "rtsp_only"
            self._available = False
            self._last_error = "Windows Bridge 不可用，已降级为仅 RTSP"
            return {
                "mode": "rtsp_only",
                "available": False,
                "detail": self._last_error,
            }
        return {
            "mode": "rtsp_only",
            "available": False,
            "detail": self._last_error
            or "未挂载 HCNetSDK 且未配置 Windows Bridge",
        }

    async def move(
        self,
        direction: str,
        *,
        duration_ms: int = 500,
        speed: int = 4,
    ) -> dict[str, Any]:
        normalized = str(direction).strip().lower()
        if normalized not in PTZ_COMMANDS:
            return {
                "status": "error",
                "message": f"未知云台方向: {direction!r}",
            }
        duration = clamp_duration_ms(duration_ms)
        speed_value = clamp_speed(speed)
        if self._mode == "rtsp_only":
            return {
                "status": "error",
                "message": "云台不可用：当前为 rtsp_only 模式",
                "mode": self._mode,
            }
        if self._worker is None or not self._worker.is_alive():
            return {
                "status": "error",
                "message": "云台控制线程尚未就绪",
                "mode": self._mode,
            }
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._queue.put(
            _PtzCommand(
                action="move",
                payload={
                    "direction": normalized,
                    "duration_ms": duration,
                    "speed": speed_value,
                },
                future=future,
            )
        )
        try:
            return await asyncio.wait_for(
                future,
                timeout=duration / 1000.0 + 6.0,
            )
        except TimeoutError:
            return {
                "status": "error",
                "message": "云台指令超时",
                "mode": self._mode,
            }

    async def goto_preset(self, preset_index: int) -> dict[str, Any]:
        return await self._preset_request("goto", preset_index)

    async def ptz_start_continuous(
        self,
        direction: str,
        speed: int = 4,
        *,
        ttl_s: float = DEFAULT_CONTINUOUS_TTL_S,
    ) -> dict[str, Any]:
        """Queue an immediate continuous PTZ start with watchdog TTL.

        The call never waits for the SDK / bridge round-trip.  The worker
        thread extends the watchdog deadline on every refresh and sends STOP
        automatically if no refresh arrives before it expires.
        """
        normalized = str(direction).strip().lower()
        if normalized not in PTZ_COMMANDS:
            return {
                "status": "error",
                "message": f"未知云台方向: {direction!r}",
            }
        if self._mode == "rtsp_only":
            return {
                "status": "error",
                "message": "云台不可用：当前为 rtsp_only 模式",
                "mode": self._mode,
            }
        if self._worker is None or not self._worker.is_alive():
            return {
                "status": "error",
                "message": "云台控制线程尚未就绪",
                "mode": self._mode,
            }
        try:
            ttl = min(5.0, max(0.1, float(ttl_s)))
        except (TypeError, ValueError):
            ttl = DEFAULT_CONTINUOUS_TTL_S
        speed_value = clamp_speed(speed)
        self._queue.put(
            _PtzCommand(
                action="continuous",
                payload={
                    "direction": normalized,
                    "speed": speed_value,
                    "ttl_s": ttl,
                },
            )
        )
        return {
            "status": "ok",
            "direction": normalized,
            "speed": speed_value,
            "ttl_s": ttl,
            "queued": True,
            "mode": self._mode,
        }

    async def ptz_stop(self) -> dict[str, Any]:
        """Queue an urgent STOP (the watchdog is a second safety layer)."""
        if self._mode == "rtsp_only":
            return {
                "status": "error",
                "message": "云台不可用：当前为 rtsp_only 模式",
                "mode": self._mode,
            }
        if self._worker is None or not self._worker.is_alive():
            return {
                "status": "error",
                "message": "云台控制线程尚未就绪",
                "mode": self._mode,
            }
        self._queue.put(_PtzCommand(action="continuous_stop", payload={}))
        return {
            "status": "ok",
            "queued": True,
            "mode": self._mode,
        }

    async def set_preset(self, preset_index: int) -> dict[str, Any]:
        return await self._preset_request("set", preset_index)

    async def clear_preset(self, preset_index: int) -> dict[str, Any]:
        return await self._preset_request("clear", preset_index)

    async def _preset_request(
        self,
        action: str,
        preset_index: int,
    ) -> dict[str, Any]:
        index = int(preset_index)
        if index < 1 or index > 256:
            return {
                "status": "error",
                "message": "preset_index 必须在 1 ~ 256 之间",
            }
        if self._mode == "rtsp_only":
            return {
                "status": "error",
                "message": "云台不可用：当前为 rtsp_only 模式",
                "mode": self._mode,
            }
        if self._worker is None or not self._worker.is_alive():
            return {
                "status": "error",
                "message": "云台控制线程尚未就绪",
                "mode": self._mode,
            }
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._queue.put(
            _PtzCommand(
                action="preset",
                payload={
                    "preset_action": action,
                    "preset_index": index,
                },
                future=future,
            )
        )
        try:
            return await asyncio.wait_for(future, timeout=8.0)
        except TimeoutError:
            return {
                "status": "error",
                "message": "云台预置点指令超时",
                "mode": self._mode,
            }

    # ------------------------------------------------------------------
    # Worker lifecycle
    # ------------------------------------------------------------------
    def _detect_initial_mode(
        self,
        config: HikCameraConfig | None,
    ) -> str:
        if config is None:
            return "rtsp_only"
        if self._sdk_factory is not None:
            return "linux_sdk"
        if config.sdk_dir:
            library_path = Path(config.sdk_dir) / "libhcnetsdk.so"
            if library_path.is_file():
                return "linux_sdk"
        if config.bridge_url:
            return "bridge"
        return "rtsp_only"

    def _start_unlocked(self) -> None:
        assert self._config is not None
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._initialized.clear()
        self._mode = self._detect_initial_mode(self._config)
        self._available = False
        self._last_error = None
        self._sdk = None
        self._active_direction = None
        self._continuous_direction = None
        self._continuous_speed = 4
        self._continuous_deadline = 0.0
        self._drain_commands("云台控制器正在重启")
        thread = threading.Thread(
            target=self._worker_loop,
            args=(self._config,),
            name="hik-ptz",
            daemon=True,
        )
        self._worker = thread
        thread.start()

    def _stop_unlocked(self, timeout: float = 6.0) -> None:
        thread = self._worker
        if thread is None:
            self._available = False
            return
        self._stop_event.set()
        self._drain_commands("云台控制器已停止")
        self._queue.put(_PtzCommand("shutdown", {}, None))
        if thread is not threading.current_thread():
            thread.join(timeout=timeout)
        if thread.is_alive():
            logger.warning(
                "HIK PTZ worker did not stop within %.1fs",
                timeout,
            )
        else:
            self._worker = None
        self._available = False

    def _drain_commands(self, message: str) -> None:
        while True:
            try:
                command = self._queue.get_nowait()
            except queue.Empty:
                return
            _resolve_future(
                command.future,
                {
                    "status": "error",
                    "message": message,
                    "mode": self._mode,
                },
            )

    def _worker_loop(self, config: HikCameraConfig) -> None:
        self._initialize_transport(config)
        self._initialized.set()
        try:
            while not self._stop_event.is_set():
                try:
                    command = self._queue.get(timeout=WATCHDOG_POLL_S)
                except queue.Empty:
                    self._watchdog()
                    continue
                if command.action == "shutdown":
                    break
                if command.action == "move":
                    result = self._execute_move(
                        command.payload,
                    )
                elif command.action == "preset":
                    result = self._execute_preset(
                        command.payload,
                    )
                elif command.action == "continuous":
                    result = self._execute_continuous(
                        command.payload,
                    )
                elif command.action == "continuous_stop":
                    result = self._execute_continuous_stop()
                else:
                    result = {
                        "status": "error",
                        "message": "未知云台指令",
                    }
                _resolve_future(command.future, result)
                self._watchdog()
        finally:
            self._cleanup_transport()
            self._initialized.set()
            self._available = False

    def _initialize_transport(self, config: HikCameraConfig) -> None:
        mode = self._detect_initial_mode(config)
        self._mode = mode
        if mode == "linux_sdk":
            sdk: Any | None = None
            try:
                if self._sdk_factory is not None:
                    sdk = self._sdk_factory(config)
                else:
                    sdk = HikLinuxSDK(sdk_dir=config.sdk_dir)
                sdk.load()
                sdk.initialize()
                sdk.login(
                    config.camera_ip,
                    config.username,
                    config.verification_code,
                    port=config.ptz_port,
                )
            except Exception as exc:  # noqa: BLE001 - fallback path
                if sdk is not None:
                    try:
                        sdk.shutdown()
                    except Exception:  # noqa: BLE001 - cleanup
                        pass
                self._sdk = None
                self._mode = "bridge" if config.bridge_url else "rtsp_only"
                self._available = False
                detail = (
                    str(exc)
                    if isinstance(
                        exc,
                        (HikLoginError, HikSDKError, HikSDKUnavailable),
                    )
                    else type(exc).__name__
                )
                self._last_error = (
                    f"HCNetSDK 不可用（{detail}），已降级为 {self._mode}"
                )
                logger.warning(
                    "HIK PTZ SDK unavailable: %s; fallback=%s",
                    detail,
                    self._mode,
                )
                return
            self._sdk = sdk
            self._mode = "linux_sdk"
            self._available = True
            self._last_error = None
            return
        if mode == "bridge":
            self._mode = "bridge"
            self._available = False
            self._last_error = None
            return
        self._mode = "rtsp_only"
        self._available = False
        self._last_error = (
            "未挂载 HCNetSDK 且未配置 Windows Bridge，已启用仅 RTSP 模式"
        )

    def _cleanup_transport(self) -> None:
        sdk = self._sdk
        self._sdk = None
        if sdk is None:
            return
        if self._active_direction is not None:
            try:
                sdk.ptz_move(
                    self._active_direction,
                    speed=self._active_speed,
                    stop=True,
                )
            except Exception:  # noqa: BLE001 - best effort STOP
                pass
            self._active_direction = None
        self._continuous_direction = None
        self._continuous_deadline = 0.0
        try:
            sdk.shutdown()
        except Exception:  # noqa: BLE001 - cleanup
            pass

    def _execute_move(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if self._continuous_direction is not None:
            self._execute_continuous_stop()
        else:
            self._clear_continuous()
        direction = str(payload.get("direction") or "").lower()
        duration = clamp_duration_ms(payload.get("duration_ms"))
        speed = clamp_speed(payload.get("speed"))
        if direction not in PTZ_COMMANDS:
            return {
                "status": "error",
                "message": f"未知云台方向: {direction!r}",
            }
        if self._mode == "linux_sdk" and self._sdk is not None:
            sdk = self._sdk
            self._active_direction = direction
            self._active_speed = speed
            try:
                started = bool(
                    sdk.ptz_move(
                        direction,
                        speed=speed,
                        stop=False,
                    )
                )
                if not started:
                    error_code = (
                        sdk.get_last_error()
                        if hasattr(sdk, "get_last_error")
                        else 0
                    )
                    return {
                        "status": "error",
                        "message": (
                            "HCNetSDK 云台启动失败"
                            f"（error={error_code}）"
                        ),
                        "mode": "linux_sdk",
                    }
                interrupted = self._wait_duration(duration)
                return {
                    "status": "ok",
                    "direction": direction,
                    "duration_ms": duration,
                    "speed": speed,
                    "mode": "linux_sdk",
                    "interrupted": interrupted,
                }
            except Exception as exc:  # noqa: BLE001 - SDK error
                return {
                    "status": "error",
                    "message": f"云台控制失败（{type(exc).__name__}）",
                    "mode": "linux_sdk",
                }
            finally:
                try:
                    sdk.ptz_move(
                        direction,
                        speed=speed,
                        stop=True,
                    )
                except Exception:  # noqa: BLE001 - mandatory STOP
                    pass
                self._active_direction = None
        if self._mode == "bridge":
            result = self._bridge_request(
                "/ptz",
                {
                    "direction": direction,
                    "duration_ms": duration,
                    "speed": speed,
                },
                timeout=max(
                    self._bridge_timeout(),
                    duration / 1000.0 + 2.0,
                ),
            )
            if result.get("ok"):
                return {
                    "status": "ok",
                    "direction": direction,
                    "duration_ms": duration,
                    "speed": speed,
                    "mode": "bridge",
                }
            return {
                "status": "error",
                "message": str(
                    result.get("message") or "Windows Bridge 指令失败"
                ),
                "mode": self._mode,
            }
        return {
            "status": "error",
            "message": "云台不可用：当前为 rtsp_only 模式",
            "mode": self._mode,
            }

    def _execute_continuous(
        self,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        direction = str(payload.get("direction") or "").lower()
        speed = clamp_speed(payload.get("speed"))
        try:
            ttl = min(5.0, max(0.1, float(payload.get("ttl_s"))))
        except (TypeError, ValueError):
            ttl = DEFAULT_CONTINUOUS_TTL_S
        if direction not in PTZ_COMMANDS:
            return {
                "status": "error",
                "message": f"未知云台方向: {direction!r}",
            }
        if self._mode == "linux_sdk" and self._sdk is not None:
            sdk = self._sdk
            if (
                self._continuous_direction == direction
                and self._continuous_speed == speed
            ):
                self._continuous_deadline = self._clock() + ttl
                return {
                    "status": "ok",
                    "direction": direction,
                    "speed": speed,
                    "refreshed": True,
                    "mode": "linux_sdk",
                }
            if (
                self._continuous_direction is not None
                and self._continuous_direction != direction
            ):
                try:
                    sdk.ptz_move(
                        self._continuous_direction,
                        speed=self._continuous_speed,
                        stop=True,
                    )
                except Exception:  # noqa: BLE001 - best effort old STOP
                    pass
            try:
                started = bool(
                    sdk.ptz_move(
                        direction,
                        speed=speed,
                        stop=False,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - SDK error
                self._clear_continuous()
                return {
                    "status": "error",
                    "message": f"云台连续控制失败（{type(exc).__name__}）",
                    "mode": "linux_sdk",
                }
            if not started:
                self._clear_continuous()
                error_code = (
                    sdk.get_last_error()
                    if hasattr(sdk, "get_last_error")
                    else 0
                )
                return {
                    "status": "error",
                    "message": (
                        "HCNetSDK 云台连续启动失败"
                        f"（error={error_code}）"
                    ),
                    "mode": "linux_sdk",
                }
            self._active_direction = direction
            self._active_speed = speed
            self._continuous_direction = direction
            self._continuous_speed = speed
            self._continuous_deadline = self._clock() + ttl
            return {
                "status": "ok",
                "direction": direction,
                "speed": speed,
                "mode": "linux_sdk",
            }
        if self._mode == "bridge":
            # The bridge /ptz endpoint is bounded and auto-stops; use TTL as
            # its duration so a lost tracker still stops automatically.
            result = self._bridge_request(
                "/ptz",
                {
                    "direction": direction,
                    "duration_ms": int(ttl * 1000),
                    "speed": speed,
                },
                timeout=max(self._bridge_timeout(), ttl + 2.0),
            )
            if result.get("ok"):
                return {
                    "status": "ok",
                    "direction": direction,
                    "speed": speed,
                    "mode": "bridge",
                }
            return {
                "status": "error",
                "message": str(
                    result.get("message") or "Windows Bridge 连续控制失败"
                ),
                "mode": self._mode,
            }
        return {
            "status": "error",
            "message": "云台不可用：当前为 rtsp_only 模式",
            "mode": self._mode,
        }

    def _execute_continuous_stop(self) -> dict[str, Any]:
        direction = self._continuous_direction
        speed = self._continuous_speed
        self._continuous_direction = None
        self._continuous_deadline = 0.0
        if self._mode == "linux_sdk" and self._sdk is not None:
            sdk = self._sdk
            if direction is None:
                direction = self._active_direction
            if direction is not None:
                try:
                    sdk.ptz_move(
                        direction,
                        speed=speed,
                        stop=True,
                    )
                except Exception:  # noqa: BLE001 - mandatory STOP
                    pass
            self._active_direction = None
            return {
                "status": "ok",
                "stopped": bool(direction),
                "mode": "linux_sdk",
            }
        return {
            "status": "ok",
            "stopped": False,
            "mode": self._mode,
        }

    def _watchdog(self) -> None:
        if self._continuous_direction is None:
            return
        if self._continuous_deadline <= 0.0:
            return
        if self._clock() >= self._continuous_deadline:
            self._execute_continuous_stop()

    def _clear_continuous(self) -> None:
        self._continuous_direction = None
        self._continuous_speed = 4
        self._continuous_deadline = 0.0

    def _execute_preset(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        if self._continuous_direction is not None:
            self._execute_continuous_stop()
        action = str(payload.get("preset_action") or "goto")
        index = int(payload.get("preset_index") or 0)
        if action not in PRESET_COMMANDS:
            return {
                "status": "error",
                "message": f"未知预置点动作: {action!r}",
            }
        if index < 1 or index > 256:
            return {
                "status": "error",
                "message": "preset_index 必须在 1 ~ 256 之间",
            }
        if self._mode == "linux_sdk" and self._sdk is not None:
            sdk = self._sdk
            try:
                ok = bool(sdk.ptz_preset(action, index))
            except Exception as exc:  # noqa: BLE001 - SDK error
                return {
                    "status": "error",
                    "message": (
                        "云台预置点失败"
                        f"（{type(exc).__name__}）"
                    ),
                    "mode": "linux_sdk",
                }
            if not ok:
                error_code = (
                    sdk.get_last_error()
                    if hasattr(sdk, "get_last_error")
                    else 0
                )
                return {
                    "status": "error",
                    "message": (
                        "HCNetSDK 预置点指令失败"
                        f"（error={error_code}）"
                    ),
                    "mode": "linux_sdk",
                }
            return {
                "status": "ok",
                "action": action,
                "preset_index": index,
                "mode": "linux_sdk",
            }
        if self._mode == "bridge":
            result = self._bridge_request(
                "/preset",
                {
                    "action": action,
                    "preset_index": index,
                },
                timeout=max(self._bridge_timeout(), 2.0),
            )
            if result.get("ok"):
                return {
                    "status": "ok",
                    "action": action,
                    "preset_index": index,
                    "mode": "bridge",
                }
            return {
                "status": "error",
                "message": str(
                    result.get("message") or "Windows Bridge 预置点失败"
                ),
                "mode": self._mode,
            }
        return {
            "status": "error",
            "message": "云台不可用：当前为 rtsp_only 模式",
            "mode": self._mode,
        }

    def _wait_duration(self, duration_ms: int) -> bool:
        deadline = self._clock() + duration_ms / 1000.0
        while not self._stop_event.is_set():
            remaining = deadline - self._clock()
            if remaining <= 0:
                return False
            if self._stop_event.wait(min(remaining, 0.05)):
                return True
        return True

    # ------------------------------------------------------------------
    # Optional Windows Bridge transport
    # ------------------------------------------------------------------
    def _bridge_timeout(self) -> float:
        if self._config is None:
            return DEFAULT_BRIDGE_TIMEOUT_S
        return max(0.5, float(self._config.bridge_timeout_s))

    def _bridge_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._config is not None and self._config.bridge_token:
            headers[BRIDGE_TOKEN_HEADER] = self._config.bridge_token
        return headers

    def _bridge_request(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        timeout: float,
    ) -> dict[str, Any]:
        if self._config is None or not self._config.bridge_url:
            return {"ok": False, "message": "Windows Bridge 未配置"}
        url = f"{self._config.bridge_url}{path}"
        headers = self._bridge_headers()
        headers["Content-Type"] = "application/json"
        try:
            with self._bridge_client_factory(timeout=timeout) as client:
                response = client.post(
                    url,
                    json=dict(payload),
                    headers=headers,
                )
        except Exception as exc:  # noqa: BLE001 - network failure
            self._mode = "rtsp_only"
            self._available = False
            self._last_error = "Windows Bridge 不可用，已降级为仅 RTSP"
            logger.warning(
                "HIK bridge request failed: %s",
                type(exc).__name__,
            )
            return {
                "ok": False,
                "message": self._last_error,
            }
        if response.status_code != 200:
            return {
                "ok": False,
                "message": f"Windows Bridge HTTP {response.status_code}",
            }
        try:
            data = response.json()
        except Exception:  # noqa: BLE001 - malformed bridge body
            return {"ok": False, "message": "Windows Bridge 返回格式错误"}
        if not isinstance(data, Mapping):
            return {"ok": False, "message": "Windows Bridge 返回格式错误"}
        if not data.get("ok"):
            return {
                "ok": False,
                "message": str(data.get("message") or "Bridge 指令失败"),
            }
        return {"ok": True, "data": dict(data)}

    def _probe_bridge_sync(self) -> dict[str, Any]:
        if self._config is None or not self._config.bridge_url:
            return {"ok": False, "detail": "Windows Bridge 未配置"}
        url = f"{self._config.bridge_url}/health"
        headers = self._bridge_headers()
        try:
            with self._bridge_client_factory(
                timeout=self._bridge_timeout()
            ) as client:
                response = client.get(url, headers=headers)
        except Exception as exc:  # noqa: BLE001 - network failure
            logger.warning(
                "HIK bridge health probe failed: %s",
                type(exc).__name__,
            )
            return {"ok": False, "detail": type(exc).__name__}
        if response.status_code != 200:
            return {
                "ok": False,
                "detail": f"HTTP {response.status_code}",
            }
        try:
            data = response.json()
        except Exception:  # noqa: BLE001 - malformed health body
            return {"ok": False, "detail": "invalid JSON"}
        if not isinstance(data, Mapping):
            return {"ok": False, "detail": "invalid body"}
        return {
            "ok": bool(data.get("ok", True)),
            "logged_in": bool(data.get("logged_in", True)),
            "detail": "ok",
        }
