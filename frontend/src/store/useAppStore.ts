import { create } from "zustand";

import type { EcoController } from "../engine/EcoController";
import type { IAvatarRenderer } from "../engine/IAvatarRenderer";
import { apiClient, getErrorMessage } from "../services/apiClient";
import { wsClient, type WsConnectionState } from "../services/wsClient";
import type {
  AvatarAppearancePayload,
  EcoMode,
  EcoReason,
  HealthResponse,
  PresenceUpdatePayload,
  RenderMode,
  SystemMetricsPayload,
  SystemMetricsResponse,
} from "../types/protocol";

export type ToastTone = "info" | "success" | "error";

export interface ToastState {
  id: number;
  message: string;
  tone: ToastTone;
}

export interface AppState {
  /** WebSocket connection state, mirrored from wsClient.subscribeStatus(). */
  wsStatus: WsConnectionState;
  /** Latest GET /api/health response. */
  health: HealthResponse | null;
  healthError: string | null;
  /** Detailed hardware snapshot from GET /api/system/metrics. */
  metrics: SystemMetricsResponse | null;
  metricsLoading: boolean;
  metricsError: string | null;
  /** Lightweight 60-second WS hardware summary from system.metrics. */
  metricsSummary: SystemMetricsPayload | null;
  renderMode: RenderMode;
  ecoMode: EcoMode;
  ecoReason: EcoReason | null;
  /** Last frame captured by pauseForEco(), shown behind the sleep scrim. */
  ecoStaticFrame: string | null;
  /** Stage-owned controller; null until StageCanvas mounts it. */
  ecoController: EcoController | null;
  /** Active Live2D renderer; null in minimal mode or while loading. */
  avatarRenderer: IAvatarRenderer | null;
  /** Latest AI-driven appearance snapshot from `avatar.appearance`. */
  avatarAppearance: AvatarAppearancePayload | null;
  /** ISO timestamp from GET /api/health or POST /api/proactive/dnd. */
  dndUntil: string | null;
  /** Latest Ezviz presence update (used by the EcoController in T07). */
  presence: PresenceUpdatePayload | null;
  toast: ToastState | null;
}

export interface AppActions {
  setWsStatus: (status: WsConnectionState) => void;
  refreshHealth: () => Promise<void>;
  refreshMetrics: () => Promise<void>;
  applySystemMetrics: (payload: SystemMetricsPayload) => void;
  applyPresence: (payload: PresenceUpdatePayload) => void;
  setRenderMode: (mode: RenderMode) => void;
  attachEcoController: (controller: EcoController) => void;
  detachEcoController: (controller: EcoController) => void;
  setAvatarRenderer: (renderer: IAvatarRenderer | null) => void;
  applyAvatarAppearance: (
    payload: AvatarAppearancePayload,
  ) => void;
  /** Mirror a controller transition into the UI without sending a frame. */
  applyEcoState: (
    ecoMode: EcoMode,
    reason: EcoReason | null,
    staticFrame?: string | null,
  ) => void;
  enterEco: (reason: EcoReason) => void;
  exitEco: (reason?: EcoReason) => void;
  setDnd: (minutes: number) => Promise<void>;
  showToast: (message: string, tone?: ToastTone) => void;
  dismissToast: () => void;
}

export type AppStore = AppState & AppActions;

const TOAST_DURATION_MS = 4_500;
let toastSequence = 0;
let toastTimer: number | null = null;

export const useAppStore = create<AppStore>((set, get) => ({
  wsStatus: "idle",
  health: null,
  healthError: null,
  metrics: null,
  metricsLoading: false,
  metricsError: null,
  metricsSummary: null,
  renderMode: "live2d",
  ecoMode: "active",
  ecoReason: null,
  ecoStaticFrame: null,
  ecoController: null,
  avatarRenderer: null,
  avatarAppearance: null,
  dndUntil: null,
  presence: null,
  toast: null,

  setWsStatus: (status) => {
    set({ wsStatus: status });
  },

  refreshHealth: async () => {
    try {
      const health = await apiClient.getHealth();
      set({
        health,
        healthError: null,
        dndUntil: health.dnd_until,
      });
    } catch (error) {
      set({
        health: null,
        healthError: getErrorMessage(error),
      });
    }
  },

  refreshMetrics: async () => {
    set({ metricsLoading: true });
    try {
      const metrics = await apiClient.getSystemMetrics();
      set({
        metrics,
        metricsLoading: false,
        metricsError: null,
      });
    } catch (error) {
      set({
        metricsLoading: false,
        metricsError: getErrorMessage(error),
      });
    }
  },

  applySystemMetrics: (payload) => {
    const current = get().metrics;
    const merged: SystemMetricsResponse | null = current
      ? {
          ...current,
          cpu_percent: payload.cpu_percent,
          memory_percent: payload.memory_percent,
          gpu: {
            ...current.gpu,
            temp_c: payload.gpu_temp_c,
          },
        }
      : null;
    set({
      metricsSummary: payload,
      metrics: merged,
    });
  },

  applyPresence: (payload) => {
    set({ presence: payload });
  },

  setRenderMode: (mode) => {
    if (get().renderMode === mode) {
      return;
    }
    set({ renderMode: mode });
    // Inform the backend of the mode change using the full client.hello frame.
    wsClient.sendHello();
  },

  attachEcoController: (controller) => {
    set({ ecoController: controller });
  },

  detachEcoController: (controller) => {
    if (get().ecoController === controller) {
      set({ ecoController: null });
    }
  },

  setAvatarRenderer: (renderer) => {
    if (get().avatarRenderer === renderer) {
      return;
    }
    set({ avatarRenderer: renderer });
  },

  applyAvatarAppearance: (payload) => {
    set({ avatarAppearance: payload });
  },

  applyEcoState: (ecoMode, reason, staticFrame) => {
    set({
      ecoMode,
      ecoReason: ecoMode === "eco_sleep" ? (reason ?? "manual") : null,
      ecoStaticFrame:
        ecoMode === "eco_sleep" ? (staticFrame ?? null) : null,
    });
  },

  enterEco: (reason) => {
    const controller = get().ecoController;
    if (controller) {
      controller.requestSleep(reason, reason === "manual");
      return;
    }
    if (get().ecoMode === "eco_sleep") {
      return;
    }
    set({
      ecoMode: "eco_sleep",
      ecoReason: reason,
      ecoStaticFrame: null,
    });
    wsClient.send("client.eco_state", {
      eco_mode: "eco_sleep",
      reason,
    });
  },

  exitEco: (reason = "manual") => {
    const controller = get().ecoController;
    if (controller) {
      controller.wake(reason);
      return;
    }
    if (get().ecoMode === "active") {
      return;
    }
    set({
      ecoMode: "active",
      ecoReason: null,
      ecoStaticFrame: null,
    });
    wsClient.send("client.eco_state", {
      eco_mode: "active",
      reason,
    });
  },

  setDnd: async (minutes) => {
    try {
      const response = await apiClient.setDnd(minutes);
      set({ dndUntil: response.dnd_until });
      get().showToast(
        minutes > 0 ? `已开启勿扰 ${minutes} 分钟` : "已解除勿扰",
        "success",
      );
    } catch (error) {
      get().showToast(getErrorMessage(error), "error");
    }
  },

  showToast: (message, tone = "info") => {
    const text = message.trim();
    if (!text) {
      return;
    }
    if (toastTimer !== null) {
      window.clearTimeout(toastTimer);
    }
    const id = ++toastSequence;
    set({ toast: { id, message: text, tone } });
    toastTimer = window.setTimeout(() => {
      toastTimer = null;
      const current = get().toast;
      if (current?.id === id) {
        set({ toast: null });
      }
    }, TOAST_DURATION_MS);
  },

  dismissToast: () => {
    if (toastTimer !== null) {
      window.clearTimeout(toastTimer);
      toastTimer = null;
    }
    set({ toast: null });
  },
}));

/**
 * Wire application-level server events into the app store.
 * Chat-related events are bound separately by bindChatWsEvents().
 */
export function bindAppWsEvents(): () => void {
  const unsubscribers: Array<() => void> = [
    wsClient.subscribeStatus((status) => {
      useAppStore.getState().setWsStatus(status);
    }),
    wsClient.on("system.metrics", (payload) => {
      useAppStore.getState().applySystemMetrics(payload);
    }),
    wsClient.on("presence.update", (payload) => {
      useAppStore.getState().applyPresence(payload);
    }),
    wsClient.on("avatar.appearance", (payload) => {
      useAppStore.getState().applyAvatarAppearance(payload);
    }),
    wsClient.on("persona.reloaded", (payload) => {
      useAppStore
        .getState()
        .showToast(`人设卡 ${payload.card_id} 已热更新`, "info");
    }),
    wsClient.on("error", (payload) => {
      useAppStore
        .getState()
        .showToast(`${payload.code}：${payload.message}`, "error");
    }),
  ];
  return () => {
    for (const unsubscribe of unsubscribers) {
      unsubscribe();
    }
  };
}
