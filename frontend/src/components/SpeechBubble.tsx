import { useMemo, useState } from "react";
import {
  CheckCircle2,
  Loader2,
  Waves,
  Wrench,
  X,
  XCircle,
} from "lucide-react";

import { useChatStore } from "../store/useChatStore";
import type { ActionType, MoodType } from "../types/protocol";

const MOOD_LABELS: Record<MoodType, string> = {
  normal: "平静",
  happy: "开心",
  thinking: "思索",
  worried: "担忧",
  pout: "鼓腮",
  sleepy: "困倦",
};

const ACTION_LABELS: Record<ActionType, string> = {
  none: "待命",
  bow: "鞠躬",
  wave: "挥手",
  note: "记录",
  remind: "提醒",
  sit: "坐下",
};

export function SpeechBubble() {
  const streaming = useChatStore((state) => state.streaming);
  const messages = useChatStore((state) => state.messages);
  const toolProgress = useChatStore((state) => state.toolProgress);
  const mood = useChatStore((state) => state.mood);
  const action = useChatStore((state) => state.action);
  const speaking = useChatStore((state) => state.speaking);
  const [dismissedBubbleId, setDismissedBubbleId] = useState<
    string | null
  >(null);

  const lastAssistant = useMemo(() => {
    for (let index = messages.length - 1; index >= 0; index -= 1) {
      const message = messages[index];
      if (message.role === "assistant") {
        const text = message.cleanText || message.content;
        if (text) {
          return { id: message.id, text };
        }
      }
    }
    return null;
  }, [messages]);

  const lastAssistantText = lastAssistant?.text ?? "";
  const text = streaming ? streaming.text : lastAssistantText;
  const displayText = text || (streaming ? "……" : "");
  const showBubble = displayText.length > 0;
  const bubbleId = streaming?.messageId ?? lastAssistant?.id ?? null;
  const bubbleVisible =
    showBubble &&
    bubbleId !== null &&
    dismissedBubbleId !== bubbleId;

  if (!bubbleVisible && toolProgress.length === 0) {
    return null;
  }

  const showMeta = mood !== "normal" || action !== "none";

  return (
    <div className="speech-bubble-wrapper">
      <div className="flex flex-col items-center gap-2">
        {toolProgress.length > 0 ? (
          <div
            className="flex flex-wrap justify-center gap-2"
            aria-label="工具执行进度"
          >
            {toolProgress.map((tool) => (
              <div
                key={tool.audit_id}
                className={`tool-capsule tool-capsule-${tool.status}`}
              >
                <Wrench className="h-3.5 w-3.5 shrink-0 text-gold/85" />
                <span className="min-w-0 truncate">
                  {tool.display_label || tool.tool_name}
                </span>
                {tool.status === "running" ? (
                  <Loader2 className="h-3.5 w-3.5 shrink-0 animate-spin text-gold" />
                ) : tool.status === "succeeded" ? (
                  <CheckCircle2 className="h-3.5 w-3.5 shrink-0 text-emerald-300" />
                ) : (
                  <XCircle className="h-3.5 w-3.5 shrink-0 text-rose-300" />
                )}
              </div>
            ))}
          </div>
        ) : null}

        {bubbleVisible ? (
          <div className="speech-bubble-shell">
            <button
              type="button"
              className="speech-close-button"
              onClick={() => setDismissedBubbleId(bubbleId)}
              aria-label="关闭当前气泡"
              title="关闭当前气泡"
            >
              <X className="h-3.5 w-3.5" />
            </button>
            <div
              className="speech-bubble-card"
              role="log"
              aria-live="polite"
              aria-label="鲸鱼娘回复"
            >
              <div className="mb-1 flex items-center justify-between gap-2 pr-7">
                <span className="speech-eyebrow font-display">
                  DEEPSEEK MAID · 鲸鱼娘
                </span>
                {speaking ? (
                  <span className="speech-speaking">
                    <Waves className="h-3 w-3 animate-pulse" />
                    发声
                  </span>
                ) : null}
              </div>
              <div className="speech-scroll">
                <p className="speech-text">
                  {displayText}
                  {streaming ? (
                    <span
                      className="streaming-caret"
                      aria-hidden="true"
                    />
                  ) : null}
                </p>
              </div>
              {showMeta ? (
                <div className="speech-meta">
                  {mood !== "normal" ? (
                    <span className="speech-chip">
                      心情 · {MOOD_LABELS[mood]}
                    </span>
                  ) : null}
                  {action !== "none" ? (
                    <span className="speech-chip">
                      动作 · {ACTION_LABELS[action]}
                    </span>
                  ) : null}
                </div>
              ) : null}
            </div>
          </div>
        ) : null}
      </div>
    </div>
  );
}
