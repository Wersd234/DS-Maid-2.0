import type { AudioPlayPayload } from "../types/protocol";
import { wsClient } from "./wsClient";

export interface AudioPlayerCallbacks {
  /** Normalized 0..1 mouth amplitude sampled from the AnalyserNode. */
  onAmplitude?: (level: number) => void;
  /** Fired when playback starts or stops. */
  onPlaybackChange?: (playing: boolean, messageId: string | null) => void;
  /** Fired on playback failures so the UI can show a toast. */
  onError?: (message: string) => void;
}

/**
 * Browser TTS playback with lip-sync sampling and echo-gate reporting.
 *
 * - `audio.play` payloads are played through a fresh `HTMLAudioElement`.
 * - A Web Audio `AnalyserNode` measures the normalized RMS amplitude of the
 *   waveform and exposes it as a smoothed 0..1 value.
 * - `audio.playback_state` is reported exactly around actual playback, so the
 *   backend can gate the Ezviz microphone against its own speaker output.
 * - `interrupt()` stops playback, reports `playing: false`, and emits the
 *   contract's `audio.interrupt` event.
 */
export class AudioPlayer {
  private audio: HTMLAudioElement | null = null;
  private audioContext: AudioContext | null = null;
  private analyser: AnalyserNode | null = null;
  private source: MediaElementAudioSourceNode | null = null;
  private sampleData: Uint8Array<ArrayBuffer> | null = null;
  private rafId: number | null = null;
  private playingMessageId: string | null = null;
  private smoothedLevel = 0;
  private muted = false;
  private callbacks: AudioPlayerCallbacks = {};

  setCallbacks(callbacks: AudioPlayerCallbacks): void {
    this.callbacks = callbacks;
  }

  isPlaying(): boolean {
    return this.playingMessageId !== null;
  }

  /**
   * Play one `audio.play` payload. Resolves after `audio.play()` settles;
   * playback lifecycle is reported even if the promise rejects.
   */
  async play(payload: AudioPlayPayload): Promise<void> {
    if (this.muted) {
      return;
    }

    if (this.playingMessageId !== null) {
      this.finishPlayback();
    }

    const audio = new Audio();
    audio.preload = "auto";
    audio.src = payload.audio_url;
    this.audio = audio;
    this.playingMessageId = payload.message_id;
    this.smoothedLevel = 0;

    audio.onended = () => {
      this.finishPlayback();
    };
    audio.onerror = () => {
      this.finishPlayback();
      this.callbacks.onError?.("音频加载失败");
    };

    try {
      const context = this.ensureContext();
      if (context.state === "suspended") {
        await context.resume();
      }
      if (this.audio !== audio || this.playingMessageId === null) {
        return;
      }

      const source = context.createMediaElementSource(audio);
      const analyser = context.createAnalyser();
      analyser.fftSize = 1024;
      analyser.smoothingTimeConstant = 0.75;
      source.connect(analyser);
      analyser.connect(context.destination);

      this.source = source;
      this.analyser = analyser;
      this.sampleData = new Uint8Array(analyser.fftSize);

      await audio.play();
      if (this.audio !== audio || this.playingMessageId === null) {
        return;
      }
      this.reportPlaying(true, payload.message_id);
      this.startAnalyzer();
    } catch (error) {
      if (this.audio === audio) {
        this.finishPlayback();
        const detail =
          error instanceof Error ? error.message : "未知错误";
        this.callbacks.onError?.(`音频播放失败：${detail}`);
      }
    }
  }

  /** Stop playback and report `audio.playback_state(false)` if it was active. */
  stop(): void {
    this.finishPlayback();
  }

  /** User barge-in: stop playback, report false, then emit audio.interrupt. */
  interrupt(): void {
    this.finishPlayback();
    wsClient.send("audio.interrupt", {});
  }

  /** Mute suppresses new playback and stops the currently playing audio. */
  setMuted(muted: boolean): void {
    this.muted = muted;
    if (muted) {
      this.finishPlayback();
    }
  }

  /** Release audio nodes and close the AudioContext. */
  destroy(): void {
    this.finishPlayback();
    const context = this.audioContext;
    this.audioContext = null;
    this.callbacks = {};
    this.muted = false;
    if (context && context.state !== "closed") {
      void context.close();
    }
  }

  /**
   * Create/resume the AudioContext during a user gesture.  Settings "test and
   * listen" calls this before awaiting the network so the later playback is
   * allowed by browser autoplay policies.
   */
  async unlock(): Promise<void> {
    try {
      const context = this.ensureContext();
      if (context.state === "suspended") {
        await context.resume();
      }
    } catch {
      // Autoplay policy may reject; normal playback still reports errors.
    }
  }

  private ensureContext(): AudioContext {
    if (!this.audioContext) {
      this.audioContext = new AudioContext();
    }
    return this.audioContext;
  }

  private reportPlaying(playing: boolean, messageId: string): void {
    wsClient.send("audio.playback_state", {
      playing,
      message_id: messageId,
    });
    this.callbacks.onPlaybackChange?.(playing, messageId);
  }

  private finishPlayback(): void {
    if (this.playingMessageId === null) {
      return;
    }
    const messageId = this.playingMessageId;
    this.playingMessageId = null;

    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
      this.rafId = null;
    }

    if (this.audio) {
      this.audio.onended = null;
      this.audio.onerror = null;
      this.audio.pause();
      this.audio.removeAttribute("src");
      this.audio.load();
      this.audio = null;
    }
    if (this.source) {
      try {
        this.source.disconnect();
      } catch {
        // Node may already be disconnected.
      }
      this.source = null;
    }
    if (this.analyser) {
      try {
        this.analyser.disconnect();
      } catch {
        // Node may already be disconnected.
      }
      this.analyser = null;
    }

    this.smoothedLevel = 0;
    this.callbacks.onAmplitude?.(0);
    this.reportPlaying(false, messageId);
  }

  private startAnalyzer(): void {
    if (this.rafId !== null) {
      window.cancelAnimationFrame(this.rafId);
    }
    const tick = (): void => {
      const analyser = this.analyser;
      const data = this.sampleData;
      if (!analyser || !data) {
        this.rafId = null;
        return;
      }
      analyser.getByteTimeDomainData(data);
      let sum = 0;
      for (let index = 0; index < data.length; index += 1) {
        const sample = (data[index] - 128) / 128;
        sum += sample * sample;
      }
      const rms = Math.sqrt(sum / data.length);
      const level = Math.min(1, Math.max(0, rms * 3.5));
      this.smoothedLevel = this.smoothedLevel * 0.65 + level * 0.35;
      this.callbacks.onAmplitude?.(this.smoothedLevel);
      this.rafId = window.requestAnimationFrame(tick);
    };
    this.rafId = window.requestAnimationFrame(tick);
  }
}

export const audioPlayer = new AudioPlayer();
