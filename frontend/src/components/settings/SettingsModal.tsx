import { useEffect, useState } from "react";
import type { LucideIcon } from "lucide-react";
import {
  BrainCircuit,
  Database,
  Loader2,
  Monitor,
  Puzzle,
  Settings,
  UserRound,
  Video,
  X,
} from "lucide-react";

import { DisplayEcoTab } from "./DisplayEcoTab";
import { LlmTab } from "./LlmTab";
import { MediaEzvizTab } from "./MediaEzvizTab";
import { MemoryTab } from "./MemoryTab";
import { PersonaTab } from "./PersonaTab";
import { PluginsMcpTab } from "./PluginsMcpTab";
import { useSettingsStore } from "../../store/useSettingsStore";

type SettingsTabId =
  | "display_eco"
  | "llm"
  | "persona"
  | "media_ezviz"
  | "plugins_mcp"
  | "memory";

interface SettingsTabDefinition {
  id: SettingsTabId;
  label: string;
  eyebrow: string;
  icon: LucideIcon;
}

const TABS: readonly SettingsTabDefinition[] = [
  {
    id: "display_eco",
    label: "显示与节能",
    eyebrow: "DISPLAY · ECO",
    icon: Monitor,
  },
  {
    id: "llm",
    label: "大模型配置",
    eyebrow: "LLM",
    icon: BrainCircuit,
  },
  {
    id: "persona",
    label: "角色人设卡",
    eyebrow: "PERSONA",
    icon: UserRound,
  },
  {
    id: "media_ezviz",
    label: "萤石与音视频",
    eyebrow: "MEDIA · EZVIZ",
    icon: Video,
  },
  {
    id: "plugins_mcp",
    label: "插件与 MCP",
    eyebrow: "PLUGINS · MCP",
    icon: Puzzle,
  },
  {
    id: "memory",
    label: "长期记忆",
    eyebrow: "MEMORY",
    icon: Database,
  },
];

export interface SettingsModalProps {
  open: boolean;
  onClose: () => void;
}

export function SettingsModal({
  open,
  onClose,
}: SettingsModalProps) {
  const [activeTab, setActiveTab] = useState<SettingsTabId>(
    "display_eco",
  );
  const settings = useSettingsStore((state) => state.settings);
  const loading = useSettingsStore((state) => state.loading);
  const error = useSettingsStore((state) => state.error);
  const clearError = useSettingsStore((state) => state.clearError);
  const loadSettings = useSettingsStore(
    (state) => state.loadSettings,
  );

  useEffect(() => {
    if (!open) {
      return;
    }
    void loadSettings();
  }, [open, loadSettings]);

  useEffect(() => {
    if (!open) {
      return;
    }
    const handleKeyDown = (event: KeyboardEvent): void => {
      if (event.key === "Escape") {
        onClose();
      }
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [open, onClose]);

  if (!open) {
    return null;
  }

  const activeTabDefinition =
    TABS.find((tab) => tab.id === activeTab) ?? TABS[0];

  return (
    <div
      className="settings-modal-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget) {
          onClose();
        }
      }}
    >
      <div
        className="settings-modal"
        role="dialog"
        aria-modal="true"
        aria-labelledby="settings-modal-title"
      >
        <header className="settings-modal-header">
          <div className="flex min-w-0 items-start gap-3">
            <span className="settings-modal-icon">
              <Settings className="h-5 w-5" />
            </span>
            <div className="min-w-0">
              <span className="settings-eyebrow">
                CONTROL DECK · SETTINGS
              </span>
              <h2
                id="settings-modal-title"
                className="settings-title"
              >
                总控设置中心
              </h2>
              <p className="settings-subtitle">
                深海航海风磨砂总控制台 ·{" "}
                {activeTabDefinition.eyebrow}
              </p>
            </div>
          </div>
          <button
            type="button"
            className="settings-close-button"
            onClick={onClose}
            aria-label="关闭总控设置中心"
            title="关闭（ESC）"
          >
            <X className="h-4 w-4" />
          </button>
        </header>

        <div className="settings-modal-body">
          <nav
            className="settings-tab-nav"
            role="tablist"
            aria-label="设置分类"
          >
            {TABS.map((tab) => {
              const Icon = tab.icon;
              const active = tab.id === activeTab;
              return (
                <button
                  key={tab.id}
                  type="button"
                  role="tab"
                  id={`settings-tab-${tab.id}`}
                  aria-selected={active}
                  aria-controls={`settings-panel-${tab.id}`}
                  className={`settings-tab-button ${
                    active ? "settings-tab-button-active" : ""
                  }`}
                  onClick={() => setActiveTab(tab.id)}
                >
                  <Icon className="h-4 w-4 shrink-0" />
                  <span className="min-w-0">
                    <span className="block truncate">
                      {tab.label}
                    </span>
                    <span className="settings-tab-eyebrow">
                      {tab.eyebrow}
                    </span>
                  </span>
                </button>
              );
            })}
            <div
              className="settings-tab-spacer"
              aria-hidden="true"
            />
            <p className="settings-tab-footnote">
              T08-A/B · 6 个标签页已全部接入
            </p>
          </nav>

          <div
            className="settings-content"
            id={`settings-panel-${activeTab}`}
            role="tabpanel"
            aria-labelledby={`settings-tab-${activeTab}`}
            tabIndex={0}
          >
            {error ? (
              <div
                className="settings-alert settings-alert-error mb-3"
                role="alert"
              >
                <span className="min-w-0 flex-1 break-words">
                  配置读取失败：{error}
                </span>
                <button
                  type="button"
                  className="settings-link-button"
                  onClick={clearError}
                >
                  忽略
                </button>
              </div>
            ) : null}

            {loading && settings === null ? (
              <div className="settings-placeholder">
                <Loader2 className="h-5 w-5 animate-spin text-gold" />
                <p className="settings-placeholder-title">
                  正在读取总控配置…
                </p>
              </div>
            ) : activeTab === "display_eco" ? (
              <DisplayEcoTab />
            ) : activeTab === "llm" ? (
              <LlmTab />
            ) : activeTab === "persona" ? (
              <PersonaTab />
            ) : activeTab === "media_ezviz" ? (
              <MediaEzvizTab />
            ) : activeTab === "plugins_mcp" ? (
              <PluginsMcpTab />
            ) : activeTab === "memory" ? (
              <MemoryTab />
            ) : null}
          </div>
        </div>
      </div>
    </div>
  );
}

export default SettingsModal;
