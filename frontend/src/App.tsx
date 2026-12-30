import { useEffect, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Info,
  X,
} from "lucide-react";

import { ChatHistoryDrawer } from "./components/ChatHistoryDrawer";
import { ChatInputBar } from "./components/ChatInputBar";
import { SpeechBubble } from "./components/SpeechBubble";
import { SettingsModal } from "./components/settings/SettingsModal";
import StageCanvas from "./components/StageCanvas";
import { ToolConfirmModal } from "./components/ToolConfirmModal";
import { TopStatusBar } from "./components/TopStatusBar";
import { wsClient } from "./services/wsClient";
import {
  bindAppWsEvents,
  useAppStore,
} from "./store/useAppStore";
import {
  bindChatWsEvents,
  disposeChatCancellation,
} from "./store/useChatStore";
import { useSettingsStore } from "./store/useSettingsStore";
import type { RenderMode } from "./types/protocol";

function normalizeRenderMode(value: string): RenderMode | null {
  if (value === "vrm" || value === "live2d") {
    return "live2d";
  }
  if (value === "minimal") {
    return "minimal";
  }
  return null;
}

function ToastViewport() {
  const toast = useAppStore((state) => state.toast);
  const dismissToast = useAppStore((state) => state.dismissToast);

  if (!toast) {
    return null;
  }
  const Icon =
    toast.tone === "success"
      ? CheckCircle2
      : toast.tone === "error"
        ? AlertTriangle
        : Info;

  return (
    <div
      className={`toast toast-${toast.tone}`}
      role="status"
      aria-live="polite"
    >
      <Icon className="h-4 w-4 shrink-0" />
      <span className="min-w-0 flex-1 break-words">{toast.message}</span>
      <button
        type="button"
        className="toast-close-button"
        onClick={dismissToast}
        aria-label="关闭提示"
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}

export default function App() {
  const [settingsOpen, setSettingsOpen] = useState(false);

  useEffect(() => {
    const unbindChat = bindChatWsEvents();
    const unbindApp = bindAppWsEvents();

    wsClient.setHelloProvider(() => {
      const state = useAppStore.getState();
      return {
        render_mode: state.renderMode,
        eco_mode: state.ecoMode,
      };
    });
    wsClient.connect();

    void useSettingsStore
      .getState()
      .loadSettings()
      .then((settings) => {
        if (!settings) {
          return;
        }
        const mode = normalizeRenderMode(
          settings.display_eco.render_mode,
        );
        if (mode !== null) {
          useAppStore.getState().setRenderMode(mode);
        }
      });

    return () => {
      unbindChat();
      unbindApp();
      disposeChatCancellation();
    };
  }, []);

  return (
    <div className="app-shell">
      <StageCanvas />
      <TopStatusBar
        onOpenSettings={() => setSettingsOpen(true)}
      />
      <SpeechBubble />
      <ChatInputBar />
      <ChatHistoryDrawer />
      <ToolConfirmModal />
      <SettingsModal
        open={settingsOpen}
        onClose={() => setSettingsOpen(false)}
      />
      <ToastViewport />
    </div>
  );
}
