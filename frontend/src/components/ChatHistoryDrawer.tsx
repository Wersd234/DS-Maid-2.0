import { useEffect } from "react";
import type { LucideIcon } from "lucide-react";
import {
  AlertTriangle,
  Bot,
  ChevronDown,
  History,
  Loader2,
  RefreshCw,
  ShieldAlert,
  UserRound,
  Wrench,
  X,
} from "lucide-react";

import { useChatStore } from "../store/useChatStore";
import type {
  ChatChannel,
  ChatHistoryItem,
  ChatRole,
} from "../types/protocol";

const ROLE_LABELS: Record<ChatRole, string> = {
  user: "主人",
  assistant: "鲸鱼娘",
  tool: "工具",
  system: "系统",
};

const CHANNEL_LABELS: Record<ChatChannel, string> = {
  web_voice: "网页语音",
  web_text: "网页文字",
  im_discord: "Discord",
  im_qq: "QQ",
  proactive: "主动关怀",
};

function formatTimestamp(iso: string): string {
  const timestamp = Date.parse(iso);
  if (!Number.isFinite(timestamp)) {
    return iso;
  }
  return new Date(timestamp).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
  });
}

function roleIcon(role: ChatRole): LucideIcon {
  switch (role) {
    case "assistant":
      return Bot;
    case "tool":
      return Wrench;
    case "system":
      return ShieldAlert;
    case "user":
    default:
      return UserRound;
  }
}

function HistoryEntry({ item }: { item: ChatHistoryItem }) {
  const Icon = roleIcon(item.role);
  const text = item.clean_text || item.content;
  return (
    <li className={`history-item history-item-${item.role}`}>
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px]">
        <Icon className="h-3.5 w-3.5 text-gold/80" />
        <span className="font-medium text-cream/80">
          {ROLE_LABELS[item.role]}
        </span>
        <span className="channel-chip">
          {CHANNEL_LABELS[item.channel]}
        </span>
        {item.tool_name ? (
          <span className="channel-chip">{item.tool_name}</span>
        ) : null}
        <span className="ml-auto whitespace-nowrap text-cream/35">
          {formatTimestamp(item.created_at)}
        </span>
      </div>
      <p className="mt-1 whitespace-pre-wrap break-words text-[12.5px] leading-relaxed text-cream/80">
        {text}
      </p>
    </li>
  );
}

export function ChatHistoryDrawer() {
  const open = useChatStore((state) => state.historyOpen);
  const items = useChatStore((state) => state.historyItems);
  const hasMore = useChatStore((state) => state.historyHasMore);
  const loading = useChatStore((state) => state.historyLoading);
  const error = useChatStore((state) => state.historyError);
  const closeHistory = useChatStore((state) => state.closeHistory);
  const refreshHistory = useChatStore((state) => state.refreshHistory);
  const loadMoreHistory = useChatStore((state) => state.loadMoreHistory);

  useEffect(() => {
    if (!open) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent): void => {
      if (event.key === "Escape") {
        closeHistory();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [open, closeHistory]);

  if (!open) {
    return null;
  }

  return (
    <div className="fixed inset-0 z-50">
      <button
        type="button"
        className="drawer-backdrop absolute inset-0"
        onClick={closeHistory}
        aria-label="关闭聊天历史"
      />

      <aside
        className="history-drawer absolute inset-y-0 right-0 z-10"
        role="dialog"
        aria-modal="true"
        aria-label="完整聊天历史"
      >
        <div className="flex items-start justify-between gap-3 border-b border-gold/20 px-5 pb-4 pt-5">
          <div className="min-w-0">
            <div className="flex items-center gap-2">
              <History className="h-4 w-4 text-gold" />
              <h2 className="font-display text-sm tracking-[0.14em] text-cream">
                航海日志
              </h2>
            </div>
            <p className="mt-1 text-[11px] text-cream/50">
              完整跨端聊天历史 · 最新消息在上 · 网页 / 语音 / Discord
            </p>
          </div>
          <div className="flex shrink-0 items-center gap-1">
            <button
              type="button"
              className="drawer-icon-button"
              onClick={() => {
                void refreshHistory();
              }}
              aria-label="刷新聊天历史"
              title="刷新聊天历史"
            >
              <RefreshCw
                className={`h-4 w-4 ${loading ? "animate-spin" : ""}`}
              />
            </button>
            <button
              type="button"
              className="drawer-icon-button"
              onClick={closeHistory}
              aria-label="关闭聊天历史抽屉"
              title="关闭"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        <div className="drawer-scroll">
          {error ? (
            <div className="history-error" role="alert">
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span className="min-w-0 break-words">{error}</span>
              <button
                type="button"
                className="history-retry-button"
                onClick={() => {
                  void refreshHistory();
                }}
              >
                重试
              </button>
            </div>
          ) : null}

          {loading && items.length === 0 ? (
            <div className="history-loading">
              <Loader2 className="h-4 w-4 animate-spin" />
              正在打捞历史消息…
            </div>
          ) : null}

          {!loading && !error && items.length === 0 ? (
            <div className="history-empty">
              还没有历史消息。先和鲸鱼娘聊一句吧。
            </div>
          ) : null}

          {items.length > 0 ? (
            <ol className="space-y-3">
              {items.map((item) => (
                <HistoryEntry key={item.id} item={item} />
              ))}
            </ol>
          ) : null}

          {hasMore ? (
            <div className="mt-5 flex justify-center">
              <button
                type="button"
                className="history-load-more"
                onClick={() => {
                  void loadMoreHistory();
                }}
                disabled={loading}
              >
                {loading ? (
                  <Loader2 className="h-3.5 w-3.5 animate-spin" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5" />
                )}
                加载更早的消息
              </button>
            </div>
          ) : items.length > 0 ? (
            <p className="mt-5 text-center text-[10px] tracking-wide text-cream/35">
              已抵达航海日志的起点
            </p>
          ) : null}
        </div>
      </aside>
    </div>
  );
}
