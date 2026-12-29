import { useEffect, useRef, useState } from "react";

import {
  BgEffectsCanvasEngine,
  dayPhaseAt,
  type DayPhase,
} from "./bgEffectsCanvas";
import type {
  EcoMode,
  IdleTarget,
  Live2dBgType,
} from "../../types/protocol";

const DEFAULT_DAY_URL = "/assets-static/live2d/room_concept.png";

export interface DynamicBackgroundLayerProps {
  /** Day concept image URL (or video poster/fallback image). */
  dayUrl?: string | null;
  /** Optional dedicated night image URL. */
  nightUrl?: string | null;
  /** Optional looping day background video URL. */
  videoDayUrl?: string | null;
  /** Optional looping night background video URL. */
  videoNightUrl?: string | null;
  bgType?: Live2dBgType;
  fxEnabled?: boolean;
  parallaxEnabled?: boolean;
  idleTarget?: IdleTarget;
  ecoMode?: EcoMode;
}

/**
 * Bottom layer (z-index: 1) of the Live2D stage.
 *
 * Media, the 2D atmosphere canvas and the depth vignette all live inside this
 * DOM layer. It never creates a WebGL context and is pointer-events: none, so
 * the transparent PixiJS Live2D canvas above it (z-index: 10) cannot suffer
 * clipping-mask or click conflicts.
 */
export function DynamicBackgroundLayer({
  dayUrl = DEFAULT_DAY_URL,
  nightUrl = null,
  videoDayUrl = null,
  videoNightUrl = null,
  bgType = "image_fx",
  fxEnabled = true,
  parallaxEnabled = true,
  idleTarget = null,
  ecoMode = "active",
}: DynamicBackgroundLayerProps) {
  const resolvedDayUrl = dayUrl ?? DEFAULT_DAY_URL;

  const [phase, setPhase] = useState<DayPhase>(() =>
    dayPhaseAt(new Date()),
  );
  const [videoFailed, setVideoFailed] = useState(false);
  const [nightImageFailed, setNightImageFailed] = useState(false);
  const [dayImageFailed, setDayImageFailed] = useState(false);

  const canvasRef = useRef<HTMLCanvasElement | null>(null);
  const sceneRef = useRef<HTMLDivElement | null>(null);
  const videoDayRef = useRef<HTMLVideoElement | null>(null);
  const videoNightRef = useRef<HTMLVideoElement | null>(null);
  const engineRef = useRef<BgEffectsCanvasEngine | null>(null);

  const idleTargetRef = useRef<IdleTarget>(idleTarget);
  idleTargetRef.current = idleTarget;
  const ecoModeRef = useRef<EcoMode>(ecoMode);
  ecoModeRef.current = ecoMode;

  // A new media URL deserves a fresh failure state.
  useEffect(() => {
    setVideoFailed(false);
  }, [bgType, videoDayUrl, videoNightUrl]);

  useEffect(() => {
    setNightImageFailed(false);
  }, [nightUrl]);

  useEffect(() => {
    setDayImageFailed(false);
  }, [resolvedDayUrl]);

  // Re-evaluate the local day phase every 30 seconds while awake. The timer is
  // removed during eco sleep so the whole layer stays frozen.
  useEffect(() => {
    const updatePhase = () => setPhase(dayPhaseAt(new Date()));
    updatePhase();
    if (ecoMode === "eco_sleep") {
      return;
    }
    const timer = window.setInterval(updatePhase, 30_000);
    return () => window.clearInterval(timer);
  }, [ecoMode]);

  // One engine owns both the 2D canvas effects and damped scene motion.
  useEffect(() => {
    const canvas = canvasRef.current;
    if (!canvas) {
      return;
    }

    const engine = new BgEffectsCanvasEngine({
      canvas,
      effectsEnabled: fxEnabled,
      parallaxEnabled,
      focusTarget: idleTargetRef.current,
      paused: ecoModeRef.current === "eco_sleep",
      onTransform: (transform) => {
        const scene = sceneRef.current;
        if (!scene) {
          return;
        }
        scene.style.transform = `translate3d(${transform.tx.toFixed(2)}px, ${transform.ty.toFixed(2)}px, 0) scale(${transform.scale.toFixed(4)})`;
      },
    });
    engineRef.current = engine;

    return () => {
      engine.dispose();
      if (engineRef.current === engine) {
        engineRef.current = null;
      }
    };
  }, [fxEnabled, parallaxEnabled]);

  useEffect(() => {
    engineRef.current?.setFocusTarget(idleTarget);
  }, [idleTarget]);

  // Eco freeze / wake-up for the 2D engine. The canvas keeps its last frame.
  useEffect(() => {
    const engine = engineRef.current;
    if (!engine) {
      return;
    }
    if (ecoMode === "eco_sleep") {
      engine.pause();
    } else {
      engine.resume();
    }
  }, [ecoMode]);

  // Damped parallax follows the pointer across the whole stage. The engine
  // clamps the final offset to ±8px and to the safe bleed margin.
  useEffect(() => {
    if (!parallaxEnabled) {
      return;
    }

    const handlePointerMove = (event: PointerEvent) => {
      const engine = engineRef.current;
      if (!engine) {
        return;
      }
      const width = window.innerWidth || 1;
      const height = window.innerHeight || 1;
      engine.setPointerTarget(
        (event.clientX / width) * 2 - 1,
        (event.clientY / height) * 2 - 1,
      );
    };
    const resetPointer = () => {
      engineRef.current?.setPointerTarget(0, 0);
    };

    window.addEventListener("pointermove", handlePointerMove, {
      passive: true,
    });
    window.addEventListener("blur", resetPointer);
    return () => {
      window.removeEventListener("pointermove", handlePointerMove);
      window.removeEventListener("blur", resetPointer);
    };
  }, [parallaxEnabled]);

  const useVideo =
    bgType === "video" && Boolean(videoDayUrl) && !videoFailed;
  const hasNightImage = Boolean(nightUrl) && !nightImageFailed;
  const hasNightVideo = Boolean(videoNightUrl);
  const showDayVideo =
    useVideo && !(phase === "night" && hasNightVideo);
  const showNightVideo =
    useVideo && phase === "night" && hasNightVideo;
  const showDayImage =
    !useVideo &&
    !(phase === "night" && hasNightImage) &&
    !dayImageFailed;
  const showNightImage =
    !useVideo && phase === "night" && hasNightImage;
  // Single-media mode uses a smooth CSS night grade; a real night asset is not
  // filtered. Day media also carries the dusk warm grade when applicable.
  const nightFilter =
    phase === "night" &&
    !(useVideo ? hasNightVideo : hasNightImage);

  // Hardware-decoded videos: play only the active one, pause everything while
  // eco sleeping or while falling back to image_fx.
  useEffect(() => {
    const dayVideo = videoDayRef.current;
    const nightVideo = videoNightRef.current;
    if (!useVideo || ecoMode === "eco_sleep") {
      dayVideo?.pause();
      nightVideo?.pause();
      return;
    }

    const active =
      phase === "night" && hasNightVideo ? nightVideo : dayVideo;
    const inactive = active === dayVideo ? nightVideo : dayVideo;
    inactive?.pause();
    if (!active) {
      return;
    }

    let cancelled = false;
    const playResult = active.play();
    void playResult.catch((error: unknown) => {
      if (cancelled) {
        return;
      }
      if (error instanceof DOMException && error.name === "AbortError") {
        return;
      }
      console.warn(
        "[DynamicBackgroundLayer] 背景视频播放失败，回退为 image_fx",
        error,
      );
      setVideoFailed(true);
    });
    return () => {
      cancelled = true;
    };
  }, [useVideo, phase, ecoMode, videoDayUrl, videoNightUrl, hasNightVideo]);

  return (
    <div
      className="l2d-bg-layer"
      data-phase={phase}
      data-eco={ecoMode}
      data-bg-mode={useVideo ? "video" : "image_fx"}
      data-night-filter={nightFilter ? "true" : "false"}
      aria-hidden="true"
    >
      <div className="l2d-bg-scene" ref={sceneRef}>
        {!useVideo && !dayImageFailed ? (
          <img
            className="l2d-bg-media l2d-bg-media--day"
            src={resolvedDayUrl}
            alt=""
            draggable={false}
            style={{ opacity: showDayImage ? 1 : 0 }}
            onError={() => setDayImageFailed(true)}
          />
        ) : null}

        {!useVideo && nightUrl && !nightImageFailed ? (
          <img
            className="l2d-bg-media l2d-bg-media--night"
            src={nightUrl}
            alt=""
            draggable={false}
            style={{ opacity: showNightImage ? 1 : 0 }}
            onError={() => setNightImageFailed(true)}
          />
        ) : null}

        {useVideo && videoDayUrl ? (
          <video
            className="l2d-bg-media l2d-bg-video l2d-bg-video--day"
            ref={videoDayRef}
            src={videoDayUrl}
            autoPlay
            loop
            muted
            playsInline
            preload="auto"
            style={{ opacity: showDayVideo ? 1 : 0 }}
            onError={() => setVideoFailed(true)}
          />
        ) : null}

        {useVideo && videoNightUrl ? (
          <video
            className="l2d-bg-media l2d-bg-video l2d-bg-video--night"
            ref={videoNightRef}
            src={videoNightUrl}
            autoPlay
            loop
            muted
            playsInline
            preload="auto"
            style={{ opacity: showNightVideo ? 1 : 0 }}
            onError={() => setVideoFailed(true)}
          />
        ) : null}

        <div className="l2d-bg-night-tint" />
        <canvas className="l2d-bg-fx" ref={canvasRef} />
      </div>
      <div className="l2d-bg-vignette" />
    </div>
  );
}

export default DynamicBackgroundLayer;
