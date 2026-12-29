import { useEffect, useMemo, useRef, useState } from "react";
import type { LucideIcon } from "lucide-react";
import {
  Activity,
  AlertTriangle,
  Anchor,
  Cpu,
  HardDrive,
  Leaf,
  MemoryStick,
  Moon,
  Power,
  RefreshCw,
  Settings,
  Thermometer,
  Zap,
} from "lucide-react";

import { useAppStore } from "../store/useAppStore";
import { useSettingsStore } from "../store/useSettingsStore";
import { Live2dWardrobePopover } from "./Live2dWardrobePopover";
import type {
  RenderMode,
  SystemMetricsPayload,
  SystemMetricsResponse,
} from "../types/protocol";

type StatusTone = "ok" | "warn" | "off";

interface MetricsWithPower extends SystemMetricsResponse {
  /** Optional Harness field; not part of the contract metrics schema. */
  psu_power_watts?: number | null;
}

const MODE_OPTIONS: Array<{
  value: RenderMode;
  label: string;
  title: string;
}> = [
  { value: "live2d", label: "Live2D", title: "切换到 Live2D 模式" },
  { value: "minimal", label: "极简", title: "切换到极简对话模式" },
];

function clampPercent(value: number): number {
  if (!Number.isFinite(value)) {
    return 0;
  }
  return Math.min(100, Math.max(0, value));
}

function formatTemp(
  value: number | null | undefined,
  digits: number,
): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "—";
  }
  return `${value.toFixed(digits)}°C`;
}

function formatPercent(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "—";
  }
  return `${value.toFixed(1)}%`;
}

function formatGb(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "—";
  }
  return value.toFixed(1);
}

function formatMb(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "—";
  }
  return Math.round(value).toString();
}

function formatPower(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) {
    return "—（Harness 未上报）";
  }
  return `${Math.round(value)} W`;
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) {
    return "—";
  }
  const timestamp = Date.parse(iso);
  if (!Number.isFinite(timestamp)) {
    return iso;
  }
  return new Date(timestamp).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function alertLabel(alert: string): string {
  switch (alert) {
    case "gpu_hot":
      return "GPU 温度过高";
    case "memory_high":
      return "内存占用过高";
    case "cpu_hot":
      return "CPU 温度过高";
    default:
      return alert;
  }
}

function StatusLight({
  label,
  tone,
  title,
}: {
  label: string;
  tone: StatusTone;
  title: string;
}) {
  return (
    <span className="inline-flex items-center gap-1.5" title={title}>
      <span
        className={`status-dot status-dot-${tone}`}
        aria-hidden="true"
      />
      <span className="text-[11px] font-medium tracking-wide text-cream/80">
        {label}
      </span>
    </span>
  );
}

function MetricRow({
  icon: Icon,
  label,
  value,
  percent,
}: {
  icon: LucideIcon;
  label: string;
  value: string;
  percent?: number | null;
}) {
  const barPercent =
    percent === undefined || percent === null
      ? null
      : clampPercent(percent);
  return (
    <div>
      <div className="flex items-start justify-between gap-3 text-[11px]">
        <span className="inline-flex shrink-0 items-center gap-1.5 text-cream/60">
          <Icon className="h-3.5 w-3.5 text-gold/85" />
          {label}
        </span>
        <span className="text-right font-medium tabular-nums text-cream/90">
          {value}
        </span>
      </div>
      {barPercent !== null ? (
        <div className="hardware-bar" aria-hidden="true">
          <div
            className="hardware-bar-fill"
            style={{ width: `${barPercent}%` }}
          />
        </div>
      ) : null}
    </div>
  );
}

function HardwareCard({
  metrics,
  metricsLoading,
  metricsError,
  metricsSummary,
  powerWatts,
  onRefresh,
}: {
  metrics: SystemMetricsResponse | null;
  metricsLoading: boolean;
  metricsError: string | null;
  metricsSummary: SystemMetricsPayload | null;
  powerWatts: number | null;
  onRefresh: () => void;
}) {
  const alert = metricsSummary?.alert ?? null;
  const gpu = metrics?.gpu ?? null;
  const gpuAvailable = gpu?.available ?? false;
  const vramPercent =
    gpu?.vram_used_mb != null &&
    gpu?.vram_total_mb != null &&
    gpu.vram_total_mb > 0
      ? (gpu.vram_used_mb / gpu.vram_total_mb) * 100
      : null;

  return (
    <div
      id="hardware-card"
      className="hardware-card glass-panel"
      role="region"
      aria-label="服务器硬件监控"
    >
      <div className="flex items-center justify-between gap-2 border-b border-cream/10 pb-2">
        <div className="flex items-center gap-1.5">
          <Activity className="h-4 w-4 text-gold" />
          <span className="font-display text-[11px] tracking-[0.18em] text-gold/90">
            HARDWARE · 实时硬件
          </span>
        </div>
        <button
          type="button"
          className="hardware-refresh-button"
          onClick={onRefresh}
          aria-label="刷新硬件指标"
          title="刷新硬件指标"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${metricsLoading ? "animate-spin" : ""}`}
          />
        </button>
      </div>

      {metricsError ? (
        <p className="mt-2 text-[11px] leading-relaxed text-rose-300/90">
          采集失败：{metricsError}
        </p>
      ) : null}

      {!metrics ? (
        <p className="mt-3 text-[11px] leading-relaxed text-cream/55">
          {metricsLoading ? "正在采集硬件指标…" : "暂无硬件采样数据。"}
        </p>
      ) : (
        <div className="mt-3 space-y-2.5">
          {alert ? (
            <div className="hardware-alert">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" />
              <span>{alertLabel(alert)}</span>
            </div>
          ) : null}
          <MetricRow
            icon={Cpu}
            label="CPU"
            value={`${formatPercent(metrics.cpu_percent)} · ${formatTemp(
              metrics.cpu_temp_c,
              1,
            )}`}
            percent={metrics.cpu_percent}
          />
          <MetricRow
            icon={MemoryStick}
            label="内存"
            value={`${formatGb(metrics.memory_used_gb)} / ${formatGb(
              metrics.memory_total_gb,
            )} GB · ${formatPercent(metrics.memory_percent)}`}
            percent={metrics.memory_percent}
          />
          <MetricRow
            icon={Zap}
            label="GPU"
            value={
              gpuAvailable
                ? `${gpu?.name ?? "GPU"} · ${formatTemp(
                    gpu?.temp_c,
                    0,
                  )}`
                : "不可用"
            }
            percent={gpuAvailable ? gpu?.utilization_pct ?? null : null}
          />
          {gpuAvailable ? (
            <MetricRow
              icon={Zap}
              label="显存"
              value={`${formatMb(gpu?.vram_used_mb)} / ${formatMb(
                gpu?.vram_total_mb,
              )} MB`}
              percent={vramPercent}
            />
          ) : null}
          <MetricRow
            icon={HardDrive}
            label="磁盘空闲"
            value={`${formatGb(metrics.disk_free_gb)} GB`}
          />
          <MetricRow
            icon={Power}
            label="整机功耗"
            value={formatPower(powerWatts)}
          />
        </div>
      )}

      <div className="mt-3 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 border-t border-cream/10 pt-2 text-[10px] text-cream/45">
        <span>采样 {formatTime(metrics?.sampled_at)}</span>
        <span>{metricsSummary ? "WS 摘要已同步" : "等待 WS 推送"}</span>
      </div>
    </div>
  );
}

export function TopStatusBar() {
  const health = useAppStore((state) => state.health);
  const healthError = useAppStore((state) => state.healthError);
  const metrics = useAppStore((state) => state.metrics);
  const metricsLoading = useAppStore((state) => state.metricsLoading);
  const metricsError = useAppStore((state) => state.metricsError);
  const metricsSummary = useAppStore((state) => state.metricsSummary);
  const renderMode = useAppStore((state) => state.renderMode);
  const ecoMode = useAppStore((state) => state.ecoMode);
  const dndUntil = useAppStore((state) => state.dndUntil);
  const refreshHealth = useAppStore((state) => state.refreshHealth);
  const refreshMetrics = useAppStore((state) => state.refreshMetrics);
  const setRenderMode = useAppStore((state) => state.setRenderMode);
  const enterEco = useAppStore((state) => state.enterEco);
  const exitEco = useAppStore((state) => state.exitEco);
  const setDnd = useAppStore((state) => state.setDnd);
  const showToast = useAppStore((state) => state.showToast);
  const saveSection = useSettingsStore((state) => state.saveSection);

  const [now, setNow] = useState(() => Date.now());
  const [hardwareOpen, setHardwareOpen] = useState(false);
  const badgeRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    const refresh = (): void => {
      void refreshHealth();
      void refreshMetrics();
    };
    refresh();
    const timer = window.setInterval(refresh, 30_000);
    return () => {
      window.clearInterval(timer);
    };
  }, [refreshHealth, refreshMetrics]);

  useEffect(() => {
    if (!dndUntil) {
      return;
    }
    setNow(Date.now());
    const timer = window.setInterval(() => {
      setNow(Date.now());
    }, 1_000);
    return () => {
      window.clearInterval(timer);
    };
  }, [dndUntil]);

  useEffect(() => {
    if (!hardwareOpen) {
      return;
    }
    void refreshMetrics();

    const handlePointerDown = (event: PointerEvent): void => {
      const target = event.target;
      if (
        target instanceof Node &&
        badgeRef.current &&
        !badgeRef.current.contains(target)
      ) {
        setHardwareOpen(false);
      }
    };
    const handleKeyDown = (event: KeyboardEvent): void => {
      if (event.key === "Escape") {
        setHardwareOpen(false);
      }
    };
    document.addEventListener("pointerdown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [hardwareOpen, refreshMetrics]);

  const dndActive = useMemo(() => {
    if (!dndUntil) {
      return false;
    }
    const deadline = Date.parse(dndUntil);
    return Number.isFinite(deadline) && deadline > now;
  }, [dndUntil, now]);

  const llm = health?.components.llm ?? null;
  const ezviz = health?.components.ezviz ?? null;
  const llmTone: StatusTone = healthError
    ? "off"
    : !llm
      ? "off"
      : !llm.configured
        ? "off"
        : llm.connected
          ? "ok"
          : "warn";
  const ezvizTone: StatusTone = healthError
    ? "off"
    : !ezviz
      ? "off"
      : !ezviz.enabled
        ? "off"
        : ezviz.connected
          ? "ok"
          : "warn";

  const llmTitle = healthError
    ? `LLM：后端离线（${healthError}）`
    : llm
      ? `LLM：${
          llm.configured
            ? llm.connected
              ? "已连接"
              : "未连接"
            : "未配置"
        }${llm.model ? ` · 模型 ${llm.model}` : ""}`
      : "LLM：等待健康检查";
  const ezvizTitle = healthError
    ? `萤石：后端离线（${healthError}）`
    : ezviz
      ? `萤石：${
          ezviz.enabled
            ? ezviz.connected
              ? "已连接"
              : "未连接"
            : "未启用"
        }`
      : "萤石：等待健康检查";
  const capsuleTitle = healthError
    ? `后端离线：${healthError}`
    : health
      ? `后端 v${health.version} · 活跃视觉客户端 ${health.active_visual_clients}`
      : "正在连接后端…";

  const cpuTemp = metrics?.cpu_temp_c ?? null;
  const gpuTemp =
    metrics?.gpu?.temp_c ?? metricsSummary?.gpu_temp_c ?? null;
  const cpuLabel =
    cpuTemp === null ? "CPU --°C" : `CPU ${Math.round(cpuTemp)}°C`;
  const gpuLabel =
    gpuTemp === null ? "GPU --°C" : `GPU ${Math.round(gpuTemp)}°C`;
  const powerWatts =
    (metrics as MetricsWithPower | null)?.psu_power_watts ?? null;

  const handleModeChange = (mode: RenderMode): void => {
    if (mode === renderMode) {
      return;
    }
    setRenderMode(mode);
    void saveSection("display_eco", { render_mode: mode }).then((ok) => {
      if (!ok) {
        showToast("渲染模式已切换，但写入后端设置失败", "error");
      }
    });
  };

  const handleEcoToggle = (): void => {
    if (ecoMode === "eco_sleep") {
      exitEco("manual");
    } else {
      enterEco("manual");
    }
  };

  const handleToggleDnd = (): void => {
    void setDnd(dndActive ? 0 : 120);
  };

  const handleSettings = (): void => {
    showToast(
      "总控设置中心将在后续任务（T08）开放，当前为占位入口",
      "info",
    );
  };

  return (
    <header className="top-status-bar pointer-events-none">
      <div className="pointer-events-auto flex flex-wrap items-center gap-1.5">
        <div
          className="glass-pill flex items-center gap-2 rounded-full px-3 py-2"
          title={capsuleTitle}
        >
          <Anchor className="h-3.5 w-3.5 text-gold" aria-hidden="true" />
          <StatusLight label="LLM" tone={llmTone} title={llmTitle} />
          <span className="h-4 w-px bg-cream/15" aria-hidden="true" />
          <StatusLight label="萤石" tone={ezvizTone} title={ezvizTitle} />
          {healthError ? (
            <span className="text-[10px] font-medium text-rose-300/90">
              离线
            </span>
          ) : null}
        </div>

        <div ref={badgeRef} className="relative">
          <button
            type="button"
            className={`glass-pill hardware-badge flex items-center gap-1.5 rounded-full px-3 py-2 text-[11px] font-medium text-cream/85 ${
              metricsSummary?.alert ? "hardware-badge-alert" : ""
            }`}
            onClick={() => setHardwareOpen((open) => !open)}
            aria-expanded={hardwareOpen}
            aria-controls="hardware-card"
            title="查看服务器 CPU / GPU / 内存 / 整机功耗监控"
          >
            <Thermometer className="h-3.5 w-3.5 text-gold" />
            <span className="tabular-nums">{cpuLabel}</span>
            <span className="text-cream/35">·</span>
            <span className="tabular-nums">{gpuLabel}</span>
          </button>
          {hardwareOpen ? (
            <HardwareCard
              metrics={metrics}
              metricsLoading={metricsLoading}
              metricsError={metricsError}
              metricsSummary={metricsSummary}
              powerWatts={powerWatts}
              onRefresh={() => {
                void refreshMetrics();
              }}
            />
          ) : null}
        </div>
      </div>

      <div className="pointer-events-auto flex flex-wrap items-center justify-end gap-1.5">
        <div
          className="glass-pill mode-switch flex items-center gap-0.5 rounded-full p-1"
          role="group"
          aria-label="渲染模式切换"
        >
          {MODE_OPTIONS.map((option) => (
            <button
              key={option.value}
              type="button"
              className={`mode-button ${
                renderMode === option.value ? "mode-button-active" : ""
              }`}
              onClick={() => handleModeChange(option.value)}
              aria-pressed={renderMode === option.value}
              title={option.title}
            >
              {option.label}
            </button>
          ))}
        </div>

        <Live2dWardrobePopover />

        <button
          type="button"
          className={`glass-pill top-action-button rounded-full px-2.5 py-1.5 text-[11px] font-medium ${
            ecoMode === "eco_sleep" ? "top-action-active" : ""
          }`}
          onClick={handleEcoToggle}
          aria-pressed={ecoMode === "eco_sleep"}
          title={
            ecoMode === "eco_sleep"
              ? "唤醒渲染与对话"
              : "立即进入深海节能休眠"
          }
        >
          <Leaf className="h-3.5 w-3.5" />
          <span>{ecoMode === "eco_sleep" ? "唤醒" : "立即节能"}</span>
        </button>

        <button
          type="button"
          className={`glass-pill top-action-button rounded-full px-2.5 py-1.5 text-[11px] font-medium ${
            dndActive ? "top-action-active" : ""
          }`}
          onClick={handleToggleDnd}
          aria-pressed={dndActive}
          title={dndActive ? "解除勿扰模式" : "开启勿扰 2 小时"}
        >
          <Moon className="h-3.5 w-3.5" />
          <span>{dndActive ? "勿扰中" : "勿扰"}</span>
        </button>

        <button
          type="button"
          className="glass-pill top-action-button rounded-full px-2.5 py-1.5 text-[11px] font-medium"
          onClick={handleSettings}
          title="总控设置中心（占位）"
          aria-label="总控设置中心（占位）"
        >
          <Settings className="h-3.5 w-3.5" />
          <span className="hidden lg:inline">设置</span>
        </button>
      </div>
    </header>
  );
}
