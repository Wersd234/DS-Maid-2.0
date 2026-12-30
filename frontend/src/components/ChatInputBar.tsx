import { useEffect, useRef, useState } from "react";
import type { KeyboardEvent } from "react";
import type { LucideIcon } from "lucide-react";
import {
  CalendarDays,
  History,
  Moon,
  Send,
  Server,
  Square,
  Volume2,
  VolumeX,
} from "lucide-react";

import { useAppStore } from "../store/useAppStore";
import { useChatStore } from "../store/useChatStore";

interface QuickCommand {
  label: string;
  icon: LucideIcon;
  title: string;
  run: () => void;
}

export function ChatInputBar() {
  const sendMessage = useChatStore((state) => state.sendMessage);
  const isGenerating = useChatStore((state) => state.isGenerating);
  const streaming = useChatStore((state) => state.streaming);
  const toolProgress = useChatStore((state) => state.toolProgress);
  const cancelGeneration = useChatStore(
    (state) => state.cancelGeneration,
  );
  const ttsMuted = useChatStore((state) => state.ttsMuted);
  const toggleTtsMuted = useChatStore((state) => state.toggleTtsMuted);
  const interruptTts = useChatStore((state) => state.interruptTts);
  const speaking = useChatStore((state) => state.speaking);
  const audioPlaying = useChatStore((state) => state.audioPlaying);
  const historyOpen = useChatStore((state) => state.historyOpen);
  const toggleHistory = useChatStore((state) => state.toggleHistory);
  const setDnd = useAppStore((state) => state.setDnd);

  const [text, setText] = useState("");
  const textareaRef = useRef<HTMLTextAreaElement | null>(null);

  useEffect(() => {
    const element = textareaRef.current;
    if (!element) {
      return;
    }
    element.style.height = "auto";
    const nextHeight = Math.min(element.scrollHeight, 132);
    element.style.height = `${nextHeight}px`;
  }, [text]);

  const showStop =
    isGenerating ||
    streaming !== null ||
    toolProgress.some((item) => item.status === "running");

  const handleSubmit = (): void => {
    if (showStop) {
      return;
    }
    const trimmed = text.trim();
    if (!trimmed) {
      return;
    }
    setText("");
    void sendMessage(trimmed);
    textareaRef.current?.focus();
  };

  const handleStop = (): void => {
    cancelGeneration();
  };

  const handleKeyDown = (
    event: KeyboardEvent<HTMLTextAreaElement>,
  ): void => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      handleSubmit();
    }
  };

  const quickCommands: QuickCommand[] = [
    {
      label: "今日日程",
      icon: CalendarDays,
      title: "询问今天的日程安排",
      run: () => {
        void sendMessage("今天有什么日程安排？");
      },
    },
    {
      label: "服务器体检",
      icon: Server,
      title: "让管家检查服务器与容器状态",
      run: () => {
        void sendMessage("帮我做一次服务器体检。");
      },
    },
    {
      label: "勿扰 2 小时",
      icon: Moon,
      title: "开启 2 小时勿扰模式",
      run: () => {
        void setDnd(120);
      },
    },
  ];

  const canInterrupt = speaking || audioPlaying;

  return (
    <div className="chat-bar-wrapper">
      <div className="chat-bar glass-panel">
        <div
          className="chat-chips"
          aria-label="快捷指令"
          role="group"
        >
          {quickCommands.map((command) => {
            const Icon = command.icon;
            return (
              <button
                key={command.label}
                type="button"
                className="chip-button"
                onClick={command.run}
                title={command.title}
              >
                <Icon className="h-3.5 w-3.5 shrink-0" />
                <span className="whitespace-nowrap">{command.label}</span>
              </button>
            );
          })}
        </div>

        <div className="chat-input-row">
          <textarea
            ref={textareaRef}
            className="chat-textarea"
            value={text}
            onChange={(event) => setText(event.target.value)}
            onKeyDown={handleKeyDown}
            placeholder={
              showStop
                ? "正在生成回复，点击停止 ■ 可中断…"
                : "和鲸鱼娘说点什么…（Enter 发送 / Shift+Enter 换行）"
            }
            aria-label="聊天输入框"
            rows={1}
            spellCheck={false}
          />

          <button
            type="button"
            className={`chat-icon-button ${
              ttsMuted ? "chat-icon-button-active" : ""
            }`}
            onClick={toggleTtsMuted}
            aria-pressed={ttsMuted}
            aria-label={ttsMuted ? "恢复 TTS 播报" : "静音 TTS 播报"}
            title={ttsMuted ? "TTS 已静音，点击恢复" : "TTS 静音"}
          >
            {ttsMuted ? (
              <VolumeX className="h-4 w-4" />
            ) : (
              <Volume2 className="h-4 w-4" />
            )}
          </button>

          <button
            type="button"
            className="chat-icon-button chat-icon-button-danger"
            onClick={interruptTts}
            disabled={!canInterrupt}
            aria-label="打断管家语音播报"
            title="打断管家语音播报"
          >
            <Square className="h-3.5 w-3.5 fill-current" />
          </button>

          <button
            type="button"
            className={`chat-icon-button ${
              historyOpen ? "chat-icon-button-active" : ""
            }`}
            onClick={toggleHistory}
            aria-pressed={historyOpen}
            aria-label="展开完整聊天历史"
            title="展开完整聊天历史抽屉"
          >
            <History className="h-4 w-4" />
          </button>

          {showStop ? (
            <button
              type="button"
              className="chat-send-button chat-stop-button"
              onClick={handleStop}
              aria-label="停止生成"
              title="停止生成"
            >
              <Square className="h-3.5 w-3.5 fill-current" />
              <span>停止</span>
            </button>
          ) : (
            <button
              type="button"
              className="chat-send-button"
              onClick={handleSubmit}
              disabled={!text.trim()}
              aria-label="发送消息"
              title="发送消息"
            >
              <Send className="h-4 w-4" />
            </button>
          )}
        </div>
      </div>
    </div>
  );
}
