import * as PIXI from "pixi.js";
import {
  Live2DModel,
  type Cubism4InternalModel,
} from "pixi-live2d-display-lipsyncpatch/cubism4";

import type {
  AvatarMountOptions,
  AvatarRenderState,
  IAvatarRenderer,
} from "../IAvatarRenderer";
import type {
  ActionType,
  IdleTarget,
  MoodType,
} from "../../types/protocol";

// The Cubism 4 runtime resolves its ticker through this class. The application
// below uses the same shared ticker, so `app.ticker.stop()` also stops the
// Live2D model's automatic updates during eco sleep.
Live2DModel.registerTicker(PIXI.Ticker);

const BLINK_INTERVAL_MIN_MS = 2_500;
const BLINK_INTERVAL_MAX_MS = 6_000;
const BLINK_DURATION_MS = 300;
const MAX_DRIVER_DT_MS = 100;
const IDLE_SHIFT_LIMIT = 0.03;
const CLICK_REACTION_MS = 1_100;

const IDLE_SHIFT_TARGETS: Record<Exclude<IdleTarget, null>, number> = {
  window: -0.025,
  table: 0,
  cabinet: 0.025,
  bed: -0.025,
};

const EXPRESSION_CANDIDATES: Record<
  MoodType,
  readonly string[]
> = {
  normal: [],
  happy: ["兔牙", "爱心眼", "脸红"],
  thinking: ["单片眼镜", "加载", "圈圈眼"],
  worried: ["流冷汗", "流泪", "屑屑眼"],
  pout: ["＞＜", "黑脸", "圈圈眼"],
  sleepy: ["圈圈眼", "加载", "屑屑眼"],
};

interface ExpressionParameter {
  id: string;
  value: number;
}

interface InternalModelEvents {
  on(
    event: "afterMotionUpdate" | "beforeModelUpdate",
    listener: () => void,
  ): void;
  off(
    event: "afterMotionUpdate" | "beforeModelUpdate",
    listener: () => void,
  ): void;
}

type Live2DInternalModel = Cubism4InternalModel &
  InternalModelEvents;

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

function parseVtubeExpressionNames(data: unknown): Set<string> {
  const names = new Set<string>();
  if (!isRecord(data) || !Array.isArray(data.Hotkeys)) {
    return names;
  }
  for (const raw of data.Hotkeys) {
    if (!isRecord(raw)) {
      continue;
    }
    if (raw.Action !== "ToggleExpression") {
      continue;
    }
    const file = raw.File;
    if (
      typeof file !== "string" ||
      !file.toLowerCase().endsWith(".exp3.json")
    ) {
      continue;
    }
    names.add(file.slice(0, -".exp3.json".length));
  }
  return names;
}

function randomBlinkInterval(): number {
  return (
    BLINK_INTERVAL_MIN_MS +
    Math.random() * (BLINK_INTERVAL_MAX_MS - BLINK_INTERVAL_MIN_MS)
  );
}

export class Live2dRenderer implements IAvatarRenderer {
  readonly mode = "live2d" as const;

  private app: PIXI.Application | null = null;
  private model: Live2DModel | null = null;
  private internal: Live2DInternalModel | null = null;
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
  private expressionDiscoveryPromise: Promise<Set<string>> | null =
    null;
  private discoveredExpressionNames: Set<string> | null = null;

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

    try {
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

      const model = await Live2DModel.from(this.encodedModelUrl, {
        autoInteract: false,
      });
      if (this.disposed) {
        model.destroy();
        return;
      }

      // Cubism renders with premultiplied alpha. The bundled PNG textures are
      // straight-alpha images, so Pixi must premultiply on upload (UNPACK).
      // If a loader ever leaves the texture in NPM mode, force it back to a
      // premultiplied path instead of letting inverted-mask blends go black.
      this.normalizeTextureAlphaModes(model);
      this.model = model;
      const internal =
        model.internalModel as Live2DInternalModel;
      this.internal = internal;

      // We drive Cubism parameters ourselves. Disable the library's built-in
      // eye blink / breath / expression manager so they cannot overwrite the
      // programmatic values (and so the VTS model's physics reacts to them).
      internal.eyeBlink = undefined;
      (internal as unknown as { breath?: unknown }).breath =
        undefined;
      internal.lipSync = false;
      internal.motionManager.expressionManager = undefined;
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
      this.startExpressionDiscovery();

      if (this.mood !== "normal") {
        void this.handleMoodChange(this.mood);
      }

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

  public applyState(state: AvatarRenderState): void {
    if (this.disposed) {
      return;
    }

    if (state.mood !== undefined && state.mood !== this.mood) {
      this.mood = state.mood;
      void this.handleMoodChange(this.mood);
    }
    if (state.action !== undefined && state.action !== this.action) {
      this.action = state.action;
      this.actionStartedAt = performance.now();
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
    this.expressionTargets.clear();
    this.expressionCurrent.clear();
    this.expressionDiscoveryPromise = null;
    this.discoveredExpressionNames = null;
    this.interactCallback = undefined;
    this.progressCallback = undefined;
  }

  // -------------------------------------------------------------------
  // Expression discovery and mapping
  // -------------------------------------------------------------------

  private startExpressionDiscovery(): void {
    const vtubeUrl = this.buildVtubeUrl();
    if (vtubeUrl === null) {
      this.discoveredExpressionNames = new Set();
      return;
    }
    this.expressionDiscoveryPromise = (async () => {
      try {
        const response = await fetch(vtubeUrl, {
          credentials: "same-origin",
        });
        if (!response.ok) {
          return new Set<string>();
        }
        const data: unknown = await response.json();
        return parseVtubeExpressionNames(data);
      } catch {
        return new Set<string>();
      }
    })().then((names) => {
      this.discoveredExpressionNames = names;
      return names;
    });
  }

  private buildVtubeUrl(): string | null {
    const pathOnly = getUrlPath(this.encodedModelUrl);
    const slashIndex = pathOnly.lastIndexOf("/");
    const fileName =
      slashIndex >= 0
        ? pathOnly.slice(slashIndex + 1)
        : pathOnly;
    if (!fileName.toLowerCase().endsWith(".model3.json")) {
      return null;
    }
    const baseName = fileName.slice(
      0,
      fileName.length - ".model3.json".length,
    );
    const directory =
      slashIndex >= 0
        ? pathOnly.slice(0, slashIndex + 1)
        : "";
    return `${directory}${baseName}.vtube.json`;
  }

  private async handleMoodChange(
    mood: MoodType,
  ): Promise<void> {
    if (mood === "normal") {
      this.setExpressionTargets([]);
      return;
    }
    if (this.model === null) {
      return;
    }

    let available = this.discoveredExpressionNames;
    if (
      available === null &&
      this.expressionDiscoveryPromise !== null
    ) {
      available = await this.expressionDiscoveryPromise;
    }
    if (this.disposed || this.mood !== mood) {
      return;
    }

    const candidates = EXPRESSION_CANDIDATES[mood].filter(
      (name) =>
        available === null ||
        available.size === 0 ||
        available.has(name),
    );
    for (const name of candidates) {
      const parameters = await this.loadExpressionDefinition(
        name,
      );
      if (this.disposed || this.mood !== mood) {
        return;
      }
      if (parameters !== null) {
        this.setExpressionTargets(parameters);
        return;
      }
    }
    if (!this.disposed && this.mood === mood) {
      this.setExpressionTargets([]);
    }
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
        const urls = [
          `${this.modelDirUrl}${encodeURIComponent("Exp3")}/${encodedFileName}`,
          `${this.modelDirUrl}${encodedFileName}`,
        ];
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

  private setExpressionTargets(
    parameters: readonly ExpressionParameter[],
  ): void {
    const targets = new Map<string, number>();
    for (const parameter of parameters) {
      targets.set(parameter.id, parameter.value);
    }
    this.expressionTargets = targets;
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

  private normalizeTextureAlphaModes(model: Live2DModel): void {
    for (const texture of model.textures) {
      const baseTexture = texture.baseTexture;
      if (
        baseTexture.alphaMode !== PIXI.ALPHA_MODES.PMA &&
        baseTexture.alphaMode !== PIXI.ALPHA_MODES.UNPACK
      ) {
        baseTexture.alphaMode = PIXI.ALPHA_MODES.UNPACK;
        baseTexture.dirtyStyleId += 1;
      }
    }
  }
}

export default Live2dRenderer;
