/**
 * Global declarations for the Live2D Cubism Core runtime loaded by
 * `frontend/index.html` from `/libs/live2dcubismcore.min.js`.
 *
 * The core script is intentionally loaded as a classic script before the
 * Vite module graph, because `pixi-live2d-display/cubism4` reads
 * `window.Live2DCubismCore` at import time.
 */
export {};

declare global {
  interface Window {
    Live2DCubismCore?: unknown;
  }
}
