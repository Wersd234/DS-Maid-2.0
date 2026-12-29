import {
  SERVER_EVENT_TYPES,
  type ClientEventOf,
  type ClientEventPayloadMap,
  type ClientEventType,
  type EcoMode,
  type RenderMode,
  type ServerEvent,
  type ServerEventOf,
  type ServerEventPayloadMap,
  type ServerEventType,
} from "../types/protocol";

export type WsConnectionState =
  | "idle"
  | "connecting"
  | "open"
  | "reconnecting"
  | "closed";

export interface HelloState {
  render_mode: RenderMode;
  eco_mode: EcoMode;
}

export type HelloStateProvider = () => HelloState;

type AnyServerListener = (event: ServerEvent) => void;
type ServerListener<T extends ServerEventType> = (
  payload: ServerEventPayloadMap[T],
  event: ServerEventOf<T>,
) => void;

const PING_INTERVAL_MS = 30_000;
const RECONNECT_BASE_MS = 1_000;
const RECONNECT_MAX_MS = 15_000;
const SERVER_EVENT_TYPE_SET: ReadonlySet<string> = new Set<string>(
  SERVER_EVENT_TYPES,
);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isServerEventType(value: string): value is ServerEventType {
  return SERVER_EVENT_TYPE_SET.has(value);
}

function generateClientId(): string {
  try {
    if (
      typeof crypto !== "undefined" &&
      typeof crypto.randomUUID === "function"
    ) {
      return crypto.randomUUID();
    }
  } catch {
    // Fall through to the timestamp-based fallback below.
  }
  const random = Math.floor(Math.random() * 0xffffffff)
    .toString(16)
    .padStart(8, "0");
  return `client-${Date.now().toString(36)}-${random}`;
}

/**
 * WebSocket client for `GET /ws`.
 *
 * Responsibilities:
 * - establish the connection and send `client.hello` right after `open`;
 * - send `ping` every 30 seconds;
 * - reconnect with capped exponential backoff after an unexpected close;
 * - validate the envelope and dispatch typed server events to subscribers.
 */
export class WsClient {
  private socket: WebSocket | null = null;
  private status: WsConnectionState = "idle";
  private manualClose = false;
  private reconnectAttempt = 0;
  private reconnectTimer: number | null = null;
  private pingTimer: number | null = null;
  private readonly clientId = generateClientId();
  private helloProvider: HelloStateProvider = () => ({
    render_mode: "live2d",
    eco_mode: "active",
  });

  private readonly listeners = new Map<
    ServerEventType,
    Set<AnyServerListener>
  >();
  private readonly anyListeners = new Set<AnyServerListener>();
  private readonly statusListeners = new Set<
    (status: WsConnectionState) => void
  >();

  // -----------------------------------------------------------------
  // Connection lifecycle
  // -----------------------------------------------------------------

  /** Connect (idempotent while connecting or already open). */
  connect(): void {
    this.manualClose = false;
    if (
      this.socket &&
      (this.socket.readyState === WebSocket.CONNECTING ||
        this.socket.readyState === WebSocket.OPEN)
    ) {
      return;
    }
    this.reconnectAttempt = 0;
    this.clearReconnectTimer();
    this.openSocket();
  }

  /** Close permanently and suppress automatic reconnection. */
  close(): void {
    this.manualClose = true;
    this.clearReconnectTimer();
    this.stopPing();
    const socket = this.socket;
    this.socket = null;
    if (socket) {
      socket.onopen = null;
      socket.onmessage = null;
      socket.onerror = null;
      socket.onclose = null;
      try {
        socket.close(1000, "client closed");
      } catch {
        // The socket may already be in CLOSING/CLOSED state.
      }
    }
    this.reconnectAttempt = 0;
    this.setStatus("closed");
  }

  isOpen(): boolean {
    return this.socket?.readyState === WebSocket.OPEN;
  }

  getStatus(): WsConnectionState {
    return this.status;
  }

  setHelloProvider(provider: HelloStateProvider): void {
    this.helloProvider = provider;
  }

  /**
   * Send `client.hello` with the provider's current render/eco state.
   * Called automatically on every successful (re)connection.
   */
  sendHello(): boolean {
    let state: HelloState;
    try {
      state = this.helloProvider();
    } catch {
      state = { render_mode: "live2d", eco_mode: "active" };
    }
    return this.send("client.hello", {
      client_id: this.clientId,
      render_mode: state.render_mode,
      eco_mode: state.eco_mode,
    });
  }

  // -----------------------------------------------------------------
  // Typed send / subscribe
  // -----------------------------------------------------------------

  send<T extends ClientEventType>(
    type: T,
    payload: ClientEventPayloadMap[T],
  ): boolean {
    const socket = this.socket;
    if (!socket || socket.readyState !== WebSocket.OPEN) {
      return false;
    }
    const frame: ClientEventOf<T> = {
      type,
      ts: new Date().toISOString(),
      payload,
    };
    try {
      socket.send(JSON.stringify(frame));
      return true;
    } catch {
      return false;
    }
  }

  /**
   * Subscribe to one server event type. Returns an unsubscribe function.
   */
  on<T extends ServerEventType>(
    type: T,
    handler: ServerListener<T>,
  ): () => void {
    const listener: AnyServerListener = (event) => {
      if (event.type !== type) {
        return;
      }
      handler(
        event.payload as ServerEventPayloadMap[T],
        event as ServerEventOf<T>,
      );
    };
    let bucket = this.listeners.get(type);
    if (!bucket) {
      bucket = new Set<AnyServerListener>();
      this.listeners.set(type, bucket);
    }
    bucket.add(listener);
    return () => {
      bucket?.delete(listener);
      if (bucket && bucket.size === 0) {
        this.listeners.delete(type);
      }
    };
  }

  /** Subscribe to every valid server event. Returns an unsubscribe function. */
  onAny(handler: AnyServerListener): () => void {
    this.anyListeners.add(handler);
    return () => {
      this.anyListeners.delete(handler);
    };
  }

  /**
   * Subscribe to connection-state changes. The current state is delivered
   * immediately so the UI never renders a stale status.
   */
  subscribeStatus(
    listener: (status: WsConnectionState) => void,
  ): () => void {
    this.statusListeners.add(listener);
    listener(this.status);
    return () => {
      this.statusListeners.delete(listener);
    };
  }

  // -----------------------------------------------------------------
  // Socket internals
  // -----------------------------------------------------------------

  private resolveUrl(): string {
    const protocol = window.location.protocol === "https:" ? "wss:" : "ws:";
    return `${protocol}//${window.location.host}/ws`;
  }

  private openSocket(): void {
    if (this.manualClose) {
      return;
    }
    this.setStatus(this.reconnectAttempt > 0 ? "reconnecting" : "connecting");

    let socket: WebSocket;
    try {
      socket = new WebSocket(this.resolveUrl());
    } catch (error) {
      this.handleSocketFailure(error);
      return;
    }

    this.socket = socket;

    socket.onopen = () => {
      if (this.socket !== socket) {
        return;
      }
      this.reconnectAttempt = 0;
      this.setStatus("open");
      this.startPing();
      this.sendHello();
    };

    socket.onmessage = (event) => {
      void this.handleMessage(event.data);
    };

    socket.onerror = () => {
      // `onclose` follows and owns the reconnect decision.
    };

    socket.onclose = () => {
      if (this.socket !== socket) {
        return;
      }
      this.socket = null;
      this.stopPing();
      if (this.manualClose) {
        this.setStatus("closed");
        return;
      }
      this.scheduleReconnect();
    };
  }

  private handleSocketFailure(error: unknown): void {
    console.warn("[wsClient] WebSocket connection failed", error);
    this.socket = null;
    this.stopPing();
    if (!this.manualClose) {
      this.scheduleReconnect();
    }
  }

  private scheduleReconnect(): void {
    if (this.manualClose) {
      return;
    }
    this.reconnectAttempt += 1;
    const exponent = Math.min(this.reconnectAttempt - 1, 5);
    const baseDelay = Math.min(
      RECONNECT_BASE_MS * 2 ** exponent,
      RECONNECT_MAX_MS,
    );
    const jitter = Math.floor(baseDelay * 0.2 * Math.random());
    this.setStatus("reconnecting");
    this.clearReconnectTimer();
    this.reconnectTimer = window.setTimeout(() => {
      this.reconnectTimer = null;
      this.openSocket();
    }, baseDelay + jitter);
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      window.clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private startPing(): void {
    this.stopPing();
    this.pingTimer = window.setInterval(() => {
      this.send("ping", {});
    }, PING_INTERVAL_MS);
  }

  private stopPing(): void {
    if (this.pingTimer !== null) {
      window.clearInterval(this.pingTimer);
      this.pingTimer = null;
    }
  }

  private setStatus(status: WsConnectionState): void {
    if (this.status === status) {
      return;
    }
    this.status = status;
    for (const listener of this.statusListeners) {
      listener(status);
    }
  }

  private async handleMessage(data: unknown): Promise<void> {
    let text: string;
    if (typeof data === "string") {
      text = data;
    } else if (data instanceof Blob) {
      text = await data.text();
    } else if (data instanceof ArrayBuffer) {
      text = new TextDecoder().decode(data);
    } else {
      return;
    }
    this.handleText(text);
  }

  private handleText(text: string): void {
    let parsed: unknown;
    try {
      parsed = JSON.parse(text) as unknown;
    } catch {
      return;
    }
    if (!isRecord(parsed)) {
      return;
    }
    const rawType = parsed.type;
    const rawTs = parsed.ts;
    const rawPayload = parsed.payload;
    if (
      typeof rawType !== "string" ||
      typeof rawTs !== "string" ||
      !isRecord(rawPayload)
    ) {
      return;
    }
    if (!isServerEventType(rawType)) {
      return;
    }
    const event = {
      type: rawType,
      ts: rawTs,
      payload: rawPayload,
    } as ServerEvent;
    const bucket = this.listeners.get(rawType);
    if (bucket) {
      for (const listener of bucket) {
        listener(event);
      }
    }
    for (const listener of this.anyListeners) {
      listener(event);
    }
  }
}

export const wsClient = new WsClient();
