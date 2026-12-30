import { useEffect, useState } from "react";
import {
  Check,
  Clock,
  ShieldAlert,
  X,
} from "lucide-react";

import { useChatStore } from "../store/useChatStore";
import type { PendingToolConfirmation } from "../store/useChatStore";

function ConfirmDialog({
  item,
  pendingCount,
}: {
  item: PendingToolConfirmation;
  pendingCount: number;
}) {
  const resolveConfirmation = useChatStore(
    (state) => state.resolveConfirmation,
  );
  const expireConfirmation = useChatStore(
    (state) => state.expireConfirmation,
  );

  const deadline = item.receivedAt + item.expires_in_sec * 1_000;
  const [remainingSec, setRemainingSec] = useState(() =>
    Math.max(0, Math.ceil((deadline - Date.now()) / 1_000)),
  );

  useEffect(() => {
    const tick = (): void => {
      const seconds = Math.max(
        0,
        Math.ceil((deadline - Date.now()) / 1_000),
      );
      setRemainingSec(seconds);
      if (seconds <= 0) {
        expireConfirmation(item.audit_id);
      }
    };
    tick();
    const timer = window.setInterval(tick, 1_000);
    return () => {
      window.clearInterval(timer);
    };
  }, [deadline, expireConfirmation, item.audit_id]);

  const minutes = Math.floor(remainingSec / 60);
  const seconds = remainingSec % 60;
  const countdownText = `${String(minutes).padStart(2, "0")}:${String(
    seconds,
  ).padStart(2, "0")}`;
  const remainingRatio =
    item.expires_in_sec > 0
      ? Math.min(1, Math.max(0, remainingSec / item.expires_in_sec))
      : 0;
  const prettyArguments =
    JSON.stringify(item.arguments, null, 2) ?? "{}";
  const expired = remainingSec <= 0;

  return (
    <div
      className="modal-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="tool-confirm-title"
      aria-describedby="tool-confirm-summary"
    >
      <div className="modal-card">
        <div className="flex items-start justify-between gap-4">
          <div className="flex min-w-0 items-start gap-3">
            <div className="modal-icon">
              <ShieldAlert className="h-5 w-5" />
            </div>
            <div className="min-w-0">
              <h2
                id="tool-confirm-title"
                className="font-display text-base font-semibold tracking-wide text-cream"
              >
                L3 危险操作审批
              </h2>
              <p className="mt-1 truncate text-[11px] text-cream/50">
                工具 {item.tool_name} · 插件 {item.plugin_id}
              </p>
            </div>
          </div>
          <span
            className={`modal-countdown ${
              remainingSec <= 20 ? "modal-countdown-warning" : ""
            }`}
            aria-label={`剩余 ${countdownText}`}
          >
            <Clock className="h-3.5 w-3.5" />
            {countdownText}
          </span>
        </div>

        <p
          id="tool-confirm-summary"
          className="modal-summary"
        >
          {item.summary}
        </p>

        <div className="mt-4">
          <div className="mb-1.5 flex items-center gap-2 text-[11px] font-medium text-cream/55">
            参数详情
            <span className="font-mono text-[10px] text-cream/35">
              audit_id: {item.audit_id}
            </span>
          </div>
          <pre className="modal-args">{prettyArguments}</pre>
        </div>

        <div className="modal-countdown-bar" aria-hidden="true">
          <div
            className="modal-countdown-fill"
            style={{ width: `${remainingRatio * 100}%` }}
          />
        </div>

        <div className="mt-4 flex flex-wrap items-center justify-end gap-2">
          {pendingCount > 1 ? (
            <span className="mr-auto text-[11px] text-cream/45">
              另有 {pendingCount - 1} 个待确认操作
            </span>
          ) : null}
          <button
            type="button"
            className="modal-secondary-button"
            onClick={() => {
              void resolveConfirmation(item.audit_id, false);
            }}
            disabled={expired}
            title="取消本次工具执行"
          >
            <X className="h-4 w-4" />
            拒绝
          </button>
          <button
            type="button"
            className="modal-primary-button"
            onClick={() => {
              void resolveConfirmation(item.audit_id, true);
            }}
            disabled={expired}
            title="批准本次工具执行"
          >
            <Check className="h-4 w-4" />
            批准执行
          </button>
        </div>
      </div>
    </div>
  );
}

export function ToolConfirmModal() {
  const queue = useChatStore((state) => state.confirmQueue);
  const item = queue[0];
  if (!item) {
    return null;
  }
  return (
    <ConfirmDialog
      key={item.audit_id}
      item={item}
      pendingCount={queue.length}
    />
  );
}
