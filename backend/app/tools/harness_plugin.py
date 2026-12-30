"""Read-only server Harness probes exposed to the maid as L1 tools.

This module intentionally contains no command-running capability: it only
reads psutil counters, sysfs hwmon/thermal nodes and the read-only Docker socket
proxy.  Every blocking probe is offloaded with :func:`asyncio.to_thread`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
import warnings
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any, Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import psutil

from app.config import Settings
from app.tools.registry import RiskLevel, ToolDefinition, ToolRegistry

try:  # optional NVIDIA dependency; absence degrades gracefully
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        import pynvml
except ImportError:  # pragma: no cover - depends on host installation
    pynvml = None

logger = logging.getLogger(__name__)

PLUGIN_ID: Final[str] = "harness"

_CPU_TEMP_PRIORITY: Final[tuple[str, ...]] = (
    "coretemp",
    "k10temp",
    "zenpower",
    "cpu_thermal",
    "cpu-thermal",
    "acpitz",
)
_PSU_NAME: Final[str] = "corsairpsu"
_DOCKER_TIMEOUT_S: Final[float] = 5.0

_OVERVIEW_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
_GPU_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {},
    "additionalProperties": False,
}
_SERVICES_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "service_names": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Optional container or compose-service names to check.",
        },
    },
    "additionalProperties": False,
}


class HarnessPlugin:
    """Server telemetry plugin (all tools are read-only L1)."""

    PLUGIN_ID = PLUGIN_ID

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        try:
            self._tzinfo: ZoneInfo | None = (
                ZoneInfo(settings.tz) if settings.tz else None
            )
        except (ZoneInfoNotFoundError, ValueError):
            logger.warning(
                "Unknown harness timezone %r; falling back to local time",
                settings.tz,
            )
            self._tzinfo = None

    # ------------------------------------------------------------------
    # Time helper
    # ------------------------------------------------------------------
    def _now(self) -> datetime:
        if self._tzinfo is not None:
            return datetime.now(self._tzinfo)
        return datetime.now().astimezone()

    def _now_iso(self) -> str:
        return self._now().isoformat(timespec="seconds")

    # ------------------------------------------------------------------
    # Overview
    # ------------------------------------------------------------------
    async def system_get_overview(self) -> dict[str, Any]:
        """Return read-only CPU, temperature, memory, disk and uptime data."""
        return await asyncio.to_thread(self._collect_overview)

    def _collect_overview(self) -> dict[str, Any]:
        cpu_percent = round(float(self._safe_cpu_percent()), 1)
        memory = self._collect_memory()
        disk = self._collect_disk()
        uptime_seconds = self._collect_uptime()
        return {
            "cpu_percent": cpu_percent,
            "cpu_temp_c": self._read_cpu_temp(),
            "memory_used_gb": memory["used_gb"],
            "memory_total_gb": memory["total_gb"],
            "memory_percent": memory["percent"],
            "disk_free_gb": disk["free_gb"],
            "disk_total_gb": disk["total_gb"],
            "disk_used_gb": disk["used_gb"],
            "uptime_seconds": uptime_seconds,
            "psu_power_watts": self._read_psu_power_watts(),
            "sampled_at": self._now_iso(),
        }

    @staticmethod
    def _safe_cpu_percent() -> float:
        try:
            try:
                return float(psutil.cpu_percent(interval=0.1))
            except TypeError:
                return float(psutil.cpu_percent())
        except Exception as exc:  # pragma: no cover - defensive probe
            logger.debug("CPU percent probe failed: %s", exc)
            return 0.0

    @staticmethod
    def _collect_memory() -> dict[str, float]:
        try:
            memory = psutil.virtual_memory()
            total_gb = round(float(memory.total) / (1024 ** 3), 1)
            used_bytes = getattr(memory, "used", None)
            if used_bytes is None:
                available = getattr(memory, "available", 0)
                used_bytes = max(0, int(memory.total) - int(available))
            used_gb = round(float(used_bytes) / (1024 ** 3), 1)
            percent = round(float(getattr(memory, "percent", 0.0)), 1)
            return {
                "used_gb": used_gb,
                "total_gb": total_gb,
                "percent": percent,
            }
        except Exception as exc:  # pragma: no cover - defensive probe
            logger.debug("Memory probe failed: %s", exc)
            return {"used_gb": 0.0, "total_gb": 0.0, "percent": 0.0}

    def _collect_disk(self) -> dict[str, float]:
        target = self._disk_target()
        try:
            usage = psutil.disk_usage(target)
            return {
                "free_gb": round(float(usage.free) / (1024 ** 3), 1),
                "total_gb": round(float(usage.total) / (1024 ** 3), 1),
                "used_gb": round(float(usage.used) / (1024 ** 3), 1),
            }
        except Exception as exc:  # pragma: no cover - defensive probe
            logger.debug("Disk probe failed for %s: %s", target, exc)
            return {"free_gb": 0.0, "total_gb": 0.0, "used_gb": 0.0}

    def _disk_target(self) -> str:
        rootfs = Path(self.settings.host_rootfs)
        try:
            if rootfs.exists():
                return str(rootfs)
        except OSError:
            pass
        if os.name == "nt":
            return os.environ.get("SystemDrive", "C:") + "\\"
        return "/"

    @staticmethod
    def _collect_uptime() -> int:
        try:
            boot_time = float(psutil.boot_time())
            return max(0, int(time.time() - boot_time))
        except Exception as exc:  # pragma: no cover - defensive probe
            logger.debug("Uptime probe failed: %s", exc)
            return 0

    def _read_cpu_temp(self) -> float | None:
        # 1. psutil sensors (Linux/macOS), preferring CPU-specific sensors.
        try:
            sensors_fn = getattr(psutil, "sensors_temperatures", None)
            sensors = sensors_fn() if sensors_fn is not None else None
        except Exception as exc:  # pragma: no cover - platform dependent
            logger.debug("psutil temperature probe failed: %s", exc)
            sensors = None

        if isinstance(sensors, Mapping):
            for key in _CPU_TEMP_PRIORITY:
                readings = sensors.get(key)
                if readings:
                    values = [
                        float(getattr(item, "current", 0.0) or 0.0)
                        for item in readings
                    ]
                    values = [value for value in values if value > 0.0]
                    if values:
                        return round(max(values), 1)

        # 2. Linux sysfs thermal zones (host mount preferred).
        sysfs_temp = self._read_sysfs_cpu_temp()
        if sysfs_temp is not None:
            return sysfs_temp

        # 3. Last resort: any psutil sensor reading.
        if isinstance(sensors, Mapping):
            all_values = [
                float(getattr(item, "current", 0.0) or 0.0)
                for readings in sensors.values()
                for item in readings
            ]
            valid = [value for value in all_values if value > 0.0]
            if valid:
                return round(max(valid), 1)
        return None

    def _sysfs_root(self) -> Path:
        return self.settings.effective_sys_dir() / "class"

    def _read_sysfs_cpu_temp(self) -> float | None:
        thermal_dir = self._sysfs_root() / "thermal"
        values: list[float] = []
        try:
            for zone in sorted(thermal_dir.glob("thermal_zone*")):
                temp_file = zone / "temp"
                try:
                    raw = temp_file.read_text(encoding="ascii").strip()
                    value = float(raw) / 1000.0
                except (OSError, ValueError):
                    continue
                if value > 0.0:
                    values.append(value)
        except OSError:
            pass
        if values:
            return round(max(values), 1)

        hwmon_dir = self._sysfs_root() / "hwmon"
        try:
            for hwmon in sorted(hwmon_dir.glob("hwmon*")):
                try:
                    name = (hwmon / "name").read_text(
                        encoding="ascii"
                    ).strip().lower()
                except OSError:
                    continue
                if name not in _CPU_TEMP_PRIORITY:
                    continue
                for temp_file in sorted(hwmon.glob("temp*_input")):
                    try:
                        raw = temp_file.read_text(
                            encoding="ascii"
                        ).strip()
                        value = float(raw) / 1000.0
                    except (OSError, ValueError):
                        continue
                    if value > 0.0:
                        values.append(value)
        except OSError:
            pass
        return round(max(values), 1) if values else None

    def _read_psu_power_watts(self) -> float | None:
        """Read Corsair PSU input power from hwmon (microwatts -> watts)."""
        hwmon_dir = self._sysfs_root() / "hwmon"
        try:
            candidates = sorted(hwmon_dir.glob("hwmon*"))
        except OSError:
            return None
        for hwmon in candidates:
            try:
                name = (hwmon / "name").read_text(
                    encoding="ascii"
                ).strip().lower()
            except OSError:
                continue
            if name != _PSU_NAME:
                continue
            for filename in ("power1_input", "power2_input", "power3_input"):
                try:
                    raw = (hwmon / filename).read_text(
                        encoding="ascii"
                    ).strip()
                    value = float(raw)
                except (OSError, ValueError):
                    continue
                if value <= 0.0:
                    continue
                # corsairpsu exposes power in microwatts.
                return round(value / 1_000_000.0, 2)
            return None
        return None

    # ------------------------------------------------------------------
    # GPU status
    # ------------------------------------------------------------------
    async def system_get_gpu_status(self) -> dict[str, Any]:
        """Return every exposed NVIDIA GPU, or a graceful unavailable result."""
        return await asyncio.to_thread(self._collect_gpu_status)

    def _collect_gpu_status(self) -> dict[str, Any]:
        unavailable_reason = "No NVIDIA GPU exposed to container"
        if pynvml is None:
            return {
                "available": False,
                "gpus": [],
                "reason": unavailable_reason,
            }

        initialized = False
        try:
            init = getattr(pynvml, "nvmlInit", None)
            if init is None:
                return {
                    "available": False,
                    "gpus": [],
                    "reason": unavailable_reason,
                }
            init()
            initialized = True
            device_count = int(pynvml.nvmlDeviceGetCount())
        except Exception as exc:
            logger.debug("NVML initialization failed: %s", exc)
            self._shutdown_nvml(initialized)
            return {
                "available": False,
                "gpus": [],
                "reason": unavailable_reason,
            }

        gpus: list[dict[str, Any]] = []
        try:
            temperature_sensor = getattr(
                pynvml,
                "NVML_TEMPERATURE_GPU",
                0,
            )
            for index in range(device_count):
                try:
                    handle = pynvml.nvmlDeviceGetHandleByIndex(index)
                    raw_name = pynvml.nvmlDeviceGetName(handle)
                    name = (
                        raw_name.decode("utf-8", "replace")
                        if isinstance(raw_name, bytes)
                        else str(raw_name)
                    )
                    temperature = int(
                        pynvml.nvmlDeviceGetTemperature(
                            handle,
                            temperature_sensor,
                        )
                    )
                    memory = pynvml.nvmlDeviceGetMemoryInfo(handle)
                    utilization = pynvml.nvmlDeviceGetUtilizationRates(
                        handle
                    )
                    gpus.append(
                        {
                            "index": index,
                            "name": name,
                            "temp_c": temperature,
                            "vram_used_mb": round(
                                float(memory.used) / (1024 ** 2)
                            ),
                            "vram_total_mb": round(
                                float(memory.total) / (1024 ** 2)
                            ),
                            "utilization_pct": int(utilization.gpu),
                        }
                    )
                except Exception as exc:
                    logger.debug(
                        "NVML probe failed for GPU index %d: %s",
                        index,
                        exc,
                    )
                    continue
        finally:
            self._shutdown_nvml(initialized)

        if not gpus:
            return {
                "available": False,
                "gpus": [],
                "reason": unavailable_reason,
            }
        first = gpus[0]
        return {
            "available": True,
            "gpus": gpus,
            "name": first["name"],
            "temp_c": first["temp_c"],
            "vram_used_mb": first["vram_used_mb"],
            "vram_total_mb": first["vram_total_mb"],
            "utilization_pct": first["utilization_pct"],
        }

    @staticmethod
    def _shutdown_nvml(initialized: bool) -> None:
        if not initialized:
            return
        shutdown = getattr(pynvml, "nvmlShutdown", None)
        if shutdown is None:
            return
        try:
            shutdown()
        except Exception as exc:  # pragma: no cover - driver edge cases
            logger.debug("NVML shutdown failed: %s", exc)

    # ------------------------------------------------------------------
    # Read-only Docker proxy
    # ------------------------------------------------------------------
    async def system_check_services(
        self,
        service_names: list[str] | None = None,
    ) -> dict[str, Any]:
        """List container health from the read-only Docker socket proxy."""
        proxy_url = self.settings.docker_proxy_url.strip()
        if not proxy_url:
            return {
                "available": False,
                "services": [],
                "reason": "DOCKER_PROXY_URL is not configured",
            }

        url = f"{proxy_url.rstrip('/')}/containers/json"
        try:
            async with httpx.AsyncClient(
                timeout=_DOCKER_TIMEOUT_S,
                follow_redirects=False,
            ) as client:
                response = await client.get(url, params={"all": 1})
            if response.status_code != 200:
                return {
                    "available": False,
                    "services": [],
                    "reason": (
                        f"Docker proxy returned HTTP {response.status_code}"
                    ),
                }
            payload = response.json()
        except Exception as exc:
            logger.debug("Docker proxy request failed: %s", exc)
            return {
                "available": False,
                "services": [],
                "reason": f"Docker proxy unavailable: {exc}",
            }

        if not isinstance(payload, list):
            return {
                "available": False,
                "services": [],
                "reason": "Docker proxy returned an unexpected payload",
            }

        requested = {
            name.strip()
            for name in (service_names or [])
            if isinstance(name, str) and name.strip()
        }
        services: list[dict[str, str]] = []
        for item in payload:
            if not isinstance(item, Mapping):
                continue
            names = item.get("Names") or []
            raw_name = names[0] if isinstance(names, list) and names else ""
            name = str(raw_name).lstrip("/")
            labels = item.get("Labels") or {}
            compose_service = (
                labels.get("com.docker.compose.service")
                if isinstance(labels, Mapping)
                else None
            )
            if requested and name not in requested and (
                compose_service not in requested
            ):
                continue

            state_value = item.get("State")
            health = "none"
            if isinstance(state_value, Mapping):
                status_value = str(state_value.get("Status") or "unknown")
                health_block = state_value.get("Health")
                if isinstance(health_block, Mapping):
                    health = str(health_block.get("Status") or "none")
            else:
                status_value = str(state_value or "unknown")

            status_text = str(item.get("Status") or "")
            if health == "none":
                lowered = status_text.lower()
                if "(healthy)" in lowered:
                    health = "healthy"
                elif "(unhealthy)" in lowered:
                    health = "unhealthy"
                elif "(health: starting)" in lowered:
                    health = "starting"

            services.append(
                {
                    "name": name,
                    "status": status_value,
                    "health": health,
                }
            )
        return {"available": True, "services": services}

    # ------------------------------------------------------------------
    # Contract metrics snapshot
    # ------------------------------------------------------------------
    async def collect_metrics(self) -> dict[str, Any]:
        """Return the ``GET /api/system/metrics`` contract shape."""
        overview = await self.system_get_overview()
        gpu_status = await self.system_get_gpu_status()
        return {
            "cpu_percent": overview["cpu_percent"],
            "cpu_temp_c": overview["cpu_temp_c"],
            "memory_used_gb": overview["memory_used_gb"],
            "memory_total_gb": overview["memory_total_gb"],
            "memory_percent": overview["memory_percent"],
            "disk_free_gb": overview["disk_free_gb"],
            "psu_power_watts": overview["psu_power_watts"],
            "gpu": self._gpu_for_metrics(gpu_status),
            "sampled_at": overview["sampled_at"],
        }

    @staticmethod
    def _gpu_for_metrics(gpu_status: Mapping[str, Any]) -> dict[str, Any]:
        gpus = gpu_status.get("gpus") or []
        if gpu_status.get("available") and gpus:
            first = gpus[0]
            return {
                "available": True,
                "name": first.get("name"),
                "temp_c": first.get("temp_c"),
                "vram_used_mb": first.get("vram_used_mb"),
                "vram_total_mb": first.get("vram_total_mb"),
                "utilization_pct": first.get("utilization_pct"),
            }
        return {
            "available": False,
            "name": None,
            "temp_c": None,
            "vram_used_mb": None,
            "vram_total_mb": None,
            "utilization_pct": None,
        }

    # ------------------------------------------------------------------
    # Registry integration
    # ------------------------------------------------------------------
    def tool_definitions(self) -> list[ToolDefinition]:
        async def overview_handler(_arguments: dict[str, Any]) -> dict[str, Any]:
            return await self.system_get_overview()

        async def gpu_handler(_arguments: dict[str, Any]) -> dict[str, Any]:
            return await self.system_get_gpu_status()

        async def services_handler(
            arguments: dict[str, Any],
        ) -> dict[str, Any]:
            return await self.system_check_services(
                arguments.get("service_names")
            )

        return [
            ToolDefinition(
                name="system_get_overview",
                plugin_id=PLUGIN_ID,
                description=(
                    "读取服务器 CPU、温度、内存、磁盘、Uptime 与 PSU 整机功耗。"
                ),
                parameters_schema=_OVERVIEW_SCHEMA,
                default_risk=RiskLevel.L1,
                handler=overview_handler,
                display_label="正在查看服务器概况...",
            ),
            ToolDefinition(
                name="system_get_gpu_status",
                plugin_id=PLUGIN_ID,
                description=(
                    "读取 NVIDIA GPU 列表的温度、显存与利用率；无 GPU 时优雅降级。"
                ),
                parameters_schema=_GPU_SCHEMA,
                default_risk=RiskLevel.L1,
                handler=gpu_handler,
                display_label="正在查看显卡状态...",
            ),
            ToolDefinition(
                name="system_check_services",
                plugin_id=PLUGIN_ID,
                description=(
                    "通过只读 Docker 代理查看容器运行状态与健康度。"
                ),
                parameters_schema=_SERVICES_SCHEMA,
                default_risk=RiskLevel.L1,
                handler=services_handler,
                display_label="正在检查容器服务...",
            ),
        ]

    def register(
        self,
        registry: ToolRegistry,
        *,
        enabled: bool = True,
    ) -> list[ToolDefinition]:
        definitions = self.tool_definitions()
        for definition in definitions:
            registry.register(definition, enabled=enabled)
        return definitions


def register_harness_plugin(
    registry: ToolRegistry,
    settings: Settings,
) -> HarnessPlugin:
    """Create and register the server Harness plugin."""
    plugin = HarnessPlugin(settings)
    plugin.register(registry)
    return plugin
