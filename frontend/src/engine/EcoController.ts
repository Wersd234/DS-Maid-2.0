/**
 * Four-source intelligent eco state machine.
 *
 * Sources:
 *  1. tab visibility  -> `hidden` for longer than `eco_hidden_delay_sec`
 *  2. user inactivity -> no keyboard/mouse/touch input for
 *                        `eco_idle_timeout_min`
 *  3. backend presence -> `presence.update(status="away")` sleeps,
 *                         `presence.update(status="present")` wakes
 *  4. manual toggle   -> the top-bar "立即节能" button
 *
 * The controller is renderer-agnostic. The stage supplies the renderer's
 * pause/resume hooks and the WebSocket transport through callbacks. All DOM
 * and WebSocket subscriptions are removed by `dispose()`.
 */

import { wsClient } from "../services/wsClient";
import type {
  ClientEcoStatePayload,
  EcoMode,
  EcoReason,
  PresenceStatus,
} from "../types/protocol";

const DEFAULT_HIDDEN_DELAY_SEC = 5;
const DEFAULT_IDLE_TIMEOUT_MIN = 5;
const IDLE_ACTIVITY_THROTTLE_MS = 250;
const LOCK_RETRY_MS = 1_000;

const ACTIVITY_EVENT_TYPES: readonly string[] = [
  "pointerdown",
  "pointermove",
  "keydown",
  "touchstart",
  "touchmove",
  "wheel",
  "scroll",
];

const CONTINUOUS_ACTIVITY_EVENT_TYPES: ReadonlySet<string> = new Set([
  "pointermove",
  "touchmove",
  "wheel",
  "scroll",
]);

export interface EcoControllerConfig {
  eco_auto_enabled?: boolean;
  eco_hidden_delay_sec?: number;
  eco_idle_timeout_min?: number;
}

export interface EcoTransition {
  from: EcoMode;
  to: EcoMode;
  /** Reason sent in `client.eco_state`. */
  reason: EcoReason;
  /** Monotonic-ish timestamp supplied by the `now` option. */
  at: number;
}

export interface EcoControllerSnapshot {
  ecoMode: EcoMode;
  /** The active sleep reason, or `null` while active. */
  reason: EcoReason | null;
}

export interface EcoControllerOptions {
  /** Static configuration used when `getConfig` is not supplied. */
  config?: EcoControllerConfig;
  /** Dynamic configuration provider (for example the settings store). */
  getConfig?: () => EcoControllerConfig | null | undefined;
  /** Lock auto-sleep while a streaming chat reply is in flight. */
  isStreaming?: () => boolean;
  /** Lock auto-sleep while TTS audio is playing. */
  isAudioPlaying?: () => boolean;
  /** Optional combined lock provider, checked in addition to the two above. */
  isActivityLocked?: () => boolean;
  /** Called synchronously whenever the state machine changes state. */
  onTransition?: (transition: EcoTransition) => void;
  /**
   * Sends `client.eco_state`. The stage injects `wsClient.send` so the
   * renderer and the transport stay observable at the integration point.
   */
  sendEcoState?: (payload: ClientEcoStatePayload) => boolean;
  /** Injectable clock, primarily useful for tests. */
  now?: () => number;
}

interface NormalizedConfig {
  autoEnabled: boolean;
  hiddenDelayMs: number;
  idleTimeoutMs: number;
}

function normalizeNumber(
  value: number | undefined,
  fallback: number,
  min: number,
): number {
  if (value === undefined || !Number.isFinite(value)) {
    return fallback;
  }
  return Math.max(min, value);
}

function autoSleepPriority(reason: EcoReason): number {
  switch (reason) {
    case "user_away":
      return 3;
    case "tab_hidden":
      return 2;
    case "idle_timeout":
      return 1;
    case "manual":
      return 0;
  }
}

export class EcoController {
  private readonly options: EcoControllerOptions;
  private readonly now: () => number;
  private readonly sendEcoState: (
    payload: ClientEcoStatePayload,
  ) => boolean;
  private readonly hasDom: boolean;

  private ecoMode: EcoMode = "active";
  private reason: EcoReason | null = null;

  private started = false;
  private disposed = false;
  private domListenersAttached = false;
  private wsUnsubscribers: Array<() => void> = [];

  private hiddenTimer: number | null = null;
  private idleTimer: number | null = null;
  private lockRetryTimer: number | null = null;

  private pendingAutoReason: EcoReason | null = null;
  private hiddenSinceAt: number | null = null;
  private lastActivityAt = 0;
  private lastIdleTimerResetAt = 0;

  constructor(options: EcoControllerOptions = {}) {
    this.options = options;
    this.now = options.now ?? ((): number => Date.now());
    this.sendEcoState =
      options.sendEcoState ??
      ((payload: ClientEcoStatePayload): boolean =>
        wsClient.send("client.eco_state", payload));
    this.hasDom =
      typeof window !== "undefined" && typeof document !== "undefined";
    this.lastActivityAt = this.now();
    this.lastIdleTimerResetAt = this.lastActivityAt;
    // Attach by default so callers do not have to remember `start()`. The
    // constructor still remains safe to use with an explicit start/dispose
    // lifecycle; `start()` and `dispose()` are idempotent.
    this.start();
  }

  // -------------------------------------------------------------------
  // Public state / lifecycle API
  // -------------------------------------------------------------------

  public start(): void {
    if (this.started || this.disposed) {
      return;
    }
    this.started = true;
    this.attachDomListeners();
    this.attachWsListeners();
    this.refresh();
  }

  public dispose(): void {
    if (this.disposed) {
      return;
    }
    this.disposed = true;
    this.started = false;
    this.clearTimers();
    this.pendingAutoReason = null;
    this.detachWsListeners();
    this.detachDomListeners();
  }

  public getSnapshot(): EcoControllerSnapshot {
    return { ecoMode: this.ecoMode, reason: this.reason };
  }

  public getEcoMode(): EcoMode {
    return this.ecoMode;
  }

  public getReason(): EcoReason | null {
    return this.reason;
  }

  /**
   * Re-evaluate timers after a settings change or a lock release. Idle and
   * hidden timers are recalculated from the original event timestamps rather
   * than being extended.
   */
  public refresh(): void {
    if (this.disposed) {
      return;
    }
    this.refreshTimers();
  }

  /**
   * Request an eco sleep. `manual` bypasses the auto flag and the streaming /
   * audio lock because it is an explicit user action.
   */
  public requestSleep(reason: EcoReason, force = false): void {
    if (this.disposed || this.ecoMode === "eco_sleep") {
      return;
    }
    if (reason === "manual" || force) {
      this.enterSleep(reason);
      return;
    }
    this.requestAutoSleep(reason);
  }

  public manualSleep(): void {
    this.requestSleep("manual", true);
  }

  /**
   * Wake from eco sleep. Waking is always safe, including while a reply is
   * streaming or audio is playing.
   */
  public wake(reason: EcoReason = "manual"): void {
    if (this.disposed || this.ecoMode === "active") {
      return;
    }
    this.leaveSleep(reason);
  }

  public manualToggle(): void {
    if (this.ecoMode === "eco_sleep") {
      this.wake("manual");
    } else {
      this.manualSleep();
    }
  }

  // -------------------------------------------------------------------
  // Trigger handlers
  // -------------------------------------------------------------------

  /**
   * Handle a backend `presence.update`. Away requests an automatic sleep;
   * present cancels a pending away request and wakes immediately.
   */
  public handlePresenceUpdate(status: PresenceStatus): void {
    if (this.disposed) {
      return;
    }
    if (status === "away") {
      if (!this.resolveConfig().autoEnabled) {
        return;
      }
      this.requestAutoSleep("user_away");
      return;
    }
    this.cancelPendingAutoSleep("user_away");
    if (this.ecoMode === "eco_sleep") {
      this.wake("user_away");
    }
  }

  /** A streaming chat delta is an active conversation and wakes eco sleep. */
  public notifyChatDelta(): void {
    this.handleExternalActivity();
  }

  /** A server-pushed TTS playback must never stay frozen. */
  public notifyAudioPlay(): void {
    this.handleExternalActivity();
  }

  // -------------------------------------------------------------------
  // State transitions
  // -------------------------------------------------------------------

  private enterSleep(reason: EcoReason): void {
    if (this.disposed || this.ecoMode === "eco_sleep") {
      return;
    }
    this.clearTimers();
    this.pendingAutoReason = null;
    this.ecoMode = "eco_sleep";
    this.reason = reason;
    const transition: EcoTransition = {
      from: "active",
      to: "eco_sleep",
      reason,
      at: this.now(),
    };
    this.notifyTransition(transition);
    this.transport(transition);
  }

  private leaveSleep(reason: EcoReason): void {
    if (this.disposed || this.ecoMode === "active") {
      return;
    }
    this.clearTimers();
    this.pendingAutoReason = null;
    const at = this.now();
    this.ecoMode = "active";
    this.reason = null;
    this.lastActivityAt = at;
    this.lastIdleTimerResetAt = at;
    const transition: EcoTransition = {
      from: "eco_sleep",
      to: "active",
      reason,
      at,
    };
    this.notifyTransition(transition);
    this.transport(transition);
    this.refreshTimers();
  }

  private notifyTransition(transition: EcoTransition): void {
    try {
      this.options.onTransition?.(transition);
    } catch (error) {
      console.error("[EcoController] onTransition callback failed", error);
    }
  }

  private transport(transition: EcoTransition): void {
    try {
      this.sendEcoState({
        eco_mode: transition.to,
        reason: transition.reason,
      });
    } catch (error) {
      console.warn("[EcoController] client.eco_state send failed", error);
    }
  }

  // -------------------------------------------------------------------
  // Automatic sleep requests and lock handling
  // -------------------------------------------------------------------

  private requestAutoSleep(reason: EcoReason): void {
    if (this.disposed || this.ecoMode !== "active") {
      return;
    }
    if (!this.resolveConfig().autoEnabled) {
      return;
    }
    if (reason === "tab_hidden" && !this.isDocumentHidden()) {
      return;
    }

    if (this.isLocked()) {
      if (
        this.pendingAutoReason === null ||
        autoSleepPriority(reason) >
          autoSleepPriority(this.pendingAutoReason)
      ) {
        this.pendingAutoReason = reason;
      }
      this.scheduleLockRetry();
      return;
    }

    this.enterSleep(reason);
  }

  private scheduleLockRetry(): void {
    if (
      !this.hasDom ||
      this.disposed ||
      this.lockRetryTimer !== null
    ) {
      return;
    }
    this.lockRetryTimer = window.setTimeout(() => {
      this.lockRetryTimer = null;
      if (this.disposed || this.ecoMode !== "active") {
        return;
      }
      if (!this.resolveConfig().autoEnabled) {
        this.pendingAutoReason = null;
        return;
      }
      if (this.isLocked()) {
        this.scheduleLockRetry();
        return;
      }
      const pending = this.pendingAutoReason;
      this.pendingAutoReason = null;
      if (pending === null) {
        return;
      }
      if (pending === "tab_hidden" && !this.isDocumentHidden()) {
        return;
      }
      this.enterSleep(pending);
    }, LOCK_RETRY_MS);
  }

  private cancelPendingAutoSleep(reason: EcoReason): void {
    if (this.pendingAutoReason === reason) {
      this.pendingAutoReason = null;
      this.clearLockRetryTimer();
    }
  }

  private isLocked(): boolean {
    return (
      this.readBoolean(this.options.isActivityLocked) ||
      this.readBoolean(this.options.isStreaming) ||
      this.readBoolean(this.options.isAudioPlaying)
    );
  }

  private readBoolean(provider: (() => boolean) | undefined): boolean {
    if (!provider) {
      return false;
    }
    try {
      return provider() === true;
    } catch {
      return false;
    }
  }

  // -------------------------------------------------------------------
  // Timers
  // -------------------------------------------------------------------

  private refreshTimers(): void {
    this.clearHiddenTimer();
    this.clearIdleTimer();
    if (this.disposed || this.ecoMode !== "active") {
      return;
    }
    const config = this.resolveConfig();
    if (!config.autoEnabled) {
      return;
    }
    if (this.isDocumentHidden()) {
      if (this.hiddenSinceAt === null) {
        this.hiddenSinceAt = this.now();
      }
      this.scheduleHiddenTimer();
    } else {
      this.hiddenSinceAt = null;
    }
    this.scheduleIdleTimer();
  }

  private scheduleHiddenTimer(): void {
    this.clearHiddenTimer();
    if (
      !this.hasDom ||
      this.disposed ||
      this.ecoMode !== "active"
    ) {
      return;
    }
    const config = this.resolveConfig();
    if (!config.autoEnabled || !this.isDocumentHidden()) {
      return;
    }
    if (this.hiddenSinceAt === null) {
      this.hiddenSinceAt = this.now();
    }
    const elapsed = this.now() - this.hiddenSinceAt;
    const remaining = Math.max(0, config.hiddenDelayMs - elapsed);
    this.hiddenTimer = window.setTimeout(() => {
      this.hiddenTimer = null;
      if (this.disposed || this.ecoMode !== "active") {
        return;
      }
      if (!this.isDocumentHidden()) {
        return;
      }
      this.requestAutoSleep("tab_hidden");
    }, remaining);
  }

  private scheduleIdleTimer(): void {
    this.clearIdleTimer();
    if (
      !this.hasDom ||
      this.disposed ||
      this.ecoMode !== "active"
    ) {
      return;
    }
    const config = this.resolveConfig();
    if (!config.autoEnabled) {
      return;
    }
    const elapsed = this.now() - this.lastActivityAt;
    const remaining = Math.max(0, config.idleTimeoutMs - elapsed);
    this.idleTimer = window.setTimeout(() => {
      this.idleTimer = null;
      if (this.disposed || this.ecoMode !== "active") {
        return;
      }
      this.requestAutoSleep("idle_timeout");
    }, remaining);
  }

  private clearTimers(): void {
    this.clearHiddenTimer();
    this.clearIdleTimer();
    this.clearLockRetryTimer();
  }

  private clearHiddenTimer(): void {
    if (this.hiddenTimer !== null) {
      window.clearTimeout(this.hiddenTimer);
      this.hiddenTimer = null;
    }
  }

  private clearIdleTimer(): void {
    if (this.idleTimer !== null) {
      window.clearTimeout(this.idleTimer);
      this.idleTimer = null;
    }
  }

  private clearLockRetryTimer(): void {
    if (this.lockRetryTimer !== null) {
      window.clearTimeout(this.lockRetryTimer);
      this.lockRetryTimer = null;
    }
  }

  private resolveConfig(): NormalizedConfig {
    let raw: EcoControllerConfig | null | undefined;
    try {
      raw = this.options.getConfig
        ? this.options.getConfig()
        : this.options.config;
    } catch {
      raw = undefined;
    }
    return {
      autoEnabled: raw?.eco_auto_enabled !== false,
      hiddenDelayMs: Math.round(
        normalizeNumber(
          raw?.eco_hidden_delay_sec,
          DEFAULT_HIDDEN_DELAY_SEC,
          0,
        ) * 1_000,
      ),
      idleTimeoutMs: Math.round(
        normalizeNumber(
          raw?.eco_idle_timeout_min,
          DEFAULT_IDLE_TIMEOUT_MIN,
          0,
        ) * 60_000,
      ),
    };
  }

  private isDocumentHidden(): boolean {
    return this.hasDom && document.visibilityState === "hidden";
  }

  private isDocumentVisible(): boolean {
    return !this.hasDom || document.visibilityState !== "hidden";
  }

  // -------------------------------------------------------------------
  // Signal sources: DOM, visibility and WebSocket
  // -------------------------------------------------------------------

  private readonly handleVisibilityChange = (): void => {
    if (this.disposed) {
      return;
    }
    const now = this.now();
    if (this.isDocumentVisible()) {
      this.clearHiddenTimer();
      this.hiddenSinceAt = null;
      this.cancelPendingAutoSleep("tab_hidden");
      this.cancelPendingAutoSleep("idle_timeout");
      if (this.ecoMode === "eco_sleep") {
        if (this.reason === "tab_hidden") {
          this.wake("tab_hidden");
        }
        return;
      }
      this.lastActivityAt = now;
      this.lastIdleTimerResetAt = now;
      this.scheduleIdleTimer();
      return;
    }

    if (this.hiddenSinceAt === null) {
      this.hiddenSinceAt = now;
    }
    this.scheduleHiddenTimer();
  };

  private readonly handleActivity = (event: Event): void => {
    if (this.disposed) {
      return;
    }
    const now = this.now();
    this.lastActivityAt = now;

    if (this.ecoMode === "eco_sleep") {
      if (this.reason === "idle_timeout") {
        this.wake("idle_timeout");
        return;
      }
      if (this.reason === "tab_hidden" && this.isDocumentVisible()) {
        this.wake("tab_hidden");
        return;
      }
      return;
    }

    this.cancelPendingAutoSleep("idle_timeout");
    if (
      this.pendingAutoReason === "tab_hidden" &&
      this.isDocumentVisible()
    ) {
      this.cancelPendingAutoSleep("tab_hidden");
    }

    const continuous = CONTINUOUS_ACTIVITY_EVENT_TYPES.has(event.type);
    if (
      continuous &&
      now - this.lastIdleTimerResetAt < IDLE_ACTIVITY_THROTTLE_MS
    ) {
      return;
    }
    this.lastIdleTimerResetAt = now;
    this.scheduleIdleTimer();
  };

  private handleExternalActivity(): void {
    if (this.disposed) {
      return;
    }
    const now = this.now();
    this.lastActivityAt = now;
    if (this.ecoMode === "eco_sleep") {
      this.wake("manual");
      return;
    }
    this.cancelPendingAutoSleep("user_away");
    this.cancelPendingAutoSleep("idle_timeout");
    this.lastIdleTimerResetAt = now;
    this.scheduleIdleTimer();
  }

  private attachDomListeners(): void {
    if (!this.hasDom || this.domListenersAttached) {
      return;
    }
    this.domListenersAttached = true;
    document.addEventListener(
      "visibilitychange",
      this.handleVisibilityChange,
    );
    for (const type of ACTIVITY_EVENT_TYPES) {
      window.addEventListener(type, this.handleActivity, {
        passive: true,
        capture: true,
      });
    }
  }

  private detachDomListeners(): void {
    if (!this.hasDom || !this.domListenersAttached) {
      return;
    }
    this.domListenersAttached = false;
    document.removeEventListener(
      "visibilitychange",
      this.handleVisibilityChange,
    );
    for (const type of ACTIVITY_EVENT_TYPES) {
      window.removeEventListener(type, this.handleActivity, true);
    }
  }

  private attachWsListeners(): void {
    this.wsUnsubscribers = [
      wsClient.on("presence.update", (payload) => {
        this.handlePresenceUpdate(payload.status);
      }),
      wsClient.on("chat.delta", () => {
        this.notifyChatDelta();
      }),
      wsClient.on("audio.play", () => {
        this.notifyAudioPlay();
      }),
    ];
  }

  private detachWsListeners(): void {
    for (const unsubscribe of this.wsUnsubscribers) {
      unsubscribe();
    }
    this.wsUnsubscribers = [];
  }
}

export default EcoController;
