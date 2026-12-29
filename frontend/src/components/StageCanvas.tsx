import { useEffect, useRef, useState } from "react";

import { EcoController } from "../engine/EcoController";
import { DynamicBackgroundLayer } from "../engine/live2d/DynamicBackgroundLayer";
import {
  DEFAULT_AVATAR_BINDING,
  type IAvatarRenderer,
} from "../engine/IAvatarRenderer";
import { useAppStore } from "../store/useAppStore";
import { useChatStore } from "../store/useChatStore";
import { useSettingsStore } from "../store/useSettingsStore";
import { apiClient } from "../services/apiClient";
import type {
  AssetsListResponse,
  EcoReason,
} from "../types/protocol";
import { wsClient } from "../services/wsClient";

type StagePhase =
  | "idle"
  | "loading"
  | "ready"
  | "error"
  | "live2d"
  | "minimal";

interface InteractionNotice {
  id: number;
  target: string;
  text: string;
}

const DEFAULT_CONCEPT_URL = "/assets-static/live2d/room_concept.png";
const DEFAULT_VRM_FILE = "deepseek_maid.vrm";
const DEFAULT_ROOM_GLB_NAME = "room.glb";

const ECO_REASON_LABELS: Record<EcoReason, string> = {
  tab_hidden: "切页休眠",
  idle_timeout: "无操作休眠",
  user_away: "离座休眠",
  manual: "手动节能",
};

const AVATAR_INTERACT_LINES = [
  "哼、哼！才不是特意站在这儿等主人点呢……只是刚好顺路而已啦。",
  "呀！主人戳到鲸鱼娘的尾巴啦？——才、才没有高兴呢！",
  "唔……又摸头。既然主人这么想靠近，那就勉为其难陪你一会儿吧。",
  "什么嘛，突然戳过来……不过、被你选中，倒也不算讨厌。",
];

/**
 * Resolve a settings asset value into the public /assets-static URL.
 * Accepts absolute URLs, `assets-static/...`, category-prefixed paths and
 * plain filenames (the backend stores plain names in display_eco).
 */
function resolveAssetUrl(
  value: string | null | undefined,
  category: "vrm" | "room" | "live2d",
): string | null {
  if (!value) {
    return null;
  }
  const trimmed = value.trim();
  if (!trimmed) {
    return null;
  }
  if (/^(https?:)?\/\//.test(trimmed) || trimmed.startsWith("/")) {
    return trimmed;
  }
  if (trimmed.startsWith("assets-static/")) {
    return `/${trimmed}`;
  }
  if (trimmed.startsWith(`${category}/`)) {
    return `/assets-static/${trimmed}`;
  }
  return `/assets-static/${category}/${trimmed}`;
}

/**
 * Pick `room.glb` from the asset listing. A room-category asset wins; the
 * Sketchfab export may also live under `vrm/`, so that list is checked next.
 */
function findRoomGlbUrl(assets: AssetsListResponse): string | null {
  const matchesName = (path: string) =>
    path.split("/").pop()?.toLowerCase() === DEFAULT_ROOM_GLB_NAME;
  const items = Array.isArray(assets.items) ? assets.items : [];
  const preferredItems = [
    ...items.filter(
      (item) => item.category === "room" && matchesName(item.path),
    ),
    ...items.filter(
      (item) => item.category === "vrm" && matchesName(item.path),
    ),
  ];
  for (const item of preferredItems) {
    if (item.url) {
      return item.url;
    }
    return `/assets-static/${item.path}`;
  }

  const roomFiles = [...(assets.room ?? []), ...(assets.vrm ?? [])];
  for (const path of roomFiles) {
    if (matchesName(path)) {
      return `/assets-static/${path}`;
    }
  }
  return null;
}

/**
 * Pick the Live2D settings file discovered from `/api/assets/list`. The
 * bundled `DeepSeek免费公皮` pack is preferred, then any model whose filename
 * contains `大肥鱼`, and finally the first `.model3.json` found.
 */
function findLive2dModelUrl(
  assets: AssetsListResponse,
): string | null {
  const items = Array.isArray(assets.items) ? assets.items : [];
  const candidates = items.filter(
    (item) =>
      item.category === "live2d" &&
      item.path.toLowerCase().endsWith(".model3.json"),
  );
  const preferred =
    candidates.find((item) =>
      item.path.includes("DeepSeek免费公皮"),
    ) ??
    candidates.find((item) =>
      item.path.toLowerCase().includes("大肥鱼.model3.json"),
    ) ??
    candidates[0];
  if (preferred) {
    return preferred.url || `/assets-static/${preferred.path}`;
  }

  const paths = Array.isArray(assets.live2d)
    ? assets.live2d
    : [];
  const path = paths.find((value) =>
    value.toLowerCase().endsWith(".model3.json"),
  );
  return path ? `/assets-static/${path}` : null;
}

/**
 * When display_eco.active_room_glb is empty, probe the asset API for the
 * bundled room.glb. Any failure keeps the procedural nautical room fallback.
 */
async function discoverRoomGlbUrl(): Promise<string | null> {
  try {
    const assets = await apiClient.getAssetsList();
    return findRoomGlbUrl(assets);
  } catch (error) {
    console.warn(
      "[StageCanvas] 自动探测 room.glb 失败，继续使用程序化航海小屋",
      error,
    );
    return null;
  }
}

function describeInteraction(target: string): string {
  switch (target) {
    case "whale_plush":
      return "噗噜——鲸鱼抱枕被我弹了一下，咕噜咕噜～";
    case "bedside_lamp":
      return "床头灯咔哒一声，暖光状态已经切换啦。";
    case "porthole": {
      const time = new Date().toLocaleTimeString("zh-CN", {
        hour: "2-digit",
        minute: "2-digit",
      });
      return `舷窗外云海微亮，现在是 ${time}，海风正好。`;
    }
    case "constellation":
      return "星图鲸鱼闪着金色微光，服务器的一切都安稳。";
    case "bookshelf":
      return "边柜上的精装书在等你翻开——长期记忆库随时可查。";
    case "tea_pot":
      return "茶壶咕嘟咕嘟冒着热气，主人要喝一杯吗？";
    case "avatar": {
      const index = Math.floor(Math.random() * AVATAR_INTERACT_LINES.length);
      return AVATAR_INTERACT_LINES[index] ?? "哼……才不是想被主人点呢。";
    }
    default:
      return "屋子里传来一声轻轻的航海小彩蛋。";
  }
}

function StageLoadingBar({
  progress,
  variant = "vrm",
}: {
  progress: number;
  variant?: "vrm" | "live2d";
}) {
  const percent = Math.max(0, Math.min(100, Math.round(progress)));
  const ready = percent >= 100;
  const live2d = variant === "live2d";
  return (
    <div
      className="stage-loading"
      role="status"
      aria-live="polite"
      aria-label={
        live2d
          ? "正在加载 Live2D 鲸鱼娘"
          : "正在加载航海小屋场景"
      }
    >
      <div className="stage-loading-card">
        <div className="stage-loading-eyebrow">
          <span className="stage-loading-chevron" aria-hidden="true">
            ✦
          </span>
          {live2d ? "LIVE2D · CUBISM 4/5" : "COMPASS ROOM"}
        </div>
        <p className="stage-loading-title">
          {live2d
            ? ready
              ? "大肥鱼已就位"
              : "正在唤醒大肥鱼…"
            : ready
              ? "航海小屋已点亮"
              : "正在布置航海小屋…"}
        </p>
        <div
          className="stage-loading-track"
          role="progressbar"
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
        >
          <div
            className="stage-loading-fill"
            style={{ width: `${percent}%` }}
          />
        </div>
        <div className="stage-loading-meta">
          <span>
            {live2d
              ? "鲸鱼娘 · 呼吸 · 眨眼 · 口型"
              : "蓝鲸 · 木屋 · 昼夜光影"}
          </span>
          <span className="stage-loading-percent">{percent}%</span>
        </div>
      </div>
    </div>
  );
}

function StageModeHint() {
  return (
    <div className="stage-mode-hint" role="status">
      <span className="stage-mode-eyebrow">
        MINIMAL · STATIC
      </span>
      <p className="stage-mode-title">极简对话模式</p>
      <p className="stage-mode-text">
        已关闭 3D / Live2D 渲染，仅保留静态背景与对话界面。
      </p>
    </div>
  );
}

/**
 * Full-screen stage container.
 *
 * - `vrm`: dynamic-imports VrmRoomRenderer.
 * - `live2d`: isolated DynamicBackgroundLayer (DOM/CSS + 2D canvas only) plus
 *   a reserved transparent z-index 10 slot for the Live2D PixiJS canvas.
 *   VRM/GLB assets are never imported or requested in this mode.
 * - `minimal`: static concept image, no WebGL engine at all.
 *
 * The old renderer is disposed and its DOM is cleared before a new renderer is
 * mounted. Chat history and the WebSocket connection live outside this component
 * and are therefore untouched by renderer switches.
 */
export default function StageCanvas() {
  const renderMode = useAppStore((state) => state.renderMode);
  const activeVrmFile = useSettingsStore(
    (state) => {
      if (!state.settings) {
        return DEFAULT_VRM_FILE;
      }
      return state.settings.display_eco.active_vrm_file ?? null;
    },
  );
  const activeRoomGlb = useSettingsStore(
    (state) => state.settings?.display_eco.active_room_glb ?? null,
  );
  const backgroundDay = useSettingsStore(
    (state) => state.settings?.display_eco.live2d_bg_day ?? null,
  );
  const backgroundNight = useSettingsStore(
    (state) => state.settings?.display_eco.live2d_bg_night ?? null,
  );
  const bgType = useSettingsStore(
    (state) =>
      state.settings?.display_eco.live2d_bg_type ?? "image_fx",
  );
  const bgVideoDay = useSettingsStore(
    (state) => state.settings?.display_eco.live2d_bg_video_day ?? null,
  );
  const bgVideoNight = useSettingsStore(
    (state) => state.settings?.display_eco.live2d_bg_video_night ?? null,
  );
  const bgFxEnabled = useSettingsStore(
    (state) => state.settings?.display_eco.live2d_bg_fx_enabled ?? true,
  );
  const bgParallax = useSettingsStore(
    (state) => state.settings?.display_eco.live2d_bg_parallax ?? true,
  );
  const targetFps = useSettingsStore(
    (state) => state.settings?.display_eco.target_fps ?? 30,
  );
  const ecoAutoEnabled = useSettingsStore(
    (state) => state.settings?.display_eco.eco_auto_enabled ?? true,
  );
  const ecoHiddenDelaySec = useSettingsStore(
    (state) => state.settings?.display_eco.eco_hidden_delay_sec ?? 5,
  );
  const ecoIdleTimeoutMin = useSettingsStore(
    (state) => state.settings?.display_eco.eco_idle_timeout_min ?? 5,
  );
  const ecoMode = useAppStore((state) => state.ecoMode);
  const ecoReason = useAppStore((state) => state.ecoReason);
  const ecoStaticFrame = useAppStore((state) => state.ecoStaticFrame);
  const exitEco = useAppStore((state) => state.exitEco);
  const idleTarget = useChatStore((state) => state.idleTarget);

  const modelUrl = resolveAssetUrl(activeVrmFile, "vrm");
  const roomGlbUrl = resolveAssetUrl(activeRoomGlb, "room");
  const conceptUrl =
    resolveAssetUrl(backgroundDay, "live2d") ?? DEFAULT_CONCEPT_URL;
  const nightUrl = resolveAssetUrl(backgroundNight, "live2d");
  const videoDayUrl = resolveAssetUrl(bgVideoDay, "live2d");
  const videoNightUrl = resolveAssetUrl(bgVideoNight, "live2d");

  const containerRef = useRef<HTMLDivElement | null>(null);
  const rendererRef = useRef<IAvatarRenderer | null>(null);
  const ecoControllerRef = useRef<EcoController | null>(null);
  const targetFpsRef = useRef(targetFps);
  targetFpsRef.current = targetFps;

  const progressTimerRef = useRef<number | null>(null);
  const interactionTimerRef = useRef<number | null>(null);

  const [phase, setPhase] = useState<StagePhase>("idle");
  const [progress, setProgress] = useState<number | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [interaction, setInteraction] = useState<InteractionNotice | null>(
    null,
  );
  const [avatarNotice, setAvatarNotice] = useState<string | null>(null);

  // Own the four-source eco controller. React StrictMode runs setup/cleanup
  // twice in development; dispose() removes all listeners and timers so a
  // second mount never leaves duplicate registrations behind.
  useEffect(() => {
    const controller = new EcoController({
      getConfig: () => useSettingsStore.getState().settings?.display_eco,
      isStreaming: () => useChatStore.getState().streaming !== null,
      isAudioPlaying: () => useChatStore.getState().audioPlaying,
      sendEcoState: (payload) =>
        wsClient.send("client.eco_state", payload),
      onTransition: (transition) => {
        const store = useAppStore.getState();
        if (transition.to === "eco_sleep") {
          let frame: string | null = null;
          try {
            frame = rendererRef.current?.pauseForEco() ?? null;
          } catch (error) {
            console.warn("[StageCanvas] pauseForEco failed", error);
          }
          store.applyEcoState(
            "eco_sleep",
            transition.reason,
            frame,
          );
          return;
        }
        rendererRef.current?.resumeFromEco();
        store.applyEcoState("active", null, null);
      },
    });
    ecoControllerRef.current = controller;
    useAppStore.getState().attachEcoController(controller);

    return () => {
      useAppStore.getState().detachEcoController(controller);
      ecoControllerRef.current = null;
      controller.dispose();
    };
  }, []);

  // Settings can be loaded or edited after the controller starts. Recalculate
  // hidden/idle timers without extending the original idle deadline.
  useEffect(() => {
    ecoControllerRef.current?.refresh();
  }, [ecoAutoEnabled, ecoHiddenDelaySec, ecoIdleTimeoutMin]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) {
      return;
    }

    let cancelled = false;
    let unsubscribeChat: (() => void) | null = null;

    // Hard lifecycle constraint: dispose the active renderer and clear DOM
    // before mounting a new mode.
    const previousRenderer = rendererRef.current;
    rendererRef.current = null;
    previousRenderer?.dispose();
    container.replaceChildren();

    if (progressTimerRef.current !== null) {
      window.clearTimeout(progressTimerRef.current);
      progressTimerRef.current = null;
    }
    if (interactionTimerRef.current !== null) {
      window.clearTimeout(interactionTimerRef.current);
      interactionTimerRef.current = null;
    }
    setInteraction(null);
    setErrorMessage(null);
    setProgress(null);
    setAvatarNotice(null);

    const cleanup = () => {
      cancelled = true;
      unsubscribeChat?.();
      unsubscribeChat = null;
      if (progressTimerRef.current !== null) {
        window.clearTimeout(progressTimerRef.current);
        progressTimerRef.current = null;
      }
      if (interactionTimerRef.current !== null) {
        window.clearTimeout(interactionTimerRef.current);
        interactionTimerRef.current = null;
      }
      rendererRef.current?.dispose();
      rendererRef.current = null;
      container.replaceChildren();
    };

    const showInteraction = (target: string) => {
      setInteraction({
        id: Date.now(),
        target,
        text: describeInteraction(target),
      });
      if (interactionTimerRef.current !== null) {
        window.clearTimeout(interactionTimerRef.current);
      }
      interactionTimerRef.current = window.setTimeout(() => {
        interactionTimerRef.current = null;
        setInteraction(null);
      }, 3_600);
    };

    if (renderMode === "live2d") {
      setPhase("loading");
      setProgress(0);

      const setupLive2d = async () => {
        let renderer: IAvatarRenderer | null = null;
        try {
          if (
            typeof window.Live2DCubismCore === "undefined"
          ) {
            throw new Error(
              "Live2D Cubism Core 未加载：请确认 frontend/public/libs/live2dcubismcore.min.js 已就位并刷新页面。",
            );
          }

          const assets = await apiClient.getAssetsList();
          if (cancelled) {
            return;
          }
          const live2dModelUrl = findLive2dModelUrl(assets);
          if (!live2dModelUrl) {
            throw new Error(
              "未发现可用的 Live2D 模型：请将包含 .model3.json 的模型文件夹放入 data/assets/live2d/。",
            );
          }

          const module = await import(
            "../engine/live2d/Live2dRenderer"
          );
          if (cancelled) {
            return;
          }

          const live2dRenderer = new module.Live2dRenderer();
          renderer = live2dRenderer;
          await live2dRenderer.mount(container, {
            modelUrl: live2dModelUrl,
            roomOrBgUrl: null,
            targetFps: targetFpsRef.current,
            avatarBinding: DEFAULT_AVATAR_BINDING,
            onLoadProgress: (pct) => {
              if (!cancelled) {
                setProgress(
                  Math.max(0, Math.min(100, Math.round(pct))),
                );
              }
            },
            onInteract: (target) => {
              if (!cancelled) {
                showInteraction(target);
              }
            },
          });

          if (cancelled) {
            live2dRenderer.dispose();
            return;
          }

          rendererRef.current = live2dRenderer;
          live2dRenderer.setTargetFps(targetFpsRef.current);
          if (
            useAppStore.getState().ecoMode === "eco_sleep"
          ) {
            let frame: string | null = null;
            try {
              frame = live2dRenderer.pauseForEco();
            } catch (error) {
              console.warn(
                "[StageCanvas] pauseForEco failed",
                error,
              );
            }
            useAppStore
              .getState()
              .applyEcoState(
                "eco_sleep",
                useAppStore.getState().ecoReason ?? "manual",
                frame,
              );
          }

          // Forward the current semantic state and keep forwarding changes.
          const chat = useChatStore.getState();
          live2dRenderer.applyState({
            mood: chat.mood,
            action: chat.action,
            speaking: chat.speaking,
            idleTarget: chat.idleTarget,
          });
          live2dRenderer.setLipSyncLevel(chat.lipSyncLevel);

          unsubscribeChat = useChatStore.subscribe(
            (state, previousState) => {
              if (
                state.mood !== previousState.mood ||
                state.action !== previousState.action ||
                state.speaking !== previousState.speaking ||
                state.idleTarget !== previousState.idleTarget
              ) {
                rendererRef.current?.applyState({
                  mood: state.mood,
                  action: state.action,
                  speaking: state.speaking,
                  idleTarget: state.idleTarget,
                });
              }
              if (
                state.lipSyncLevel !==
                previousState.lipSyncLevel
              ) {
                rendererRef.current?.setLipSyncLevel(
                  state.lipSyncLevel,
                );
              }
            },
          );

          setPhase("ready");
          setProgress(100);
          progressTimerRef.current = window.setTimeout(() => {
            progressTimerRef.current = null;
            if (!cancelled) {
              setProgress(null);
            }
          }, 700);
        } catch (error) {
          renderer?.dispose();
          if (rendererRef.current === renderer) {
            rendererRef.current = null;
          }
          if (!cancelled) {
            console.error(
              "[StageCanvas] Live2D 加载失败",
              error,
            );
            setPhase("error");
            setProgress(null);
            setErrorMessage(
              error instanceof Error
                ? error.message
                : "Live2D 初始化失败，动态航海小屋背景仍可正常使用。",
            );
          }
        }
      };

      void setupLive2d();
      return cleanup;
    }
    if (renderMode === "minimal") {
      setPhase("minimal");
      return cleanup;
    }

    setPhase("loading");
    setProgress(0);

    const setup = async () => {
      let renderer: IAvatarRenderer | null = null;
      try {
        const resolvedRoomGlbUrl =
          roomGlbUrl ?? (await discoverRoomGlbUrl());
        if (cancelled) {
          return;
        }

        const module = await import("../engine/vrm/VrmRoomRenderer");
        if (cancelled) {
          return;
        }

        renderer = new module.VrmRoomRenderer();
        await renderer.mount(container, {
          modelUrl,
          roomOrBgUrl: resolvedRoomGlbUrl,
          targetFps: targetFpsRef.current,
          avatarBinding: DEFAULT_AVATAR_BINDING,
          onLoadProgress: (pct) => {
            if (!cancelled) {
              setProgress(Math.max(0, Math.min(100, Math.round(pct))));
            }
          },
          onInteract: (target) => {
            if (!cancelled) {
              showInteraction(target);
            }
          },
          onAvatarUnavailable: (reason) => {
            if (!cancelled) {
              setAvatarNotice(reason);
            }
          },
        });

        if (cancelled) {
          renderer.dispose();
          return;
        }

        rendererRef.current = renderer;
        renderer.setTargetFps(targetFpsRef.current);
        if (useAppStore.getState().ecoMode === "eco_sleep") {
          let frame: string | null = null;
          try {
            frame = renderer.pauseForEco();
          } catch (error) {
            console.warn("[StageCanvas] pauseForEco failed", error);
          }
          useAppStore
            .getState()
            .applyEcoState(
              "eco_sleep",
              useAppStore.getState().ecoReason ?? "manual",
              frame,
            );
        }

        // Forward the current semantic state and keep forwarding changes.
        const chat = useChatStore.getState();
        renderer.applyState({
          mood: chat.mood,
          action: chat.action,
          speaking: chat.speaking,
          idleTarget: chat.idleTarget,
        });
        renderer.setLipSyncLevel(chat.lipSyncLevel);

        unsubscribeChat = useChatStore.subscribe((state, previousState) => {
          if (
            state.mood !== previousState.mood ||
            state.action !== previousState.action ||
            state.speaking !== previousState.speaking ||
            state.idleTarget !== previousState.idleTarget
          ) {
            rendererRef.current?.applyState({
              mood: state.mood,
              action: state.action,
              speaking: state.speaking,
              idleTarget: state.idleTarget,
            });
          }
          if (state.lipSyncLevel !== previousState.lipSyncLevel) {
            rendererRef.current?.setLipSyncLevel(state.lipSyncLevel);
          }
        });

        setPhase("ready");
        setProgress(100);
        progressTimerRef.current = window.setTimeout(() => {
          progressTimerRef.current = null;
          if (!cancelled) {
            setProgress(null);
          }
        }, 700);
      } catch (error) {
        renderer?.dispose();
        if (!cancelled) {
          console.error("[StageCanvas] 3D 航海小屋加载失败", error);
          setPhase("error");
          setProgress(null);
          setErrorMessage(
            error instanceof Error
              ? error.message
              : "3D 场景初始化失败，已切换为静态概念图。",
          );
        }
      }
    };

    void setup();
    return cleanup;
  }, [renderMode, modelUrl, roomGlbUrl]);

  useEffect(() => {
    rendererRef.current?.setTargetFps(targetFps);
  }, [targetFps]);

  useEffect(() => {
    const container = containerRef.current;
    if (!container) {
      return;
    }
    const observer = new ResizeObserver((entries) => {
      const entry = entries[0];
      if (!entry) {
        return;
      }
      rendererRef.current?.resize(entry.contentRect.width, entry.contentRect.height);
    });
    observer.observe(container);
    return () => {
      observer.disconnect();
    };
  }, []);

  return (
    <div className="stage-slot" data-render-mode={renderMode}>
      {renderMode === "live2d" ? (
        <DynamicBackgroundLayer
          dayUrl={conceptUrl}
          nightUrl={nightUrl}
          videoDayUrl={videoDayUrl}
          videoNightUrl={videoNightUrl}
          bgType={bgType}
          fxEnabled={bgFxEnabled}
          parallaxEnabled={bgParallax}
          idleTarget={idleTarget}
          ecoMode={ecoMode}
        />
      ) : (
        <>
          <img
            className="stage-image"
            src={conceptUrl}
            alt=""
            aria-hidden="true"
            draggable={false}
          />
          <div className="stage-vignette" aria-hidden="true" />
          <div className="stage-glow" aria-hidden="true" />
        </>
      )}
      <div ref={containerRef} className="stage-canvas-host" />

      {(renderMode === "vrm" || renderMode === "live2d") &&
      progress !== null &&
      phase !== "error" ? (
        <StageLoadingBar
          progress={progress}
          variant={renderMode === "live2d" ? "live2d" : "vrm"}
        />
      ) : null}

      {renderMode === "minimal" ? <StageModeHint /> : null}

      {renderMode === "vrm" && phase === "error" ? (
        <div className="stage-fallback-card" role="alert">
          <span className="stage-mode-eyebrow">3D STAGE</span>
          <p className="stage-mode-title">航海小屋暂时未能点亮</p>
          <p className="stage-mode-text">
            已切换为静态概念图，聊天与语音不受影响。
            {errorMessage ? `（${errorMessage}）` : ""}
          </p>
        </div>
      ) : null}

      {renderMode === "live2d" && phase === "error" ? (
        <div className="stage-fallback-card" role="alert">
          <span className="stage-mode-eyebrow">
            LIVE2D · STANDBY
          </span>
          <p className="stage-mode-title">
            大肥鱼暂时没能睁开眼
          </p>
          <p className="stage-mode-text">
            动态航海小屋背景仍可正常使用，聊天与语音不受影响。
            {errorMessage ? `（${errorMessage}）` : ""}
          </p>
        </div>
      ) : null}

      {(renderMode === "vrm" || renderMode === "live2d") &&
      interaction ? (
        <div
          className="stage-interact-bubble"
          role="status"
          aria-live="polite"
          key={interaction.id}
        >
          <span className="stage-interact-mark" aria-hidden="true">
            ✦
          </span>
          <span className="stage-interact-text">{interaction.text}</span>
        </div>
      ) : null}

      {renderMode === "vrm" && phase !== "error" && avatarNotice && !interaction ? (
        <div
          className="stage-fallback-card"
          role="status"
          aria-live="polite"
        >
          <span className="stage-mode-eyebrow">VRM · STANDBY</span>
          <p className="stage-mode-title">鲸鱼娘的模型还没到位</p>
          <p className="stage-mode-text">
            {avatarNotice}
            航海小屋仍然可以正常参观；把 .vrm 放进挂载目录并在设置页选中后刷新即可。
          </p>
        </div>
      ) : null}

      {ecoMode === "eco_sleep" ? (
        <div
          className="eco-overlay"
          role="button"
          tabIndex={0}
          aria-label="深海节能休眠中，点击任意处唤醒鲸鱼娘"
          onClick={() => exitEco("manual")}
          onKeyDown={(event) => {
            if (event.key === "Enter" || event.key === " ") {
              event.preventDefault();
              exitEco("manual");
            }
          }}
        >
          <img
            className="eco-static-frame"
            src={ecoStaticFrame ?? DEFAULT_CONCEPT_URL}
            alt=""
            aria-hidden="true"
            draggable={false}
          />
          <div className="eco-sleep-scrim" aria-hidden="true" />
          <div className="eco-card">
            <span className="eco-sleep-eyebrow">
              ECO SLEEP
            </span>
            <h2 className="eco-sleep-title">深海节能小憩中</h2>
            <p className="eco-sleep-text">
              渲染已暂停 (0 FPS) · 点击或喊一声「大肥鱼」唤醒
            </p>
            <span className="eco-sleep-reason">
              {ecoReason
                ? ECO_REASON_LABELS[ecoReason]
                : "节能休眠"}
            </span>
          </div>
        </div>
      ) : null}
    </div>
  );
}
