#!/usr/bin/env python3
"""Lightweight Windows 64-bit HCNetSDK PTZ bridge for the EZVIZ camera.

Run this script on a Windows host that has the Hikvision Win64 SDK directory::

    set HIK_SDK_DIR=C:\\sdk\\HCNetSDK
    set EZVIZ_IP=192.168.0.184
    set EZVIZ_VERIFICATION_CODE=XXXXXX
    set HIK_BRIDGE_TOKEN=change-me
    python scripts\\win_hik_bridge.py

The Docker backend calls ``http://host.docker.internal:8001`` (configurable with
``HIK_BRIDGE_URL``) and sends ``X-Bridge-Token``.  Camera credentials stay on
this Windows host and are never sent over HTTP.

Windows loader rules follow CAMERA_SDK_GUIDE.md section 3.2:

* save the project directory, call ``os.add_dll_directory``, ``os.chdir`` and
  load ``HCNetSDK.dll`` with ``ctypes.WinDLL``;
* declare every ctypes signature explicitly (LONG = c_int32, DWORD = c_uint32,
  WORD = c_uint16, BOOL = c_int);
* keep SDK callback references alive for the lifetime of the instance;
* restore the original working directory during shutdown.

This bridge implements PTZ/preset control plus a reserved ``/voice`` hook.
Camera audio and video still go directly over RTSP port 554 from the Docker
container; full Hikvision voice forwarding is intentionally not enabled here.
"""

from __future__ import annotations

import atexit
import ctypes
import hashlib
import json
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final

logger = logging.getLogger("ezviz.win_hik_bridge")

PROJECT_DIR: Final[str] = os.path.dirname(os.path.abspath(__file__))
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


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def clamp_duration_ms(value: Any) -> int:
    try:
        duration = int(value)
    except (TypeError, ValueError):
        duration = 500
    return max(100, min(3000, duration))


def clamp_speed(value: Any) -> int:
    try:
        speed = int(value)
    except (TypeError, ValueError):
        speed = 4
    return max(1, min(7, speed))


def fallback_local_password(verification_code: str) -> bytes:
    return (
        hashlib.md5(verification_code.encode("utf-8"))
        .hexdigest()[8:24]
        .encode("ascii")
    )


@dataclass(slots=True)
class BridgeSettings:
    sdk_dir: str
    camera_ip: str
    username: str
    verification_code: str = field(repr=False)
    token: str = field(repr=False)
    host: str
    port: int

    @classmethod
    def from_env(cls) -> BridgeSettings:
        return cls(
            sdk_dir=_env("HIK_SDK_DIR"),
            camera_ip=_env("EZVIZ_IP"),
            username=_env("EZVIZ_USER", "admin") or "admin",
            verification_code=_env("EZVIZ_VERIFICATION_CODE"),
            token=_env("HIK_BRIDGE_TOKEN"),
            host=_env("HIK_BRIDGE_HOST", "0.0.0.0") or "0.0.0.0",
            port=int(_env("HIK_BRIDGE_PORT", "8001")),
        )


class HikWindowsSDK:
    """ctypes wrapper for HCNetSDK.dll on Windows 64-bit."""

    def __init__(self, sdk_dir: str) -> None:
        self._sdk_dir = sdk_dir
        self._original_cwd = os.getcwd()
        self._dll_directory: Any | None = None
        self._lib: Any | None = None
        self._user_id = -1
        self._channel = 1
        self._device_info: Any | None = None
        self._initialized = False
        self._logged_in = False
        # Any SDK callbacks must be appended here to prevent GC collection.
        self._callbacks: list[Any] = []

    def load(self) -> None:
        if os.name != "nt":
            raise RuntimeError(
                "win_hik_bridge.py must run on Windows 64-bit"
            )
        if not self._sdk_dir:
            raise RuntimeError("HIK_SDK_DIR is required")
        sdk_root = Path(self._sdk_dir)
        dll_path = sdk_root / "HCNetSDK.dll"
        if not dll_path.is_file():
            raise RuntimeError("HCNetSDK.dll not found in HIK_SDK_DIR")
        self._dll_directory = os.add_dll_directory(str(sdk_root))
        os.chdir(sdk_root)
        self._lib = ctypes.WinDLL(str(dll_path))
        self._bind_signatures()

    def _bind_signatures(self) -> None:
        lib = self._lib
        if lib is None:
            raise RuntimeError("HCNetSDK.dll is not loaded")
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

    def initialize(self) -> None:
        lib = self._require_loaded()
        if not lib.NET_DVR_Init():
            raise RuntimeError(
                f"NET_DVR_Init failed (error={self.get_last_error()})"
            )
        lib.NET_DVR_SetConnectTime(3000, 1)
        self._initialized = True

    def login(
        self,
        camera_ip: str,
        username: str,
        verification_code: str,
        port: int = 8000,
    ) -> int:
        lib = self._require_loaded()
        info = ctypes.create_string_buffer(256)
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
        except Exception as exc:
            raise RuntimeError(
                f"HCNetSDK login call failed ({type(exc).__name__})"
            ) from exc
        if user_id < 0:
            raise RuntimeError(
                f"HCNetSDK login failed (error={self.get_last_error()})"
            )
        self._user_id = user_id
        raw = getattr(info, "raw", b"")
        self._channel = (
            int(raw[53]) if len(raw) > 53 and raw[53] else 1
        )
        self._logged_in = True
        return user_id

    def ptz_move(
        self,
        direction: str,
        *,
        speed: int,
        stop: bool,
    ) -> bool:
        lib = self._require_logged_in()
        command = PTZ_COMMANDS.get(direction)
        if command is None:
            raise ValueError(f"unknown direction {direction!r}")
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
        command = PRESET_COMMANDS.get(action)
        if command is None:
            raise ValueError(f"unknown preset action {action!r}")
        return bool(
            lib.NET_DVR_PTZPreset_Other(
                self._user_id,
                self._channel,
                command,
                int(preset_index),
            )
        )

    def get_last_error(self) -> int:
        lib = self._lib
        if lib is None:
            return 0
        try:
            return int(lib.NET_DVR_GetLastError())
        except Exception:  # noqa: BLE001 - defensive
            return 0

    def logout(self) -> None:
        if self._logged_in and self._lib is not None:
            try:
                self._lib.NET_DVR_Logout(self._user_id)
            except Exception as exc:  # noqa: BLE001 - best effort
                logger.debug(
                    "HCNetSDK logout failed: %s",
                    type(exc).__name__,
                )
        self._logged_in = False
        self._user_id = -1

    def shutdown(self) -> None:
        self.logout()
        if self._initialized and self._lib is not None:
            try:
                self._lib.NET_DVR_Cleanup()
            except Exception as exc:  # noqa: BLE001 - best effort
                logger.debug(
                    "HCNetSDK cleanup failed: %s",
                    type(exc).__name__,
                )
        self._initialized = False
        self._lib = None
        self._device_info = None
        self._callbacks.clear()
        if self._dll_directory is not None:
            try:
                self._dll_directory.close()
            except Exception as exc:  # noqa: BLE001 - best effort
                logger.debug(
                    "DLL directory close failed: %s",
                    type(exc).__name__,
                )
            self._dll_directory = None
        try:
            os.chdir(self._original_cwd)
        except OSError:
            pass

    def _require_loaded(self) -> Any:
        if self._lib is None:
            raise RuntimeError("HCNetSDK.dll is not loaded")
        return self._lib

    def _require_logged_in(self) -> Any:
        lib = self._require_loaded()
        if not self._logged_in:
            raise RuntimeError("HCNetSDK is not logged in")
        return lib


class HikBridge:
    """Serialized PTZ operations over one HCNetSDK session."""

    def __init__(self, settings: BridgeSettings) -> None:
        self._settings = settings
        self._lock = threading.Lock()
        self._login_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._sdk = HikWindowsSDK(settings.sdk_dir)
        self._active_direction: str | None = None
        self._active_speed = 4
        self._last_error: str | None = None

    @property
    def logged_in(self) -> bool:
        return bool(getattr(self._sdk, "_logged_in", False))

    def start(self) -> None:
        self._sdk.load()
        self._sdk.initialize()
        try:
            self._sdk.login(
                self._settings.camera_ip,
                self._settings.username,
                self._settings.verification_code,
            )
        except Exception as exc:  # noqa: BLE001 - report login state
            self._last_error = str(exc)
            logger.warning("EZVIZ bridge initial login failed: %s", exc)
        else:
            self._last_error = None
            logger.info("EZVIZ bridge logged in to camera")

    def ensure_login(self) -> bool:
        with self._login_lock:
            if self.logged_in:
                return True
            if self._sdk._lib is None:
                return False
            try:
                self._sdk.login(
                    self._settings.camera_ip,
                    self._settings.username,
                    self._settings.verification_code,
                )
            except Exception as exc:  # noqa: BLE001 - report login state
                self._last_error = str(exc)
                logger.warning("EZVIZ bridge login failed: %s", exc)
                return False
            self._last_error = None
            return True

    def status(self) -> dict[str, Any]:
        return {
            "ok": True,
            "logged_in": self.logged_in,
            "mode": "windows_bridge",
            "last_error": self._last_error,
        }

    def move(
        self,
        direction: str,
        duration_ms: Any,
        speed: Any,
    ) -> dict[str, Any]:
        normalized = str(direction or "").strip().lower()
        if normalized not in PTZ_COMMANDS:
            return {"ok": False, "message": "unknown direction"}
        duration = clamp_duration_ms(duration_ms)
        speed_value = clamp_speed(speed)
        with self._lock:
            if not self.ensure_login():
                return {
                    "ok": False,
                    "message": "HCNetSDK login failed",
                }
            started = False
            self._active_direction = normalized
            self._active_speed = speed_value
            try:
                try:
                    started = self._sdk.ptz_move(
                        normalized,
                        speed=speed_value,
                        stop=False,
                    )
                except Exception as exc:  # noqa: BLE001 - SDK error
                    return {
                        "ok": False,
                        "message": (
                            "HCNetSDK PTZ error"
                            f" ({type(exc).__name__})"
                        ),
                    }
                if not started:
                    return {
                        "ok": False,
                        "message": (
                            "HCNetSDK PTZ start failed"
                            f" (error={self._sdk.get_last_error()})"
                        ),
                    }
                deadline = time.monotonic() + duration / 1000.0
                while not self._stop_event.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    time.sleep(min(remaining, 0.05))
                return {
                    "ok": True,
                    "direction": normalized,
                    "duration_ms": duration,
                    "speed": speed_value,
                }
            finally:
                try:
                    self._sdk.ptz_move(
                        normalized,
                        speed=speed_value,
                        stop=True,
                    )
                except Exception as exc:  # noqa: BLE001 - mandatory STOP
                    logger.debug(
                        "HCNetSDK STOP failed: %s",
                        type(exc).__name__,
                    )
                self._active_direction = None

    def preset(
        self,
        action: str,
        preset_index: Any,
    ) -> dict[str, Any]:
        normalized = str(action or "goto").strip().lower()
        if normalized not in PRESET_COMMANDS:
            return {"ok": False, "message": "unknown preset action"}
        try:
            index = int(preset_index)
        except (TypeError, ValueError):
            return {"ok": False, "message": "invalid preset_index"}
        if index < 1 or index > 256:
            return {"ok": False, "message": "preset_index out of range"}
        with self._lock:
            if not self.ensure_login():
                return {
                    "ok": False,
                    "message": "HCNetSDK login failed",
                }
            try:
                preset_ok = bool(
                    self._sdk.ptz_preset(normalized, index)
                )
            except Exception as exc:  # noqa: BLE001 - SDK error
                return {
                    "ok": False,
                    "message": (
                        "HCNetSDK preset error"
                        f" ({type(exc).__name__})"
                    ),
                }
            if not preset_ok:
                return {
                    "ok": False,
                    "message": (
                        "HCNetSDK preset failed"
                        f" (error={self._sdk.get_last_error()})"
                    ),
                }
            return {
                "ok": True,
                "action": normalized,
                "preset_index": index,
            }

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._lock:
            if self._active_direction is not None:
                try:
                    self._sdk.ptz_move(
                        self._active_direction,
                        speed=self._active_speed,
                        stop=True,
                    )
                except Exception as exc:  # noqa: BLE001 - mandatory STOP
                    logger.debug(
                        "HCNetSDK shutdown STOP failed: %s",
                        type(exc).__name__,
                    )
                self._active_direction = None
            try:
                self._sdk.shutdown()
            except Exception as exc:  # noqa: BLE001 - cleanup
                logger.debug(
                    "HCNetSDK bridge shutdown failed: %s",
                    type(exc).__name__,
                )


class BridgeHandler(BaseHTTPRequestHandler):
    server_version = "EZVIZ-HikBridge/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), format % args)

    def do_GET(self) -> None:
        bridge: HikBridge = self.server.bridge  # type: ignore[attr-defined]
        if not self._authorized(bridge):
            return
        if self.path != "/health":
            self._send_json(404, {"ok": False, "message": "not found"})
            return
        bridge.ensure_login()
        self._send_json(200, bridge.status())

    def do_POST(self) -> None:
        bridge: HikBridge = self.server.bridge  # type: ignore[attr-defined]
        if not self._authorized(bridge):
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json(400, {"ok": False, "message": "invalid JSON"})
            return
        if not isinstance(payload, dict):
            self._send_json(400, {"ok": False, "message": "body must be object"})
            return
        if self.path == "/ptz":
            result = bridge.move(
                payload.get("direction"),
                payload.get("duration_ms", 500),
                payload.get("speed", 4),
            )
            self._send_json(200, result)
            return
        if self.path == "/preset":
            result = bridge.preset(
                payload.get("action", "goto"),
                payload.get("preset_index"),
            )
            self._send_json(200, result)
            return
        if self.path == "/voice":
            self._send_json(
                501,
                {
                    "ok": False,
                    "message": "voice forwarding is not enabled in this bridge",
                },
            )
            return
        self._send_json(404, {"ok": False, "message": "not found"})

    def _authorized(self, bridge: HikBridge) -> bool:
        token = bridge._settings.token
        if not token:
            return True
        supplied = self.headers.get("X-Bridge-Token", "")
        if supplied == token:
            return True
        self._send_json(401, {"ok": False, "message": "invalid token"})
        return False

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if os.name != "nt":
        print("win_hik_bridge.py must run on Windows 64-bit", file=sys.stderr)
        return 1
    settings = BridgeSettings.from_env()
    if (
        not settings.sdk_dir
        or not settings.camera_ip
        or not settings.verification_code
    ):
        print(
            "HIK_SDK_DIR, EZVIZ_IP and EZVIZ_VERIFICATION_CODE "
            "environment variables are required",
            file=sys.stderr,
        )
        return 1
    bridge = HikBridge(settings)
    try:
        bridge.start()
    except Exception as exc:  # noqa: BLE001 - startup failure
        print(f"HCNetSDK startup failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    atexit.register(bridge.shutdown)
    server = ThreadingHTTPServer(
        (settings.host, settings.port),
        BridgeHandler,
    )
    server.bridge = bridge  # type: ignore[attr-defined]
    print(
        f"EZVIZ Hik bridge listening on http://{settings.host}:{settings.port} "
        f"(token={'configured' if settings.token else 'not configured'})"
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        bridge.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
