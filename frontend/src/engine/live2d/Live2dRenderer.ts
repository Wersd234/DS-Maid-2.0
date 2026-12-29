import * as PIXI from "pixi.js";
import {
  Live2DModel,
  MotionPriority,
  type Cubism4InternalModel,
} from "pixi-live2d-display/cubism4";

import type {
  AvatarMountOptions,
  AvatarRenderState,
  IAvatarRenderer,
  Live2dAccessoryName,
  Live2dBodySize,
  Live2dMotionPreset,
  Live2dWardrobeState,
} from "../IAvatarRenderer";
import type {
  ActionType,
  IdleTarget,
  MoodType,
} from "../../types/protocol";
import { ensureCubism4ColorPatch } from "./cubism4ColorPatch";

// The Cubism 4 runtime resolves its ticker through this class. The application
// below uses the same shared ticker, so `app.ticker.stop()` also stops the
// Live2D model's automatic updates during eco sleep.
// pixi-live2d-display ships its declarations against Pixi 6 while this app
// runs Pixi 7. The runtime ticker contract is compatible; bridge only the
// private-member declaration mismatch instead of changing runtime behavior.
Live2DModel.registerTicker(
  PIXI.Ticker as unknown as Parameters<
    typeof Live2DModel.registerTicker
  >[0],
);

const BLINK_INTERVAL_MIN_MS = 2_500;
const BLINK_INTERVAL_MAX_MS = 6_000;
const BLINK_DURATION_MS = 300;
const MAX_DRIVER_DT_MS = 100;
const IDLE_SHIFT_LIMIT = 0.03;
const CLICK_REACTION_MS = 1_100;
const DEFAULT_MOTION_DURATION_SEC = 1.2;
const GRASS_EASTER_EGG_MIN_MS = 25_000;
const GRASS_EASTER_EGG_MAX_MS = 55_000;

const IDLE_SHIFT_TARGETS: Record<Exclude<IdleTarget, null>, number> = {
  window: -0.025,
  table: 0,
  cabinet: 0.025,
  bed: -0.025,
};

const MOOD_EXPRESSION_CANDIDATES: Record<
  MoodType,
  readonly string[]
> = {
  normal: [],
  happy: ["兔牙", "＞＜", "脸红", "爱心眼"],
  thinking: ["加载", "圈圈眼"],
  worried: ["流冷汗", "流泪", "屑屑眼"],
  pout: ["屑屑眼", "黑脸", "＞＜"],
  sleepy: ["圈圈眼", "加载"],
};

const BODY_SIZES: readonly Live2dBodySize[] = [
  "默认体型",
  "体型1",
  "体型2",
];

const ACCESSORY_GLASSES: readonly Live2dAccessoryName[] = [
  "黑框眼镜",
  "单片眼镜",
];

const ACCESSORY_SWITCHES: readonly Live2dAccessoryName[] = [
  "尾巴开关",
  "裙子切换",
  "胸口衣服",
  "脱鞋",
  "钢盆",
];

const ACCESSORY_EXPRESSIONS: readonly string[] = [
  ...ACCESSORY_GLASSES,
  ...ACCESSORY_SWITCHES,
  ...BODY_SIZES,
  "前倾",
];

const MOTION_GROUP_FILES: Readonly<
  Record<string, readonly string[]>
> = {
  Idle: ["IDLE.motion3.json"],
  Wave: ["默认手切举手.motion3.json", "举手切默认手.motion3.json"],
  Finger: [
    "竖手指切出来动画.motion3.json",
    "竖手指切回默认.motion3.json",
  ],
  Grass: [
    "狗尾草切换出来.motion3.json",
    "狗尾草切回默认手.motion3.json",
  ],
  Detach: ["脱捕.motion3.json"],
};

const MOTION_PRESETS: Readonly<
  Record<
    Live2dMotionPreset,
    { group: string; steps: number; lean: boolean }
  >
> = {
  wave: { group: "Wave", steps: 2, lean: false },
  finger: { group: "Finger", steps: 2, lean: false },
  grass: { group: "Grass", steps: 2, lean: false },
  detach: { group: "Detach", steps: 1, lean: false },
  idle: { group: "Idle", steps: 1, lean: false },
};

interface ExpressionParameter {
  id: string;
  value: number;
}

interface MotionSequence {
  group: string;
  stepIndex: number;
  steps: number;
  startedAt: number;
  lean: boolean;
}

interface CubismRawParameters {
  defaultValues?: ArrayLike<number>;
  minimumValues?: ArrayLike<number>;
  maximumValues?: ArrayLike<number>;
}

interface CubismCoreModelWithRawParameters {
  _model?: {
    parameters?: CubismRawParameters;
  };
}

interface ActionOffsets {
  headX: number;
  headY: number;
  headZ: number;
  bodyX: number;
  bodyY: number;
  bodyZ: number;
}

const ZERO_ACTION_OFFSETS: ActionOffsets = {
  headX: 0,
  headY: 0,
  headZ: 0,
  bodyX: 0,
  bodyY: 0,
  bodyZ: 0,
};

function clamp(value: number, min: number, max: number): number {
  if (value < min) {
    return min;
  }
  if (value > max) {
    return max;
  }
  return value;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null;
}

/**
 * Encode each URL path segment independently. This preserves `/`, the scheme
 * and host, while safely handling Chinese directory names and spaces.
 */
function encodePathSegments(value: string): string {
  const hashIndex = value.indexOf("#");
  const withoutHash =
    hashIndex >= 0 ? value.slice(0, hashIndex) : value;
  const queryIndex = withoutHash.indexOf("?");
  const pathPart =
    queryIndex >= 0
      ? withoutHash.slice(0, queryIndex)
      : withoutHash;
  const querySuffix =
    queryIndex >= 0 ? withoutHash.slice(queryIndex) : "";

  let prefix = "";
  let path = pathPart;
  const absoluteMatch =
    /^((?:[a-zA-Z][a-zA-Z\d+\-.]*:)?\/\/[^/]*)(\/.*)$/.exec(
      pathPart,
    );
  if (absoluteMatch !== null) {
    prefix = absoluteMatch[1] ?? "";
    path = absoluteMatch[2] ?? "";
  }

  const encodedPath = path
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
  return `${prefix}${encodedPath}${querySuffix}`;
}

function getUrlPath(value: string): string {
  const queryIndex = value.indexOf("?");
  if (queryIndex < 0) {
    return value;
  }
  return value.slice(0, queryIndex);
}

function getModelDirectoryUrl(encodedModelUrl: string): string {
  const pathOnly = getUrlPath(encodedModelUrl);
  const slashIndex = pathOnly.lastIndexOf("/");
  return slashIndex >= 0 ? pathOnly.slice(0, slashIndex + 1) : "";
}

function parseExpressionParameters(
  data: unknown,
): ExpressionParameter[] {
  if (!isRecord(data)) {
    return [];
  }
  const rawParameters = data.Parameters;
  if (!Array.isArray(rawParameters)) {
    return [];
  }
  const parameters: ExpressionParameter[] = [];
  for (const raw of rawParameters) {
    if (!isRecord(raw)) {
      continue;
    }
    const id = raw.Id;
    const value = raw.Value;
    if (
      typeof id === "string" &&
      typeof value === "number" &&
      Number.isFinite(value)
    ) {
      parameters.push({ id, value });
    }
  }
  return parameters;
}

function getFileName(path: string): string {
  const slashIndex = path.lastIndexOf("/");
  return slashIndex >= 0 ? path.slice(slashIndex + 1) : path;
}

function getExpressionNameFromPath(path: string): string {
  const fileName = getFileName(path);
  if (fileName.toLowerCase().endsWith(".exp3.json")) {
    return fileName.slice(0, -".exp3.json".length);
  }
  return fileName;
}

function parseMotionDuration(data: unknown): number {
  if (!isRecord(data) || !isRecord(data.Meta)) {
    return DEFAULT_MOTION_DURATION_SEC;
  }
  const duration = data.Meta.Duration;
  if (
    typeof duration === "number" &&
    Number.isFinite(duration) &&
    duration > 0
  ) {
    return duration;
  }
  return DEFAULT_MOTION_DURATION_SEC;
}

function encodeAssetUrl(relativePath: string): string {
  return encodePathSegments(`/assets-static/${relativePath}`);
}

function randomBlinkInterval(): number {
  return (
    BLINK_INTERVAL_MIN_MS +
    Math.random() * (BLINK_INTERVAL_MAX_MS - BLINK_INTERVAL_MIN_MS)
  );
}

function randomGrassInterval(): number {
  return (
    GRASS_EASTER_EGG_MIN_MS +
    Math.random() *
      (GRASS_EASTER_EGG_MAX_MS - GRASS_EASTER_EGG_MIN_MS)
  );
}

function findMotionTarget(
  fileName: string,
): { group: string; index: number } | null {
  for (const [group, files] of Object.entries(MOTION_GROUP_FILES)) {
    const index = files.indexOf(fileName);
    if (index >= 0) {
      return { group, index };
    }
  }
  return null;
}

export class Live2dRenderer implements IAvatarRenderer {
  readonly mode = "live2d" as const;

  private app: PIXI.Application | null = null;
  private model: Live2DModel | null = null;
  private internal: Cubism4InternalModel | null = null;
  private container: HTMLElement | null = null;
  private canvas: HTMLCanvasElement | null = null;

  private containerWidth = 0;
  private containerHeight = 0;
  private targetFps = 30;
  private mounted = false;
  private paused = false;
  private disposed = false;

  private encodedModelUrl = "";
  private modelDirUrl = "";
  private live2dExpressions: readonly string[] = [];
  private live2dMotions: readonly string[] = [];
  private interactCallback: AvatarMountOptions["onInteract"];
  private progressCallback: AvatarMountOptions["onLoadProgress"];

  private mood: MoodType = "normal";
  private action: ActionType = "none";
  private speaking = false;
  private lipSyncTarget = 0;
  private lipSyncCurrent = 0;

  private pointerTargetX = 0;
  private pointerTargetY = 0;
  private focusX = 0;
  private focusY = 0;

  private idleShiftTarget = 0;
  private idleShift = 0;

  private actionStartedAt = 0;
  private clickReactionStartedAt = -1;

  private blinkNextAt = 0;
  private blinkStartAt = 0;
  private blinkActive = false;
  private blinkFactor = 1;

  private lastDriverAt = 0;
  private driverNow = 0;

  private expressionDefinitions = new Map<
    string,
    ExpressionParameter[]
  >();
  private expressionLoading = new Map<
    string,
    Promise<ExpressionParameter[] | null>
  >();
  private expressionTargets = new Map<string, number>();
  private expressionCurrent = new Map<string, number>();
  private injectedExpressionNames = new Set<string>();
  private expressionFiles = new Map<string, string>();
  private motionDurations = new Map<string, number[]>();
  private motionSequence: MotionSequence | null = null;
  private nextGrassAt = 0;

  private activeAccessories = new Set<string>(["默认体型"]);
  private bodySize: Live2dBodySize = "默认体型";
  private accessoryParameterIds = new Set<string>();
  private accessoryParameterDefaults = new Map<string, number>();
  private accessoryParameterRanges = new Map<
    string,
    { min: number; max: number }
  >();
  private tailVisible = true;
  private accessoryPreloadStarted = false;
  private leanActive = false;
  private emotionOverride: string | null = null;
  private expressionRequestId = 0;

  private pointerMoveHandler:
    | ((event: PointerEvent) => void)
    | null = null;
  private pointerLeaveHandler: (() => void) | null = null;
  private pointerDownHandler:
    | ((event: PointerEvent) => void)
    | null = null;
  private windowBlurHandler: (() => void) | null = null;

  // -------------------------------------------------------------------
  // IAvatarRenderer lifecycle
  // -------------------------------------------------------------------

  public async mount(
    container: HTMLElement,
    options: AvatarMountOptions,
  ): Promise<void> {
    if (this.disposed) {
      throw new Error(
        "Live2dRenderer cannot be mounted after dispose().",
      );
    }
    if (this.mounted) {
      throw new Error("Live2dRenderer is already mounted.");
    }
    if (!options.modelUrl) {
      throw new Error(
        "未找到 Live2D 模型文件（.model3.json），请确认 data/assets/live2d/ 下已放入模型包。",
      );
    }
    if (typeof window.Live2DCubismCore === "undefined") {
      throw new Error(
        "Live2D Cubism Core 未加载：请确认 frontend/public/libs/live2dcubismcore.min.js 已就位并刷新页面。",
      );
    }

    this.container = container;
    this.targetFps = options.targetFps;
    this.interactCallback = options.onInteract;
    this.progressCallback = options.onLoadProgress;
    this.encodedModelUrl = encodePathSegments(options.modelUrl);
    this.modelDirUrl = getModelDirectoryUrl(this.encodedModelUrl);
    this.live2dExpressions = options.live2dExpressions ?? [];
    this.live2dMotions = options.live2dMotions ?? [];

    try {
      ensureCubism4ColorPatch();
      this.reportProgress(5);
      const width = Math.max(
        container.clientWidth || window.innerWidth || 1,
        1,
      );
      const height = Math.max(
        container.clientHeight || window.innerHeight || 1,
        1,
      );
      this.containerWidth = width;
      this.containerHeight = height;

      const app = new PIXI.Application({
        backgroundAlpha: 0,
        antialias: true,
        autoDensity: true,
        resolution: Math.min(window.devicePixelRatio || 1, 2),
        preserveDrawingBuffer: true,
        width,
        height,
        // Use the shared ticker so app.ticker.maxFPS/stop() controls both the
        // Pixi rendering loop and Live2DModel.registerTicker(PIXI.Ticker).
        sharedTicker: true,
      });
      this.app = app;
      app.ticker.maxFPS = this.targetFps;

      const canvas = app.view as HTMLCanvasElement;
      this.canvas = canvas;
      canvas.style.display = "block";
      canvas.style.touchAction = "none";
      container.replaceChildren(canvas);

      this.mounted = true;
      this.reportProgress(20);

      const modelSettings = await this.buildModelSettings();
      if (this.disposed) {
        return;
      }
      this.reportProgress(50);

      const model = await Live2DModel.from(modelSettings, {
        autoInteract: false,
      });
      if (this.disposed) {
        model.destroy();
        return;
      }

      this.model = model;
      const internal =
        model.internalModel as Cubism4InternalModel;
      this.internal = internal;

      // We drive Cubism parameters ourselves. Disable the library's built-in
      // eye blink / breath so they cannot overwrite the programmatic values
      // (and so the VTS model's physics reacts to them).
      internal.eyeBlink = undefined;
      (internal as unknown as { breath?: unknown }).breath =
        undefined;
      internal.lipSync = false;
      model.focus(0, 0, true);

      internal.on(
        "afterMotionUpdate",
        this.handleAfterMotionUpdate,
      );
      internal.on(
        "beforeModelUpdate",
        this.handleBeforeModelUpdate,
      );

      model.anchor.set(0.5, 1);
      app.stage.addChild(
        model as unknown as PIXI.Container,
      );
      this.positionModel();

      this.attachPointerListeners(canvas);
      this.lastDriverAt = performance.now();
      this.driverNow = this.lastDriverAt;
      this.blinkNextAt =
        this.lastDriverAt + randomBlinkInterval();
      this.nextGrassAt =
        this.lastDriverAt + randomGrassInterval();
      void this.preloadAccessoryDefinitions();
      this.startIdleMotion();
      void this.refreshEmotionExpression();

      this.reportProgress(100);
    } catch (error) {
      this.dispose();
      throw error;
    }
  }

  public setTargetFps(fps: number): void {
    this.targetFps = clamp(Math.round(fps), 1, 240);
    if (this.app !== null) {
      this.app.ticker.maxFPS = this.targetFps;
    }
  }

  public setAccessory(
    name: Live2dAccessoryName,
    enabled: boolean,
  ): void {
    if (this.disposed) {
      return;
    }
    if (name === "尾巴开关") {
      this.tailVisible = enabled;
      void this.loadExpressionDefinition(name).then(() => {
        if (!this.disposed) {
          this.refreshAccessoryTargets();
        }
      });
      this.refreshAccessoryTargets();
      return;
    }
    if (enabled) {
      if (ACCESSORY_GLASSES.includes(name)) {
        for (const other of ACCESSORY_GLASSES) {
          if (other !== name) {
            this.activeAccessories.delete(other);
          }
        }
      }
      this.activeAccessories.add(name);
    } else {
      this.activeAccessories.delete(name);
    }
    void this.loadExpressionDefinition(name).then(() => {
      if (!this.disposed) {
        this.refreshAccessoryTargets();
      }
    });
    this.refreshAccessoryTargets();
  }

  public setLean(active: boolean): void {
    if (this.disposed) {
      return;
    }
    this.leanActive = active;
    void this.loadExpressionDefinition("前倾").then(() => {
      if (!this.disposed) {
        this.refreshAccessoryTargets();
      }
    });
    this.refreshAccessoryTargets();
  }

  public setBodySize(size: Live2dBodySize): void {
    if (this.disposed) {
      return;
    }
    for (const bodySize of BODY_SIZES) {
      this.activeAccessories.delete(bodySize);
    }
    this.activeAccessories.add(size);
    this.bodySize = size;
    void this.loadExpressionDefinition(size).then(() => {
      if (!this.disposed) {
        this.refreshAccessoryTargets();
      }
    });
    this.refreshAccessoryTargets();
  }

  public applyEmotionExpression(
    name: string | null,
  ): void {
    if (this.disposed) {
      return;
    }
    this.emotionOverride = name;
    void this.refreshEmotionExpression();
  }

  public resetEmotionExpression(): void {
    if (this.disposed) {
      return;
    }
    this.emotionOverride = null;
    void this.refreshEmotionExpression();
  }

  public playMotionPreset(
    preset: Live2dMotionPreset,
  ): void {
    if (this.disposed || this.model === null) {
      return;
    }
    const config = MOTION_PRESETS[preset];
    this.startMotionSequence(
      config.group,
      config.steps,
      config.lean,
    );
    this.nextGrassAt =
      performance.now() + randomGrassInterval();
  }

  public getWardrobeState(): Live2dWardrobeState {
    const bodySizeSet = new Set<string>(BODY_SIZES);
    const accessories = Array.from(
      this.activeAccessories,
    ).filter((name) => !bodySizeSet.has(name));
    if (
      this.tailVisible &&
      !accessories.includes("尾巴开关")
    ) {
      accessories.push("尾巴开关");
    }
    return {
      accessories,
      bodySize: this.bodySize,
      emotionExpression: this.emotionOverride,
    };
  }

  public applyState(state: AvatarRenderState): void {
    if (this.disposed) {
      return;
    }

    if (state.mood !== undefined && state.mood !== this.mood) {
      this.mood = state.mood;
      this.emotionOverride = null;
      void this.refreshEmotionExpression();
    }
    if (state.action !== undefined && state.action !== this.action) {
      this.action = state.action;
      this.actionStartedAt = performance.now();
      this.emotionOverride = null;
      this.handleActionChange();
      void this.refreshEmotionExpression();
    }
    if (state.speaking !== undefined) {
      this.speaking = state.speaking;
    }
    if (state.idleTarget !== undefined) {
      this.idleShiftTarget =
        state.idleTarget === null
          ? 0
          : IDLE_SHIFT_TARGETS[state.idleTarget];
    }
  }

  public setLipSyncLevel(level: number): void {
    this.lipSyncTarget = clamp(level, 0, 1);
  }

  public pauseForEco(): string | null {
    if (this.disposed || this.app === null) {
      return null;
    }
    this.paused = true;
    this.app.ticker.stop();
    try {
      return this.canvas?.toDataURL("image/png") ?? null;
    } catch (error) {
      console.warn(
        "[Live2dRenderer] 无法截取最后一帧，回退到静态概念图",
        error,
      );
      return null;
    }
  }

  public resumeFromEco(): void {
    if (this.disposed || this.app === null) {
      return;
    }
    this.paused = false;
    this.lastDriverAt = performance.now();
    this.app.ticker.start();
  }

  public resize(width: number, height: number): void {
    if (this.disposed) {
      return;
    }
    const safeWidth = Math.max(1, Math.round(width));
    const safeHeight = Math.max(1, Math.round(height));
    this.containerWidth = safeWidth;
    this.containerHeight = safeHeight;
    if (this.app !== null) {
      this.app.renderer.resize(safeWidth, safeHeight);
    }
    this.positionModel();
  }

  public dispose(): void {
    if (this.disposed) {
      return;
    }
    this.disposed = true;
    this.paused = true;
    this.removePointerListeners();

    const internal = this.internal;
    if (internal !== null) {
      internal.off(
        "afterMotionUpdate",
        this.handleAfterMotionUpdate,
      );
      internal.off(
        "beforeModelUpdate",
        this.handleBeforeModelUpdate,
      );
    }
    this.internal = null;
    this.app?.ticker.stop();

    const model = this.model;
    this.model = null;
    if (model !== null) {
      if (this.app !== null) {
        this.app.stage.removeChild(
          model as unknown as PIXI.Container,
        );
      }
      model.destroy();
    }

    const app = this.app;
    this.app = null;
    if (app !== null) {
      app.destroy(true, {
        children: true,
        texture: true,
        baseTexture: true,
      });
    }

    this.canvas = null;
    if (this.container !== null) {
      this.container.replaceChildren();
    }
    this.container = null;
    this.mounted = false;

    this.expressionDefinitions.clear();
    this.expressionLoading.clear();
    this.expressionFiles.clear();
    this.injectedExpressionNames.clear();
    this.expressionTargets.clear();
    this.expressionCurrent.clear();
    this.motionDurations.clear();
    this.motionSequence = null;
    this.activeAccessories = new Set<string>(["默认体型"]);
    this.bodySize = "默认体型";
    this.accessoryParameterIds.clear();
    this.accessoryParameterDefaults.clear();
    this.accessoryParameterRanges.clear();
    this.tailVisible = true;
    this.accessoryPreloadStarted = false;
    this.leanActive = false;
    this.emotionOverride = null;
    this.expressionRequestId = 0;
    this.interactCallback = undefined;
    this.progressCallback = undefined;
  }

  // -------------------------------------------------------------------
  // Model settings injection, expressions and accessories
  // -------------------------------------------------------------------

  private async buildModelSettings(): Promise<Record<string, unknown>> {
    const response = await fetch(this.encodedModelUrl, {
      credentials: "same-origin",
    });
    if (!response.ok) {
      throw new Error(
        `Live2D model settings request failed: ${response.status}`,
      );
    }
    const raw: unknown = await response.json();
    if (!isRecord(raw)) {
      throw new Error(
        "Live2D model settings must be a JSON object.",
      );
    }

    const settings: Record<string, unknown> = {
      ...raw,
      url: this.encodedModelUrl,
    };
    const fileReferences: Record<string, unknown> = isRecord(
      raw.FileReferences,
    )
      ? { ...raw.FileReferences }
      : {};

    const expressions: Array<Record<string, unknown>> = [];
    const expressionFiles = new Map<string, string>();
    const existingExpressions = fileReferences.Expressions;
    if (Array.isArray(existingExpressions)) {
      for (const rawExpression of existingExpressions) {
        if (!isRecord(rawExpression)) {
          continue;
        }
        const entry: Record<string, unknown> = {
          ...rawExpression,
        };
        const file = rawExpression.File;
        if (typeof file === "string") {
          entry.File =
            file.startsWith("/") ||
            /^(https?:)?\/\//.test(file)
              ? encodePathSegments(file)
              : `${this.modelDirUrl}${encodePathSegments(file)}`;
        }
        expressions.push(entry);
        const name = entry.Name;
        const resolvedFile = entry.File;
        if (
          typeof name === "string" &&
          typeof resolvedFile === "string"
        ) {
          expressionFiles.set(name, resolvedFile);
        }
      }
    }

    for (const relativePath of this.live2dExpressions) {
      const encodedUrl = encodeAssetUrl(relativePath);
      const name = getExpressionNameFromPath(relativePath);
      expressionFiles.set(name, encodedUrl);
      if (
        !expressions.some(
          (entry) =>
            entry.Name === name || entry.File === encodedUrl,
        )
      ) {
        expressions.push({ Name: name, File: encodedUrl });
      }
    }
    fileReferences.Expressions = expressions;
    this.expressionFiles = expressionFiles;
    this.injectedExpressionNames = new Set(
      expressions
        .map((entry) =>
          typeof entry.Name === "string" ? entry.Name : "",
        )
        .filter((name) => name.length > 0),
    );

    const motionGroups: Record<
      string,
      Array<Record<string, unknown>>
    > = {};
    const existingMotions = fileReferences.Motions;
    if (isRecord(existingMotions)) {
      for (const [group, list] of Object.entries(existingMotions)) {
        if (!Array.isArray(list)) {
          continue;
        }
        motionGroups[group] = list
          .filter(isRecord)
          .map((item) => {
            const copy: Record<string, unknown> = { ...item };
            const file = copy.File;
            if (
              typeof file === "string" &&
              !file.startsWith("/") &&
              !/^(https?:)?\/\//.test(file)
            ) {
              copy.File = `${this.modelDirUrl}${encodePathSegments(file)}`;
            }
            return copy;
          });
      }
    }

    const motionInfos = await Promise.all(
      this.live2dMotions.map(async (relativePath) => {
        const encodedUrl = encodeAssetUrl(relativePath);
        const fileName = getFileName(relativePath);
        let duration = DEFAULT_MOTION_DURATION_SEC;
        try {
          const motionResponse = await fetch(encodedUrl, {
            credentials: "same-origin",
          });
          if (motionResponse.ok) {
            const motionData: unknown =
              await motionResponse.json();
            duration = parseMotionDuration(motionData);
          }
        } catch {
          // Keep the default duration for an unreadable motion file.
        }
        return { encodedUrl, fileName, duration };
      }),
    );

    const durations = new Map<string, number[]>();
    for (const info of motionInfos) {
      const target = findMotionTarget(info.fileName);
      const groupName = target?.group ?? "Extra";
      const groupIndex = target?.index ?? null;
      let group = motionGroups[groupName];
      if (!Array.isArray(group)) {
        group = [];
        motionGroups[groupName] = group;
      }
      if (groupIndex !== null) {
        const existing = group[groupIndex];
        group[groupIndex] = {
          ...(isRecord(existing) ? existing : {}),
          File: info.encodedUrl,
        };
      } else if (
        !group.some((entry) => entry.File === info.encodedUrl)
      ) {
        group.push({ File: info.encodedUrl });
      }
      const durationList = durations.get(groupName) ?? [];
      durationList[groupIndex ?? group.length - 1] = info.duration;
      durations.set(groupName, durationList);
    }
    fileReferences.Motions = motionGroups;
    this.motionDurations = durations;
    settings.FileReferences = fileReferences;
    return settings;
  }

  private async preloadAccessoryDefinitions(): Promise<void> {
    if (this.accessoryPreloadStarted) {
      return;
    }
    this.accessoryPreloadStarted = true;
    await Promise.all(
      ACCESSORY_EXPRESSIONS.map(async (name) => {
        const parameters = await this.loadExpressionDefinition(name);
        if (parameters === null) {
          return;
        }
        for (const parameter of parameters) {
          this.accessoryParameterIds.add(parameter.id);
        }
      }),
    );
    if (!this.disposed) {
      this.populateAccessoryParameterDefaults();
      for (const [id, defaultValue] of this
        .accessoryParameterDefaults) {
        this.expressionCurrent.set(id, defaultValue);
      }
      this.refreshAccessoryTargets();
    }
  }

  private populateAccessoryParameterDefaults(): void {
    const coreModel = this.internal?.coreModel;
    if (coreModel === undefined) {
      return;
    }
    const rawParameters = (
      coreModel as unknown as CubismCoreModelWithRawParameters
    )._model?.parameters;
    if (rawParameters === undefined) {
      return;
    }
    for (const id of this.accessoryParameterIds) {
      const index = coreModel.getParameterIndex(id);
      if (index < 0) {
        continue;
      }
      const defaultValue =
        rawParameters.defaultValues?.[index];
      if (typeof defaultValue === "number") {
        this.accessoryParameterDefaults.set(id, defaultValue);
      }
      const minimum = rawParameters.minimumValues?.[index];
      const maximum = rawParameters.maximumValues?.[index];
      if (
        typeof minimum === "number" &&
        typeof maximum === "number"
      ) {
        this.accessoryParameterRanges.set(id, {
          min: minimum,
          max: maximum,
        });
      }
    }
  }

  private applyAccessoryExpression(
    name: string,
    targets: Map<string, number>,
  ): void {
    const parameters = this.expressionDefinitions.get(name);
    if (parameters === undefined) {
      return;
    }
    for (const parameter of parameters) {
      const defaultValue =
        this.accessoryParameterDefaults.get(parameter.id) ?? 0;
      const range = this.accessoryParameterRanges.get(
        parameter.id,
      );
      const rawValue = defaultValue + parameter.value;
      targets.set(
        parameter.id,
        range === undefined
          ? rawValue
          : clamp(rawValue, range.min, range.max),
      );
    }
  }

  private refreshAccessoryTargets(): void {
    const targets = new Map<string, number>();
    for (const [id, defaultValue] of this
      .accessoryParameterDefaults) {
      targets.set(id, defaultValue);
    }
    for (const name of this.activeAccessories) {
      if (name === "尾巴开关") {
        continue;
      }
      this.applyAccessoryExpression(name, targets);
    }
    if (!this.tailVisible) {
      this.applyAccessoryExpression("尾巴开关", targets);
    }
    if (this.leanActive) {
      this.applyAccessoryExpression("前倾", targets);
    }
    this.expressionTargets = targets;
  }

  private loadExpressionDefinition(
    name: string,
  ): Promise<ExpressionParameter[] | null> {
    const cached = this.expressionDefinitions.get(name);
    if (cached !== undefined) {
      return Promise.resolve(cached);
    }
    const pending = this.expressionLoading.get(name);
    if (pending !== undefined) {
      return pending;
    }

    const promise = (async () => {
      try {
        const encodedFileName = encodeURIComponent(
          `${name}.exp3.json`,
        );
        const urls: string[] = [];
        const directUrl = this.expressionFiles.get(name);
        if (directUrl !== undefined) {
          urls.push(directUrl);
        }
        urls.push(
          `${this.modelDirUrl}${encodeURIComponent("Exp3")}/${encodedFileName}`,
          `${this.modelDirUrl}${encodedFileName}`,
        );
        for (const url of urls) {
          const response = await fetch(url, {
            credentials: "same-origin",
          });
          if (!response.ok) {
            continue;
          }
          const data: unknown = await response.json();
          const parameters = parseExpressionParameters(data);
          if (parameters.length > 0) {
            this.expressionDefinitions.set(name, parameters);
            return parameters;
          }
        }
        return null;
      } catch {
        return null;
      } finally {
        this.expressionLoading.delete(name);
      }
    })();
    this.expressionLoading.set(name, promise);
    return promise;
  }

  private pickExpressionName(
    name: string | null,
  ): string | null {
    if (name === null) {
      return null;
    }
    return this.injectedExpressionNames.has(name) ? name : null;
  }

  private pickMoodExpression(mood: MoodType): string | null {
    for (const name of MOOD_EXPRESSION_CANDIDATES[mood]) {
      if (this.injectedExpressionNames.has(name)) {
        return name;
      }
    }
    return null;
  }

  private async refreshEmotionExpression(): Promise<void> {
    if (this.disposed) {
      return;
    }
    const requestId = ++this.expressionRequestId;
    let expressionName = this.pickExpressionName(
      this.emotionOverride,
    );
    if (expressionName === null) {
      expressionName =
        this.action === "note"
          ? this.pickExpressionName("加载")
          : this.pickMoodExpression(this.mood);
    }
    if (requestId !== this.expressionRequestId) {
      return;
    }

    const manager =
      this.internal?.motionManager.expressionManager;
    if (expressionName === null) {
      manager?.resetExpression();
      return;
    }
    try {
      await this.model?.expression(expressionName);
    } catch {
      // Expression failures are non-fatal; keep the current expression.
    }
  }

  private handleActionChange(): void {
    if (this.model === null) {
      return;
    }
    if (this.action === "wave") {
      this.startMotionSequence("Wave", 2, false);
    } else if (this.action === "remind") {
      this.startMotionSequence("Finger", 2, true);
    } else {
      this.cancelMotionSequence();
      this.startIdleMotion();
    }
  }

  private startMotionSequence(
    group: string,
    steps: number,
    lean: boolean,
  ): void {
    if (this.model === null || this.paused) {
      return;
    }
    this.cancelMotionSequence();
    this.motionSequence = {
      group,
      stepIndex: 0,
      steps,
      startedAt: performance.now(),
      lean,
    };
    if (lean) {
      this.leanActive = true;
      this.refreshAccessoryTargets();
    }
    this.startGroupMotion(group, 0);
  }

  private startGroupMotion(
    group: string,
    index: number,
  ): void {
    if (this.model === null) {
      return;
    }
    void this.model
      .motion(group, index, MotionPriority.FORCE)
      .catch(() => undefined);
  }

  private startIdleMotion(): void {
    if (this.model === null || this.paused) {
      return;
    }
    void this.model
      .motion("Idle", 0, MotionPriority.FORCE)
      .catch(() => undefined);
  }

  private cancelMotionSequence(): void {
    const sequence = this.motionSequence;
    this.motionSequence = null;
    if (sequence !== null && sequence.lean) {
      this.leanActive = false;
      this.refreshAccessoryTargets();
    }
  }

  private advanceMotionSequence(now: number): void {
    const sequence = this.motionSequence;
    if (sequence === null) {
      return;
    }
    const durationList = this.motionDurations.get(
      sequence.group,
    );
    const duration =
      durationList?.[sequence.stepIndex] ??
      DEFAULT_MOTION_DURATION_SEC;
    if (now - sequence.startedAt < duration * 1_000) {
      return;
    }
    if (sequence.stepIndex + 1 < sequence.steps) {
      sequence.stepIndex += 1;
      sequence.startedAt = now;
      this.startGroupMotion(
        sequence.group,
        sequence.stepIndex,
      );
      return;
    }
    if (sequence.lean) {
      this.leanActive = false;
      this.refreshAccessoryTargets();
    }
    this.motionSequence = null;
    this.startIdleMotion();
  }

  private maybePlayGrassEasterEgg(now: number): void {
    if (
      this.motionSequence !== null ||
      this.action !== "none" ||
      this.mood !== "normal"
    ) {
      return;
    }
    if (now < this.nextGrassAt) {
      return;
    }
    this.nextGrassAt = now + randomGrassInterval();
    this.startMotionSequence("Grass", 2, false);
  }

  // -------------------------------------------------------------------
  // Parameter driver
  // -------------------------------------------------------------------

  private readonly handleAfterMotionUpdate = (): void => {
    if (this.disposed || this.paused) {
      return;
    }
    this.advanceDrivers();
    this.applyCurrentParameters();
  };

  private readonly handleBeforeModelUpdate = (): void => {
    if (this.disposed || this.paused) {
      return;
    }
    // Final override after physics/pose, so facial expressions, blink and lip
    // sync are guaranteed to be applied to the current frame.
    this.applyCurrentParameters();
  };

  private advanceDrivers(): void {
    const now = performance.now();
    const dtMs = clamp(
      now - this.lastDriverAt,
      0,
      MAX_DRIVER_DT_MS,
    );
    this.lastDriverAt = now;
    this.driverNow = now;
    const dt = dtMs / 1000;

    const focusFactor = 1 - Math.exp(-dt * 5.5);
    this.focusX +=
      (this.pointerTargetX - this.focusX) * focusFactor;
    this.focusY +=
      (this.pointerTargetY - this.focusY) * focusFactor;

    const lipFactor = 1 - Math.exp(-dt * 12);
    this.lipSyncCurrent +=
      (this.lipSyncTarget - this.lipSyncCurrent) * lipFactor;

    const shiftFactor = 1 - Math.exp(-dt * 3.2);
    this.idleShift +=
      (this.idleShiftTarget - this.idleShift) * shiftFactor;

    if (!this.blinkActive && now >= this.blinkNextAt) {
      this.blinkActive = true;
      this.blinkStartAt = now;
    }
    if (this.blinkActive) {
      const progress = clamp(
        (now - this.blinkStartAt) / BLINK_DURATION_MS,
        0,
        1,
      );
      this.blinkFactor = 1 - Math.sin(Math.PI * progress);
      if (progress >= 1) {
        this.blinkActive = false;
        this.blinkFactor = 1;
        this.blinkNextAt = now + randomBlinkInterval();
      }
    } else {
      this.blinkFactor = 1;
    }

    const expressionFactor = 1 - Math.exp(-dt * 9);
    const expressionKeys = new Set<string>(
      this.expressionCurrent.keys(),
    );
    for (const key of this.expressionTargets.keys()) {
      expressionKeys.add(key);
    }
    for (const key of expressionKeys) {
      const target = this.expressionTargets.get(key) ?? 0;
      const current = this.expressionCurrent.get(key) ?? 0;
      const next = current + (target - current) * expressionFactor;
      this.expressionCurrent.set(key, next);
    }

    this.advanceMotionSequence(now);
    this.maybePlayGrassEasterEgg(now);
    this.positionModel();
  }

  private applyCurrentParameters(): void {
    const internal = this.internal;
    if (internal === null) {
      return;
    }
    const core = internal.coreModel;
    const nowSeconds = this.driverNow / 1000;
    const action = this.computeActionOffsets(this.driverNow);
    const clickReaction = this.computeClickReaction(this.driverNow);

    const swayX = Math.sin(nowSeconds * 0.65) * 2.2;
    const swayZ = Math.sin(nowSeconds * 0.5 + 1.3) * 1.6;
    const speakingNod = this.speaking
      ? Math.sin(nowSeconds * 5.2) * 1.8
      : 0;
    const breath =
      0.5 + 0.5 * Math.sin(nowSeconds * 1.1);
    const eyeBase = this.mood === "sleepy" ? 0.58 : 1;
    const eyeOpen = clamp(eyeBase * this.blinkFactor, 0, 1.5);

    const headX =
      this.focusX * 15 +
      action.headX +
      clickReaction * 2.5;
    const headY =
      this.focusY * 10 + speakingNod + action.headY;
    const headZ =
      this.focusX * this.focusY * -8 +
      action.headZ +
      clickReaction * 5;
    const bodyX =
      this.focusX * 5 + swayX + action.bodyX;
    const bodyY = action.bodyY;
    const bodyZ = swayZ + action.bodyZ;

    core.setParameterValueById("ParamBreath", breath);
    core.setParameterValueById("ParamEyeLOpen", eyeOpen);
    core.setParameterValueById("ParamEyeROpen", eyeOpen);
    core.setParameterValueById(
      "ParamEyeBallX",
      clamp(this.focusX * 0.8, -1, 1),
    );
    core.setParameterValueById(
      "ParamEyeBallY",
      clamp(this.focusY * 0.8, -1, 1),
    );
    core.setParameterValueById("ParamAngleX", headX);
    core.setParameterValueById("ParamAngleY", headY);
    core.setParameterValueById("ParamAngleZ", headZ);
    core.setParameterValueById("ParamBodyAngleX", bodyX);
    core.setParameterValueById("ParamBodyAngleY", bodyY);
    core.setParameterValueById("ParamBodyAngleZ", bodyZ);
    core.setParameterValueById(
      "ParamMouthOpenY",
      clamp(this.lipSyncCurrent, 0, 1),
    );

    for (const [id, value] of this.expressionCurrent) {
      core.setParameterValueById(id, value);
    }
  }

  private computeActionOffsets(now: number): ActionOffsets {
    if (
      this.action === "none" ||
      this.actionStartedAt <= 0
    ) {
      return ZERO_ACTION_OFFSETS;
    }

    if (this.action === "bow") {
      const progress = clamp(
        (now - this.actionStartedAt) / 1_400,
        0,
        1,
      );
      const bow = Math.sin(Math.PI * progress);
      return {
        headX: 0,
        headY: -14 * bow,
        headZ: 0,
        bodyX: 0,
        bodyY: -8 * bow,
        bodyZ: 0,
      };
    }

    if (
      this.action === "wave" ||
      this.action === "remind"
    ) {
      const progress = clamp(
        (now - this.actionStartedAt) / 1_500,
        0,
        1,
      );
      const envelope = Math.sin(Math.PI * progress);
      const wobble = Math.sin(progress * Math.PI * 4);
      const wave = this.action === "wave";
      return {
        headX: (wave ? 3 : -2) * wobble * envelope,
        headY: 0,
        headZ: (wave ? 7 : 5) * wobble * envelope,
        bodyX: 0,
        bodyY: 0,
        bodyZ: (wave ? 2.5 : 1.5) * wobble * envelope,
      };
    }

    return ZERO_ACTION_OFFSETS;
  }

  private computeClickReaction(now: number): number {
    if (this.clickReactionStartedAt < 0) {
      return 0;
    }
    const progress =
      (now - this.clickReactionStartedAt) / CLICK_REACTION_MS;
    if (progress >= 1) {
      this.clickReactionStartedAt = -1;
      return 0;
    }
    if (progress < 0) {
      return 0;
    }
    return (
      Math.sin(Math.PI * progress) *
      Math.sin(progress * Math.PI * 3)
    );
  }

  // -------------------------------------------------------------------
  // Layout and pointer interaction
  // -------------------------------------------------------------------

  private positionModel(): void {
    const model = this.model;
    const internal = this.internal;
    const width = this.containerWidth;
    const height = this.containerHeight;
    if (
      model === null ||
      internal === null ||
      width <= 0 ||
      height <= 0
    ) {
      return;
    }

    const modelWidth = internal.width;
    const modelHeight = internal.height;
    if (modelWidth <= 0 || modelHeight <= 0) {
      return;
    }

    const scale = Math.min(
      (width * 0.82) / modelWidth,
      (height * 0.95) / modelHeight,
    );
    const safeScale = Math.max(0.01, scale);
    model.scale.set(safeScale);
    model.anchor.set(0.5, 1);

    const halfWidth = modelWidth * safeScale * 0.5;
    const shift =
      clamp(this.idleShift, -IDLE_SHIFT_LIMIT, IDLE_SHIFT_LIMIT) *
      width;
    const desiredX = width * 0.5 + shift;
    const minX = Math.min(halfWidth * 0.95, width * 0.5);
    const maxX = Math.max(width - halfWidth * 0.95, width * 0.5);
    model.position.set(
      clamp(desiredX, minX, maxX),
      height * 0.995,
    );
  }

  private attachPointerListeners(
    canvas: HTMLCanvasElement,
  ): void {
    this.pointerMoveHandler = (event: PointerEvent): void => {
      if (this.disposed || this.paused) {
        return;
      }
      const rect = canvas.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) {
        return;
      }
      const nx =
        ((event.clientX - rect.left) / rect.width) * 2 - 1;
      const ny =
        ((event.clientY - rect.top) / rect.height) * 2 - 1;
      if (nx < -1 || nx > 1 || ny < -1 || ny > 1) {
        this.pointerTargetX = 0;
        this.pointerTargetY = 0;
        return;
      }
      this.pointerTargetX = clamp(nx, -1, 1);
      this.pointerTargetY = clamp(ny, -1, 1);
    };

    this.pointerLeaveHandler = (): void => {
      this.pointerTargetX = 0;
      this.pointerTargetY = 0;
    };

    this.pointerDownHandler = (
      event: PointerEvent,
    ): void => {
      if (
        this.disposed ||
        this.paused ||
        this.model === null ||
        this.app === null
      ) {
        return;
      }
      const rect = canvas.getBoundingClientRect();
      if (rect.width <= 0 || rect.height <= 0) {
        return;
      }
      const x =
        ((event.clientX - rect.left) / rect.width) *
        this.app.screen.width;
      const y =
        ((event.clientY - rect.top) / rect.height) *
        this.app.screen.height;

      const hitAreas = this.model.hitTest(x, y);
      const bounds = this.model.getBounds();
      const insideBounds =
        x >= bounds.x &&
        x <= bounds.x + bounds.width &&
        y >= bounds.y &&
        y <= bounds.y + bounds.height;
      if (hitAreas.length > 0 || insideBounds) {
        this.clickReactionStartedAt = performance.now();
        this.interactCallback?.("avatar");
      }
    };

    this.windowBlurHandler = (): void => {
      this.pointerTargetX = 0;
      this.pointerTargetY = 0;
    };

    canvas.addEventListener(
      "pointermove",
      this.pointerMoveHandler,
      { passive: true },
    );
    canvas.addEventListener(
      "pointerleave",
      this.pointerLeaveHandler,
    );
    canvas.addEventListener(
      "pointerdown",
      this.pointerDownHandler,
    );
    window.addEventListener(
      "blur",
      this.windowBlurHandler,
    );
  }

  private removePointerListeners(): void {
    if (this.canvas !== null) {
      if (this.pointerMoveHandler !== null) {
        this.canvas.removeEventListener(
          "pointermove",
          this.pointerMoveHandler,
        );
      }
      if (this.pointerLeaveHandler !== null) {
        this.canvas.removeEventListener(
          "pointerleave",
          this.pointerLeaveHandler,
        );
      }
      if (this.pointerDownHandler !== null) {
        this.canvas.removeEventListener(
          "pointerdown",
          this.pointerDownHandler,
        );
      }
    }
    if (this.windowBlurHandler !== null) {
      window.removeEventListener(
        "blur",
        this.windowBlurHandler,
      );
    }
    this.pointerMoveHandler = null;
    this.pointerLeaveHandler = null;
    this.pointerDownHandler = null;
    this.windowBlurHandler = null;
  }

  private reportProgress(progress: number): void {
    this.progressCallback?.(
      clamp(Math.round(progress), 0, 100),
    );
  }
}

export default Live2dRenderer;
