/**
 * Unified renderer abstraction for the 3D VRM room and the Live2D engine.
 *
 * The contract mirrors docs/04_FRONTEND_3D_L2D_ECO.md §1. Two optional
 * callbacks are added so that a renderer can report asset loading progress to
 * the stage loading bar and notify the UI about clicked room easter eggs.
 */

import type {
  ActionType,
  AvatarBindingConfig,
  IdleTarget,
  MoodType,
  RenderMode,
} from "../types/protocol";

export type {
  ActionType,
  AvatarBindingConfig,
  IdleTarget,
  MoodType,
  RenderMode,
};

/** Semantic avatar state forwarded from the chat store. */
export interface AvatarRenderState {
  mood?: MoodType;
  action?: ActionType;
  speaking?: boolean;
  idleTarget?: IdleTarget;
}

export type Live2dAccessoryName =
  | "黑框眼镜"
  | "单片眼镜"
  | "尾巴开关"
  | "裙子切换"
  | "胸口衣服"
  | "脱鞋"
  | "钢盆";

export type Live2dBodySize =
  | "默认体型"
  | "体型1"
  | "体型2";

export type Live2dMotionPreset =
  | "wave"
  | "finger"
  | "grass"
  | "detach"
  | "idle";

export interface Live2dWardrobeState {
  accessories: string[];
  bodySize: Live2dBodySize;
  emotionExpression: string | null;
}

export interface AvatarRendererCallbacks {
  /** Asset-load progress in the range 0..100. */
  onLoadProgress?: (pct: number) => void;
  /**
   * Called after a room easter egg was handled by the renderer.
   * Known targets: whale_plush, bedside_lamp, porthole, constellation,
   * bookshelf, tea_pot.
   */
  onInteract?: (target: string) => void;
  /**
   * Called when the configured VRM avatar is missing or fails to load.
   * The room stays alive; the stage can show a gentle hint instead of
   * switching to the static error fallback.
   */
  onAvatarUnavailable?: (reason: string) => void;
}

export interface AvatarMountOptions extends AvatarRendererCallbacks {
  modelUrl: string | null;
  roomOrBgUrl: string | null;
  targetFps: number;
  avatarBinding: AvatarBindingConfig;
  /** Asset-list paths (relative to the assets root), scanned by the backend. */
  live2dExpressions?: readonly string[];
  /** Asset-list paths (relative to the assets root), scanned by the backend. */
  live2dMotions?: readonly string[];
}

export interface IAvatarRenderer extends AvatarRendererCallbacks {
  readonly mode: "live2d";

  /** Initialize the canvas and load the model plus room/background. */
  mount(container: HTMLElement, options: AvatarMountOptions): Promise<void>;

  /** Hot-update the render frame rate (for example 30fps / 60fps). */
  setTargetFps(fps: number): void;

  /** Apply a unified semantic state coming from the backend. */
  applyState(state: AvatarRenderState): void;

  /** Feed the real-time audio amplitude (0.0..1.0) for lip sync. */
  setLipSyncLevel(level: number): void;

  /**
   * Eco core: truly stop the requestAnimationFrame loop and physics updates,
   * then return the last rendered frame as a DataURL.
   */
  pauseForEco(): string | null;

  /** Eco core: resume the render loop. */
  resumeFromEco(): void;

  /** Respond to a container resize. */
  resize(width: number, height: number): void;

  /** Hard requirement: release WebGL context, geometry, texture and listeners. */
  dispose(): void;

  /** Toggle a persistent Live2D accessory expression. */
  setAccessory?(name: Live2dAccessoryName, enabled: boolean): void;

  /** Select the mutually-exclusive Live2D body size expression. */
  setBodySize?(size: Live2dBodySize): void;

  /** Apply a temporary expression from the wardrobe panel; null resets it. */
  applyEmotionExpression?(name: string | null): void;

  /** Reset the temporary expression and resume the AI mood expression. */
  resetEmotionExpression?(): void;

  /** Play one of the native motion presets. */
  playMotionPreset?(preset: Live2dMotionPreset): void;

  /** Apply/remove the persistent LeanInput overlay (front-forward). */
  setLean?(active: boolean): void;

  /** Current wardrobe state for keeping the popover UI in sync. */
  getWardrobeState?(): Live2dWardrobeState;
}

/**
 * Fallback binding contract matching data/character_cards/deepseek_maid.yaml.
 * T06-B can replace this with the live persona binding from the backend.
 */
export const DEFAULT_AVATAR_BINDING: AvatarBindingConfig = {
  mood_map: {
    normal: { vrm_blendshape: "neutral", live2d_expression: "exp_normal" },
    happy: { vrm_blendshape: "happy", live2d_expression: "exp_happy" },
    thinking: { vrm_blendshape: "relaxed", live2d_expression: "exp_thinking" },
    worried: { vrm_blendshape: "sad", live2d_expression: "exp_worried" },
    pout: { vrm_blendshape: "angry", live2d_expression: "exp_pout" },
    sleepy: { vrm_blendshape: "blink", live2d_expression: "exp_sleepy" },
  },
  action_map: {
    none: { vrm_animation: "idle_breath", live2d_motion_group: "Idle" },
    bow: { vrm_animation: "maid_bow", live2d_motion_group: "Greet" },
    wave: { vrm_animation: "hand_wave", live2d_motion_group: "Wave" },
    note: { vrm_animation: "read_notebook", live2d_motion_group: "Think" },
    remind: { vrm_animation: "care_remind", live2d_motion_group: "Remind" },
    sit: { vrm_animation: "sit_table", live2d_motion_group: "Sit" },
  },
};
