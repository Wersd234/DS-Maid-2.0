/**
 * Lightweight 2D atmosphere engine for the Live2D background layer.
 *
 * This module deliberately uses a plain Canvas 2D context: it never creates a
 * WebGL context, so it cannot disturb the transparent PixiJS/Cubism stage that
 * sits above it. The engine is also responsible for the damped scene motion
 * (mouse parallax and `idleTarget` focus), which keeps the background media and
 * the atmosphere canvas in lockstep.
 */

import type { IdleTarget } from "../../types/protocol";

const SOURCE_ASPECT = 1536 / 864;
const BASE_SCALE = 1.42;
const OBJECT_POSITION_Y = 0.48;
const FOCUS_SCALE_BONUS = 0.012;
const MAX_PARALLAX_PX = 8;
const FRAME_INTERVAL_MS = 50;
const DAMPING_PER_SECOND = 5.5;
const EPSILON = 0.002;

/**
 * Anchor positions in normalized concept-image coordinates. They are mapped
 * through the same `object-fit: cover` rectangle as the background media.
 */
export const BG_ANCHORS = {
  porthole: { x: 0.306, y: 0.347, radius: 0.062 },
  lamp: { x: 0.413, y: 0.428 },
} as const;

export type DayPhase = "day" | "dusk" | "night";

export interface BackgroundTransform {
  /** Horizontal scene offset in CSS pixels (already clamped to safe bleed). */
  tx: number;
  /** Vertical scene offset in CSS pixels (already clamped to safe bleed). */
  ty: number;
  /** Scene zoom, starting at 1.06 and slightly higher while focusing. */
  scale: number;
}

export interface BgEffectsCanvasOptions {
  canvas: HTMLCanvasElement;
  /** Aspect ratio of the source background media. Defaults to the concept image. */
  sourceAspect?: number;
  /** Draw the 2D atmosphere effects (beams, dust, stars, lamp halo). */
  effectsEnabled?: boolean;
  /** Apply damped mouse parallax. */
  parallaxEnabled?: boolean;
  /** Current semantic idle target used for a gentle scene focus. */
  focusTarget?: IdleTarget;
  /** Start in the frozen eco state; call `resume()` to animate. */
  paused?: boolean;
  /** Injectable clock, primarily useful for tests. */
  now?: () => number;
  /** Receives the damped transform applied to the background scene wrapper. */
  onTransform?: (transform: BackgroundTransform) => void;
}

interface FocusVector {
  x: number;
  y: number;
  zoom: number;
}

const ZERO_FOCUS: FocusVector = { x: 0, y: 0, zoom: 0 };

const FOCUS_TARGETS: Record<Exclude<IdleTarget, null>, FocusVector> = {
  window: { x: 0.018, y: 0.004, zoom: FOCUS_SCALE_BONUS },
  table: { x: -0.003, y: -0.008, zoom: FOCUS_SCALE_BONUS },
  cabinet: { x: -0.018, y: 0.004, zoom: FOCUS_SCALE_BONUS },
  bed: { x: 0.014, y: 0.006, zoom: FOCUS_SCALE_BONUS },
};

interface DustParticle {
  x: number;
  y: number;
  driftX: number;
  driftY: number;
  radiusScale: number;
  speed: number;
  phase: number;
}

interface StarParticle {
  angle: number;
  radius: number;
  sizeScale: number;
  speed: number;
  phase: number;
  brightness: number;
}

interface CoverRect {
  x: number;
  y: number;
  width: number;
  height: number;
}

function clamp(value: number, min: number, max: number): number {
  if (value < min) {
    return min;
  }
  if (value > max) {
    return max;
  }
  return value;
}

function getFocusVector(target: IdleTarget): FocusVector {
  if (target === null) {
    return ZERO_FOCUS;
  }
  return FOCUS_TARGETS[target];
}

function createRng(seed: number): () => number {
  let state = seed >>> 0;
  return () => {
    state = (state * 1664525 + 1013904223) >>> 0;
    return state / 4294967296;
  };
}

/**
 * Local wall-clock phase. Day is 06:00–17:00, dusk is 17:00–19:30 and night is
 * everything else, matching the day/night wording in the frontend spec.
 */
export function dayPhaseAt(date: Date): DayPhase {
  const minutes = date.getHours() * 60 + date.getMinutes();
  if (minutes >= 6 * 60 && minutes < 17 * 60) {
    return "day";
  }
  if (minutes >= 17 * 60 && minutes < 19 * 60 + 30) {
    return "dusk";
  }
  return "night";
}

export class BgEffectsCanvasEngine {
  private readonly canvas: HTMLCanvasElement;
  private readonly ctx: CanvasRenderingContext2D | null;
  private readonly sourceAspect: number;
  private readonly nowFn: () => number;
  private readonly onTransform:
    | ((transform: BackgroundTransform) => void)
    | undefined;
  private readonly dust: DustParticle[];
  private readonly stars: StarParticle[];
  private readonly resizeObserver: ResizeObserver | null;

  private effectsEnabled: boolean;
  private parallaxEnabled: boolean;
  private focusTarget: IdleTarget;
  private focusVector: FocusVector;
  private paused: boolean;
  private disposed = false;

  private width = 0;
  private height = 0;
  private rafId: number | null = null;
  private lastFrameAt = 0;
  private lastMotionAt: number;

  private pointerTargetX = 0;
  private pointerTargetY = 0;
  private pointerX = 0;
  private pointerY = 0;

  private focusX = 0;
  private focusY = 0;
  private focusZoom = 0;

  private lastTransform: BackgroundTransform = {
    tx: 0,
    ty: 0,
    scale: 0,
  };

  constructor(options: BgEffectsCanvasOptions) {
    this.canvas = options.canvas;
    this.ctx = options.canvas.getContext("2d");
    this.sourceAspect = options.sourceAspect ?? SOURCE_ASPECT;
    this.nowFn = options.now ?? (() => Date.now());
    this.onTransform = options.onTransform;
    this.effectsEnabled = options.effectsEnabled ?? true;
    this.parallaxEnabled = options.parallaxEnabled ?? true;
    this.focusTarget = options.focusTarget ?? null;
    this.focusVector = getFocusVector(this.focusTarget);
    this.paused = options.paused ?? false;
    this.lastMotionAt = this.nowFn();

    const rng = createRng(0x5eed1234);
    this.dust = Array.from({ length: 16 }, () => ({
      x: 0.22 + rng() * 0.46,
      y: 0.18 + rng() * 0.52,
      driftX: 0.004 + rng() * 0.009,
      driftY: 0.003 + rng() * 0.007,
      radiusScale: 0.9 + rng() * 1.5,
      speed: 0.12 + rng() * 0.22,
      phase: rng() * Math.PI * 2,
    }));
    this.stars = Array.from({ length: 18 }, () => ({
      angle: rng() * Math.PI * 2,
      radius: 0.12 + rng() * 0.74,
      sizeScale: 0.55 + rng() * 1.1,
      speed: 0.35 + rng() * 1.15,
      phase: rng() * Math.PI * 2,
      brightness: 0.55 + rng() * 0.5,
    }));

    this.resizeObserver =
      typeof ResizeObserver === "undefined"
        ? null
        : new ResizeObserver(() => {
            this.resize();
          });
    this.resizeObserver?.observe(this.canvas);

    this.resize();
    this.ensureLoop();
  }

  // -------------------------------------------------------------------
  // Public controls
  // -------------------------------------------------------------------

  public setEffectsEnabled(enabled: boolean): void {
    this.effectsEnabled = enabled;
    this.ensureLoop();
  }

  public setParallaxEnabled(enabled: boolean): void {
    this.parallaxEnabled = enabled;
    if (!enabled) {
      this.pointerTargetX = 0;
      this.pointerTargetY = 0;
    }
    this.ensureLoop();
  }

  public setFocusTarget(target: IdleTarget): void {
    if (this.focusTarget === target) {
      return;
    }
    this.focusTarget = target;
    this.focusVector = getFocusVector(target);
    this.ensureLoop();
  }

  /** Feed normalized pointer coordinates in the range -1..1. */
  public setPointerTarget(x: number, y: number): void {
    if (
      this.disposed ||
      this.paused ||
      !this.parallaxEnabled
    ) {
      return;
    }
    this.pointerTargetX = clamp(x, -1, 1);
    this.pointerTargetY = clamp(y, -1, 1);
    this.ensureLoop();
  }

  /** Stop the animation loop immediately, keeping the last canvas frame. */
  public pause(): void {
    if (this.disposed || this.paused) {
      return;
    }
    this.paused = true;
    this.cancelFrame();
  }

  /** Resume the animation loop smoothly after an eco wake-up. */
  public resume(): void {
    if (this.disposed || !this.paused) {
      return;
    }
    this.paused = false;
    this.lastMotionAt = this.nowFn();
    this.lastFrameAt = 0;
    this.ensureLoop();
  }

  public dispose(): void {
    if (this.disposed) {
      return;
    }
    this.disposed = true;
    this.paused = true;
    this.cancelFrame();
    this.resizeObserver?.disconnect();
    if (this.ctx !== null && this.width > 0 && this.height > 0) {
      this.ctx.clearRect(0, 0, this.width, this.height);
    }
  }

  // -------------------------------------------------------------------
  // Lifecycle and motion
  // -------------------------------------------------------------------

  private cancelFrame(): void {
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }
  }

  private ensureLoop(): void {
    if (this.disposed || this.paused || this.rafId !== null) {
      return;
    }
    if (!this.needsLoop()) {
      return;
    }
    this.rafId = window.requestAnimationFrame(this.frame);
  }

  private needsLoop(): boolean {
    if (this.effectsEnabled) {
      return true;
    }
    return (
      Math.abs(this.pointerTargetX - this.pointerX) > EPSILON ||
      Math.abs(this.pointerTargetY - this.pointerY) > EPSILON ||
      Math.abs(this.focusVector.x - this.focusX) > EPSILON ||
      Math.abs(this.focusVector.y - this.focusY) > EPSILON ||
      Math.abs(this.focusVector.zoom - this.focusZoom) > EPSILON
    );
  }

  private readonly frame = (): void => {
    this.rafId = null;
    if (this.disposed || this.paused) {
      return;
    }

    const now = this.nowFn();
    if (now - this.lastFrameAt < FRAME_INTERVAL_MS) {
      this.rafId = window.requestAnimationFrame(this.frame);
      return;
    }

    const dt = clamp(
      (now - this.lastMotionAt) / 1000,
      0.001,
      0.1,
    );
    this.lastFrameAt = now;
    this.lastMotionAt = now;

    this.updateMotion(dt);
    this.applyTransform();

    if (this.effectsEnabled) {
      this.drawFrame(now / 1000, dayPhaseAt(new Date(now)));
    }

    if (this.needsLoop()) {
      this.rafId = window.requestAnimationFrame(this.frame);
    }
  };

  private updateMotion(dt: number): void {
    const factor = 1 - Math.exp(-DAMPING_PER_SECOND * dt);
    this.pointerX += (this.pointerTargetX - this.pointerX) * factor;
    this.pointerY += (this.pointerTargetY - this.pointerY) * factor;
    this.focusX += (this.focusVector.x - this.focusX) * factor;
    this.focusY += (this.focusVector.y - this.focusY) * factor;
    this.focusZoom += (this.focusVector.zoom - this.focusZoom) * factor;
  }

  private applyTransform(): void {
    if (this.width <= 0 || this.height <= 0) {
      return;
    }

    const scale = BASE_SCALE + this.focusZoom;
    const bleedX = ((scale - 1) / 2) * this.width;
    const bleedY = ((scale - 1) / 2) * this.height;
    const maxShiftX = bleedX * 0.96;
    const maxShiftY = bleedY * 0.96;

    // Mouse parallax and idle focus are both clamped inside the bleed margin,
    // so no edge of the background media can ever be exposed.
    const tx = clamp(
      -this.pointerX * MAX_PARALLAX_PX + this.focusX * this.width,
      -maxShiftX,
      maxShiftX,
    );
    const ty = clamp(
      -this.pointerY * MAX_PARALLAX_PX + this.focusY * this.height,
      -maxShiftY,
      maxShiftY,
    );

    const transform: BackgroundTransform = { tx, ty, scale };
    if (
      Math.abs(transform.tx - this.lastTransform.tx) < 0.01 &&
      Math.abs(transform.ty - this.lastTransform.ty) < 0.01 &&
      Math.abs(transform.scale - this.lastTransform.scale) < 0.0005
    ) {
      return;
    }

    this.lastTransform = transform;
    this.onTransform?.(transform);
  }

  private resize(): void {
    if (this.disposed) {
      return;
    }

    const cssWidth = this.canvas.clientWidth;
    const cssHeight = this.canvas.clientHeight;
    if (cssWidth <= 0 || cssHeight <= 0) {
      return;
    }

    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const backingWidth = Math.max(1, Math.round(cssWidth * dpr));
    const backingHeight = Math.max(1, Math.round(cssHeight * dpr));

    this.width = cssWidth;
    this.height = cssHeight;

    if (
      this.canvas.width !== backingWidth ||
      this.canvas.height !== backingHeight
    ) {
      this.canvas.width = backingWidth;
      this.canvas.height = backingHeight;
    }
    this.ctx?.setTransform(dpr, 0, 0, dpr, 0, 0);

    this.applyTransform();
    if (this.effectsEnabled && !this.paused) {
      const now = this.nowFn();
      this.drawFrame(now / 1000, dayPhaseAt(new Date(now)));
    }
    this.ensureLoop();
  }

  private coverRect(): CoverRect {
    if (this.width / this.height > this.sourceAspect) {
      const renderedWidth = this.height * this.sourceAspect;
      return {
        x: (this.width - renderedWidth) * 0.5,
        y: 0,
        width: renderedWidth,
        height: this.height,
      };
    }
    const renderedHeight = this.width / this.sourceAspect;
    return {
      x: 0,
      y:
        (this.height - renderedHeight) *
        OBJECT_POSITION_Y,
      width: this.width,
      height: renderedHeight,
    };
  }

  // -------------------------------------------------------------------
  // Canvas 2D rendering
  // -------------------------------------------------------------------

  private drawFrame(timeSeconds: number, phase: DayPhase): void {
    const ctx = this.ctx;
    if (
      ctx === null ||
      !this.effectsEnabled ||
      this.width <= 0 ||
      this.height <= 0
    ) {
      return;
    }

    ctx.clearRect(0, 0, this.width, this.height);
    const rect = this.coverRect();
    const portholeX =
      rect.x + BG_ANCHORS.porthole.x * rect.width;
    const portholeY =
      rect.y + BG_ANCHORS.porthole.y * rect.height;
    const portholeRadius =
      rect.width * BG_ANCHORS.porthole.radius;
    const lampX = rect.x + BG_ANCHORS.lamp.x * rect.width;
    const lampY = rect.y + BG_ANCHORS.lamp.y * rect.height;

    if (phase === "day") {
      this.drawDayBeams(
        ctx,
        rect,
        portholeX,
        portholeY,
        portholeRadius,
        timeSeconds,
      );
      this.drawDust(ctx, rect, timeSeconds);
      return;
    }

    if (phase === "dusk") {
      this.drawSunsetHalo(
        ctx,
        rect,
        portholeX,
        portholeY,
        timeSeconds,
      );
      return;
    }

    this.drawNightStars(
      ctx,
      rect,
      portholeX,
      portholeY,
      portholeRadius,
      timeSeconds,
    );
    this.drawLampHalo(ctx, rect, lampX, lampY, timeSeconds);
  }

  private drawDayBeams(
    ctx: CanvasRenderingContext2D,
    rect: CoverRect,
    portholeX: number,
    portholeY: number,
    portholeRadius: number,
    timeSeconds: number,
  ): void {
    const beams = [
      { angle: 0.48, widthScale: 0.55, alpha: 0.055, speed: 0.28, phase: 0.2 },
      { angle: 0.60, widthScale: 0.75, alpha: 0.05, speed: 0.24, phase: 1.7 },
      { angle: 0.72, widthScale: 0.65, alpha: 0.045, speed: 0.32, phase: 3.1 },
    ];

    ctx.save();
    ctx.globalCompositeOperation = "screen";
    for (const beam of beams) {
      const breath =
        0.5 + 0.5 * Math.sin(timeSeconds * beam.speed + beam.phase);
      const alpha = beam.alpha * (0.65 + 0.35 * breath);
      const dirX = Math.cos(beam.angle);
      const dirY = Math.sin(beam.angle);
      const perpX = -dirY;
      const perpY = dirX;

      const startX = portholeX + dirX * portholeRadius * 0.35;
      const startY = portholeY + dirY * portholeRadius * 0.35;
      const length = rect.width * 0.46;
      const endX = startX + dirX * length;
      const endY = startY + dirY * length;
      const halfStart = portholeRadius * beam.widthScale * 0.22;
      const halfEnd = portholeRadius * beam.widthScale * 0.95;

      ctx.beginPath();
      ctx.moveTo(startX - perpX * halfStart, startY - perpY * halfStart);
      ctx.lineTo(startX + perpX * halfStart, startY + perpY * halfStart);
      ctx.lineTo(endX + perpX * halfEnd, endY + perpY * halfEnd);
      ctx.lineTo(endX - perpX * halfEnd, endY - perpY * halfEnd);
      ctx.closePath();

      const gradient = ctx.createLinearGradient(
        startX,
        startY,
        endX,
        endY,
      );
      gradient.addColorStop(0, `rgba(206, 226, 255, ${alpha})`);
      gradient.addColorStop(
        0.35,
        `rgba(196, 220, 252, ${alpha * 0.7})`,
      );
      gradient.addColorStop(1, "rgba(184, 214, 250, 0)");
      ctx.fillStyle = gradient;
      ctx.fill();
    }
    ctx.restore();
  }

  private drawDust(
    ctx: CanvasRenderingContext2D,
    rect: CoverRect,
    timeSeconds: number,
  ): void {
    ctx.save();
    ctx.globalCompositeOperation = "screen";
    for (const particle of this.dust) {
      const x =
        rect.x +
        (particle.x +
          Math.sin(timeSeconds * particle.speed + particle.phase) *
            particle.driftX) *
          rect.width;
      const y =
        rect.y +
        (particle.y +
          Math.cos(
            timeSeconds * particle.speed * 0.82 + particle.phase,
          ) *
            particle.driftY) *
          rect.height;
      const radius = Math.max(
        0.6,
        (rect.width / 1536) * particle.radiusScale,
      );
      const twinkle =
        0.10 +
        0.14 *
          (0.5 +
            0.5 *
              Math.sin(
                timeSeconds * particle.speed * 2.2 + particle.phase,
              ));
      ctx.fillStyle = `rgba(224, 239, 255, ${twinkle})`;
      ctx.beginPath();
      ctx.arc(x, y, radius, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }

  private drawSunsetHalo(
    ctx: CanvasRenderingContext2D,
    rect: CoverRect,
    portholeX: number,
    portholeY: number,
    timeSeconds: number,
  ): void {
    ctx.save();
    ctx.globalCompositeOperation = "screen";
    const breath =
      0.5 + 0.5 * Math.sin(timeSeconds * 0.16);
    const cx = portholeX + rect.width * 0.035;
    const cy = portholeY + rect.height * 0.02;
    const radius = rect.width * 0.34;
    const alpha = 0.20 * (0.72 + 0.28 * breath);

    const gradient = ctx.createRadialGradient(
      cx,
      cy,
      0,
      cx,
      cy,
      radius,
    );
    gradient.addColorStop(0, `rgba(255, 190, 112, ${alpha})`);
    gradient.addColorStop(
      0.28,
      `rgba(255, 158, 88, ${alpha * 0.55})`,
    );
    gradient.addColorStop(
      0.62,
      `rgba(255, 132, 74, ${alpha * 0.18})`,
    );
    gradient.addColorStop(1, "rgba(255, 120, 60, 0)");
    ctx.fillStyle = gradient;
    ctx.fillRect(0, 0, this.width, this.height);
    ctx.restore();
  }

  private drawNightStars(
    ctx: CanvasRenderingContext2D,
    rect: CoverRect,
    portholeX: number,
    portholeY: number,
    portholeRadius: number,
    timeSeconds: number,
  ): void {
    const clipRadius = portholeRadius * 0.9;
    ctx.save();
    ctx.beginPath();
    ctx.arc(portholeX, portholeY, clipRadius, 0, Math.PI * 2);
    ctx.clip();
    ctx.globalCompositeOperation = "screen";

    for (const star of this.stars) {
      const radius = star.radius * clipRadius;
      const x = portholeX + Math.cos(star.angle) * radius;
      const y = portholeY + Math.sin(star.angle) * radius;
      const twinkle =
        0.5 +
        0.5 *
          Math.sin(timeSeconds * star.speed + star.phase);
      const alpha =
        0.05 + 0.18 * star.brightness * twinkle;
      const size = Math.max(
        0.5,
        (rect.width / 1536) * star.sizeScale,
      );
      ctx.fillStyle = `rgba(213, 229, 255, ${alpha})`;
      ctx.beginPath();
      ctx.arc(x, y, size, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }

  private drawLampHalo(
    ctx: CanvasRenderingContext2D,
    rect: CoverRect,
    lampX: number,
    lampY: number,
    timeSeconds: number,
  ): void {
    ctx.save();
    ctx.globalCompositeOperation = "screen";
    const breath =
      0.5 + 0.5 * Math.sin(timeSeconds * 0.32);
    const radius = rect.width * 0.19;
    const alpha = 0.24 * (0.72 + 0.28 * breath);

    const gradient = ctx.createRadialGradient(
      lampX,
      lampY,
      0,
      lampX,
      lampY,
      radius,
    );
    gradient.addColorStop(0, `rgba(255, 204, 124, ${alpha})`);
    gradient.addColorStop(
      0.24,
      `rgba(255, 180, 98, ${alpha * 0.62})`,
    );
    gradient.addColorStop(
      0.55,
      `rgba(255, 150, 74, ${alpha * 0.22})`,
    );
    gradient.addColorStop(1, "rgba(255, 130, 60, 0)");
    ctx.fillStyle = gradient;
    ctx.fillRect(0, 0, this.width, this.height);
    ctx.restore();
  }
}

export default BgEffectsCanvasEngine;
