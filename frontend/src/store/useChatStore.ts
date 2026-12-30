import { create } from "zustand";

import { apiClient, getErrorMessage } from "../services/apiClient";
import { audioPlayer } from "../services/audioPlayer";
import { wsClient } from "../services/wsClient";
import type {
  ActionType,
  AudioPlayPayload,
  AvatarStatePayload,
  ChatChannel,
  ChatDeltaPayload,
  ChatDonePayload,
  ChatHistoryItem,
  ChatRole,
  ChatUserEchoPayload,
  IdleTarget,
  MoodType,
  ToolConfirmRequestPayload,
  ToolStatusPayload,
} from "../types/protocol";
import { useAppStore } from "./useAppStore";

const HISTORY_PAGE_SIZE = 50;
const TOOL_DISMISS_MS = 4_000;
const CANCEL_FALLBACK_MS = 1_500;

export interface ChatMessage {
  id: string;
  sessionId: string;
  channel: ChatChannel;
  role: ChatRole;
  content: string;
  cleanText: string;
  mood: MoodType | null;
  action: ActionType | null;
  toolName: string | null;
  createdAt: string;
}

export interface StreamingReply {
  messageId: string;
  text: string;
  startedAt: number;
}

export type ToolProgressCapsule = ToolStatusPayload & {
  updatedAt: number;
};

export type PendingToolConfirmation = ToolConfirmRequestPayload & {
  receivedAt: number;
};

export interface ChatState {
  /** Completed history messages plus optimistic user echoes. */
  messages: ChatMessage[];
  /** The assistant reply currently being streamed, if any. */
  streaming: StreamingReply | null;
  /** True from send until chat.done, including tool waits. */
  isGenerating: boolean;
  mood: MoodType;
  action: ActionType;
  speaking: boolean;
  idleTarget: IdleTarget;
  lipSyncLevel: number;
  audioPlaying: boolean;
  toolProgress: ToolProgressCapsule[];
  /** L3 confirmations waiting for a user decision, oldest first. */
  confirmQueue: PendingToolConfirmation[];
  ttsMuted: boolean;
  historyOpen: boolean;
  historyItems: ChatHistoryItem[];
  historyHasMore: boolean;
  historyLoading: boolean;
  historyLoaded: boolean;
  historyError: string | null;
}

export interface ChatActions {
  sendMessage: (text: string) => Promise<void>;
  applyUserEcho: (payload: ChatUserEchoPayload) => void;
  applyChatDelta: (payload: ChatDeltaPayload) => void;
  applyChatDone: (payload: ChatDonePayload) => void;
  applyAvatarState: (payload: AvatarStatePayload) => void;
  applyAudioPlay: (payload: AudioPlayPayload) => void;
  applyToolStatus: (payload: ToolStatusPayload) => void;
  dismissToolProgress: (auditId: string) => void;
  enqueueConfirmRequest: (payload: ToolConfirmRequestPayload) => void;
  resolveConfirmation: (
    auditId: string,
    approved: boolean,
  ) => Promise<void>;
  expireConfirmation: (auditId: string) => void;
  toggleTtsMuted: () => void;
  interruptTts: () => void;
  cancelGeneration: () => void;
  forceStopGeneration: () => void;
  setLipSyncLevel: (level: number) => void;
  handleAudioPlaybackChange: (
    playing: boolean,
    messageId: string | null,
  ) => void;
  openHistory: () => void;
  closeHistory: () => void;
  toggleHistory: () => void;
  refreshHistory: () => Promise<void>;
  loadMoreHistory: () => Promise<void>;
}

export type ChatStore = ChatState & ChatActions;

const toolDismissTimers = new Map<string, number>();
let cancelFallbackTimer: number | null = null;
let cancelNoticeShown = false;

function clearCancelFallback(): void {
  if (cancelFallbackTimer !== null) {
    window.clearTimeout(cancelFallbackTimer);
    cancelFallbackTimer = null;
  }
}

function clearToolProgressTimers(): void {
  for (const timer of toolDismissTimers.values()) {
    window.clearTimeout(timer);
  }
  toolDismissTimers.clear();
}

function showCancelledToastOnce(): void {
  if (cancelNoticeShown) {
    return;
  }
  cancelNoticeShown = true;
  useAppStore.getState().showToast("已停止生成", "info");
}

/** Clear the stop-button fallback timer when the app shell unmounts. */
export function disposeChatCancellation(): void {
  clearCancelFallback();
  cancelNoticeShown = false;
}

function createId(): string {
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
  return `local-${Date.now().toString(36)}-${Math.random()
    .toString(36)
    .slice(2, 10)}`;
}

function upsertMessage(
  messages: ChatMessage[],
  incoming: ChatMessage,
): ChatMessage[] {
  const index = messages.findIndex((message) => message.id === incoming.id);
  if (index < 0) {
    return [...messages, incoming];
  }
  const next = [...messages];
  next[index] = { ...next[index], ...incoming };
  return next;
}

function commitStreaming(
  messages: ChatMessage[],
  streaming: StreamingReply,
  mood: MoodType,
  action: ActionType,
): ChatMessage[] {
  const text = streaming.text.trim();
  if (!text) {
    return messages;
  }
  return upsertMessage(messages, {
    id: streaming.messageId,
    sessionId: "main",
    channel: "web_voice",
    role: "assistant",
    content: text,
    cleanText: text,
    mood,
    action,
    toolName: null,
    createdAt: new Date(streaming.startedAt).toISOString(),
  });
}

function mergeHistory(
  existing: ChatHistoryItem[],
  incoming: ChatHistoryItem[],
): ChatHistoryItem[] {
  const seen = new Set(existing.map((item) => item.id));
  const merged = [...existing];
  for (const item of incoming) {
    if (!seen.has(item.id)) {
      seen.add(item.id);
      merged.push(item);
    }
  }
  return merged;
}

function wakeFromEco(): void {
  const app = useAppStore.getState();
  if (app.ecoMode === "eco_sleep") {
    app.exitEco();
  }
}

export const useChatStore = create<ChatStore>((set, get) => ({
  messages: [],
  streaming: null,
  isGenerating: false,
  mood: "normal",
  action: "none",
  speaking: false,
  idleTarget: null,
  lipSyncLevel: 0,
  audioPlaying: false,
  toolProgress: [],
  confirmQueue: [],
  ttsMuted: false,
  historyOpen: false,
  historyItems: [],
  historyHasMore: false,
  historyLoading: false,
  historyLoaded: false,
  historyError: null,

  sendMessage: async (rawText) => {
    const text = rawText.trim();
    if (!text) {
      return;
    }
    const current = get();
    if (current.isGenerating || current.streaming !== null) {
      return;
    }
    clearCancelFallback();
    cancelNoticeShown = false;
    const enableTts = !get().ttsMuted;
    const localMessage: ChatMessage = {
      id: createId(),
      sessionId: "main",
      channel: "web_voice",
      role: "user",
      content: text,
      cleanText: text,
      mood: null,
      action: null,
      toolName: null,
      createdAt: new Date().toISOString(),
    };
    set((state) => ({
      messages: [...state.messages, localMessage],
    }));

    const sent = wsClient.send("chat.send", {
      text,
      channel: "web_voice",
      enable_tts: enableTts,
    });
    if (sent) {
      set({ isGenerating: true });
      return;
    }

    try {
      await apiClient.sendChat({
        text,
        channel: "web_voice",
        session_id: "main",
        enable_tts: enableTts,
      });
      useAppStore
        .getState()
        .showToast("WebSocket 未连接，消息已通过 HTTP 兜底提交", "info");
    } catch (error) {
      useAppStore
        .getState()
        .showToast(`发送失败：${getErrorMessage(error)}`, "error");
    }
  },

  applyUserEcho: (payload) => {
    const message: ChatMessage = {
      id: payload.message_id,
      sessionId: "main",
      channel: payload.channel,
      role: "user",
      content: payload.text,
      cleanText: payload.text,
      mood: null,
      action: null,
      toolName: null,
      createdAt: new Date().toISOString(),
    };
    set((state) => ({
      messages: upsertMessage(state.messages, message),
      isGenerating: true,
    }));
  },

  applyChatDelta: (payload) => {
    if (!payload.delta) {
      return;
    }
    const state = get();
    let messages = state.messages;
    let streaming = state.streaming;
    if (streaming && streaming.messageId !== payload.message_id) {
      messages = commitStreaming(messages, streaming, state.mood, state.action);
      streaming = null;
    }
    wakeFromEco();
    const text = streaming
      ? streaming.text + payload.delta
      : payload.delta;
    set({
      messages,
      isGenerating: true,
      streaming: {
        messageId: payload.message_id,
        text,
        startedAt: streaming?.startedAt ?? Date.now(),
      },
    });
  },

  applyChatDone: (payload) => {
    clearCancelFallback();
    const state = get();
    const cancelled = payload.cancelled === true;
    let messages = state.messages;
    const streaming = state.streaming;
    if (streaming && streaming.messageId !== payload.message_id) {
      messages = commitStreaming(
        messages,
        streaming,
        state.mood,
        state.action,
      );
    }
    const streamingText =
      streaming && streaming.messageId === payload.message_id
        ? streaming.text
        : "";
    const cleanText =
      cancelled && !payload.clean_text.trim()
        ? streamingText
        : payload.clean_text;
    if (!cancelled || cleanText.trim()) {
      const message: ChatMessage = {
        id: payload.message_id,
        sessionId: "main",
        channel: "web_voice",
        role: "assistant",
        content: cleanText,
        cleanText,
        mood: payload.mood,
        action: payload.action,
        toolName: null,
        createdAt: new Date().toISOString(),
      };
      messages = upsertMessage(messages, message);
    }
    if (cancelled) {
      clearToolProgressTimers();
    }
    set({
      messages,
      streaming: null,
      isGenerating: false,
      mood: payload.mood,
      action: payload.action,
      ...(cancelled
        ? {
            toolProgress: [],
            confirmQueue: [],
            speaking: false,
            audioPlaying: false,
            lipSyncLevel: 0,
          }
        : {}),
    });
    if (cancelled) {
      showCancelledToastOnce();
    } else {
      cancelNoticeShown = false;
    }
  },

  applyAvatarState: (payload) => {
    set({
      mood: payload.mood,
      action: payload.action,
      speaking: payload.speaking,
      idleTarget: payload.idle_target,
    });
  },

  applyAudioPlay: (payload) => {
    wakeFromEco();
    if (get().ttsMuted) {
      useAppStore
        .getState()
        .showToast("TTS 已静音，跳过本次播报", "info");
      return;
    }
    void audioPlayer.play(payload).catch((error: unknown) => {
      useAppStore.getState().showToast(getErrorMessage(error), "error");
    });
  },

  applyToolStatus: (payload) => {
    const previous = get().toolProgress;
    const existing = previous.find(
      (item) => item.audit_id === payload.audit_id,
    );
    const capsule: ToolProgressCapsule = {
      ...payload,
      updatedAt: Date.now(),
    };
    const timer = toolDismissTimers.get(payload.audit_id);
    if (timer !== undefined) {
      window.clearTimeout(timer);
      toolDismissTimers.delete(payload.audit_id);
    }
    const next = existing
      ? previous.map((item) =>
          item.audit_id === payload.audit_id ? capsule : item,
        )
      : [...previous, capsule];
    set({
      toolProgress: next,
      ...(payload.status === "running" ? { isGenerating: true } : {}),
    });

    if (payload.status !== "running") {
      const dismissTimer = window.setTimeout(() => {
        toolDismissTimers.delete(payload.audit_id);
        useChatStore.getState().dismissToolProgress(payload.audit_id);
      }, TOOL_DISMISS_MS);
      toolDismissTimers.set(payload.audit_id, dismissTimer);
    }
  },

  dismissToolProgress: (auditId) => {
    set((state) => ({
      toolProgress: state.toolProgress.filter(
        (item) => item.audit_id !== auditId,
      ),
    }));
  },

  enqueueConfirmRequest: (payload) => {
    if (
      get().confirmQueue.some(
        (item) => item.audit_id === payload.audit_id,
      )
    ) {
      return;
    }
    set((state) => ({
      confirmQueue: [
        ...state.confirmQueue,
        { ...payload, receivedAt: Date.now() },
      ],
      isGenerating: true,
    }));
  },

  resolveConfirmation: async (auditId, approved) => {
    const queue = get().confirmQueue;
    if (!queue.some((item) => item.audit_id === auditId)) {
      return;
    }
    set({
      confirmQueue: queue.filter((item) => item.audit_id !== auditId),
    });
    try {
      const sent = wsClient.send("tool.confirm_reply", {
        audit_id: auditId,
        approved,
      });
      if (!sent) {
        await apiClient.confirmTool(auditId, approved);
      }
      useAppStore
        .getState()
        .showToast(
          approved ? "已批准执行" : "已拒绝执行",
          approved ? "success" : "info",
        );
    } catch (error) {
      useAppStore
        .getState()
        .showToast(`审批提交失败：${getErrorMessage(error)}`, "error");
    }
  },

  expireConfirmation: (auditId) => {
    if (
      !get().confirmQueue.some((item) => item.audit_id === auditId)
    ) {
      return;
    }
    void get().resolveConfirmation(auditId, false);
  },

  toggleTtsMuted: () => {
    const next = !get().ttsMuted;
    audioPlayer.setMuted(next);
    set({ ttsMuted: next });
    useAppStore
      .getState()
      .showToast(next ? "TTS 已静音" : "TTS 已恢复", "info");
  },

  interruptTts: () => {
    audioPlayer.interrupt();
    set({
      speaking: false,
      audioPlaying: false,
      lipSyncLevel: 0,
    });
    useAppStore
      .getState()
      .showToast("已打断管家语音播报", "info");
  },

  cancelGeneration: () => {
    clearCancelFallback();
    cancelNoticeShown = false;
    const state = get();
    if (
      !state.isGenerating &&
      state.streaming === null &&
      state.toolProgress.length === 0 &&
      state.confirmQueue.length === 0
    ) {
      return;
    }
    const messageId = state.streaming?.messageId;
    wsClient.send(
      "chat.cancel",
      messageId ? { message_id: messageId } : {},
    );
    audioPlayer.interrupt();
    set({
      isGenerating: true,
      speaking: false,
      audioPlaying: false,
      lipSyncLevel: 0,
    });
    cancelFallbackTimer = window.setTimeout(() => {
      cancelFallbackTimer = null;
      useChatStore.getState().forceStopGeneration();
    }, CANCEL_FALLBACK_MS);
  },

  forceStopGeneration: () => {
    clearCancelFallback();
    const state = get();
    if (
      !state.isGenerating &&
      state.streaming === null &&
      state.toolProgress.length === 0 &&
      state.confirmQueue.length === 0
    ) {
      return;
    }
    clearToolProgressTimers();
    const messages = state.streaming
      ? commitStreaming(
          state.messages,
          state.streaming,
          state.mood,
          state.action,
        )
      : state.messages;
    set({
      messages,
      streaming: null,
      isGenerating: false,
      toolProgress: [],
      confirmQueue: [],
      speaking: false,
      audioPlaying: false,
      lipSyncLevel: 0,
    });
    showCancelledToastOnce();
  },

  setLipSyncLevel: (level) => {
    set({ lipSyncLevel: Math.min(1, Math.max(0, level)) });
  },

  handleAudioPlaybackChange: (playing, _messageId) => {
    if (playing) {
      set({ audioPlaying: true, speaking: true });
    } else {
      set({
        audioPlaying: false,
        speaking: false,
        lipSyncLevel: 0,
      });
    }
  },

  openHistory: () => {
    set({ historyOpen: true });
    void get().refreshHistory();
  },

  closeHistory: () => {
    set({ historyOpen: false });
  },

  toggleHistory: () => {
    if (get().historyOpen) {
      get().closeHistory();
    } else {
      get().openHistory();
    }
  },

  refreshHistory: async () => {
    if (get().historyLoading) {
      return;
    }
    set({ historyLoading: true, historyError: null });
    try {
      const response = await apiClient.getChatHistory({
        session_id: "main",
        limit: HISTORY_PAGE_SIZE,
      });
      set({
        historyItems: response.items,
        historyHasMore: response.has_more,
        historyLoaded: true,
        historyLoading: false,
        historyError: null,
      });
    } catch (error) {
      set({
        historyLoading: false,
        historyError: getErrorMessage(error),
      });
    }
  },

  loadMoreHistory: async () => {
    const state = get();
    if (
      state.historyLoading ||
      !state.historyHasMore ||
      state.historyItems.length === 0
    ) {
      return;
    }
    const beforeId =
      state.historyItems[state.historyItems.length - 1].id;
    set({ historyLoading: true, historyError: null });
    try {
      const response = await apiClient.getChatHistory({
        session_id: "main",
        limit: HISTORY_PAGE_SIZE,
        before_id: beforeId,
      });
      set((current) => ({
        historyItems: mergeHistory(current.historyItems, response.items),
        historyHasMore: response.has_more,
        historyLoading: false,
        historyError: null,
      }));
    } catch (error) {
      set({
        historyLoading: false,
        historyError: getErrorMessage(error),
      });
    }
  },
}));

/**
 * Wire chat, avatar, audio and tool server events into the chat store and
 * connect the AudioPlayer's amplitude/playback callbacks.
 */
export function bindChatWsEvents(): () => void {
  audioPlayer.setCallbacks({
    onAmplitude: (level) => {
      useChatStore.getState().setLipSyncLevel(level);
    },
    onPlaybackChange: (playing, messageId) => {
      useChatStore
        .getState()
        .handleAudioPlaybackChange(playing, messageId);
    },
    onError: (message) => {
      useAppStore.getState().showToast(message, "error");
    },
  });

  const unsubscribers: Array<() => void> = [
    wsClient.on("chat.user_echo", (payload) => {
      useChatStore.getState().applyUserEcho(payload);
    }),
    wsClient.on("chat.delta", (payload) => {
      useChatStore.getState().applyChatDelta(payload);
    }),
    wsClient.on("chat.done", (payload) => {
      useChatStore.getState().applyChatDone(payload);
    }),
    wsClient.on("avatar.state", (payload) => {
      useChatStore.getState().applyAvatarState(payload);
    }),
    wsClient.on("audio.play", (payload) => {
      useChatStore.getState().applyAudioPlay(payload);
    }),
    wsClient.on("tool.status", (payload) => {
      useChatStore.getState().applyToolStatus(payload);
    }),
    wsClient.on("tool.confirm_request", (payload) => {
      useChatStore.getState().enqueueConfirmRequest(payload);
    }),
  ];

  return () => {
    for (const unsubscribe of unsubscribers) {
      unsubscribe();
    }
  };
}
