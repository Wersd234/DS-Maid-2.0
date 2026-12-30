import { useEffect, useState } from "react";
import {
  AlertTriangle,
  Camera,
  CheckCircle2,
  Eye,
  Loader2,
  Mic,
  Plus,
  Save,
  ShieldCheck,
  X,
} from "lucide-react";

import { apiClient, getErrorMessage } from "../../services/apiClient";
import { audioPlayer } from "../../services/audioPlayer";
import { useAppStore } from "../../store/useAppStore";
import { useSettingsStore } from "../../store/useSettingsStore";
import type {
  AudioSettings,
  AudioSettingsUpdate,
  EzvizSettings,
  EzvizSettingsUpdate,
  SettingsTestResponse,
  VisionSettings,
  VisionSettingsUpdate,
} from "../../types/protocol";

const SUB_STREAM_PATH = "/h264/ch1/sub/av_stream";
const MAIN_STREAM_PATH = "/h264/ch1/main/av_stream";

const TTS_PROVIDER_OPTIONS: ReadonlyArray<{
  value: string;
  label: string;
}> = [
  {
    value: "jingjing_breeze",
    label: "jingjing_breeze · Breeze TTS 2（推荐）",
  },
  {
    value: "jingjing_qwen",
    label: "jingjing_qwen · Qwen3-TTS（低显存备选）",
  },
  {
    value: "edge_tts",
    label: "edge_tts · 零显存自动降级",
  },
  {
    value: "disabled",
    label: "disabled · 关闭语音合成",
  },
];

const STT_BACKEND_OPTIONS: ReadonlyArray<{
  value: string;
  label: string;
}> = [
  {
    value: "sensevoice_onnx",
    label: "sensevoice_onnx · SenseVoiceSmall（CPU，推荐）",
  },
  {
    value: "faster_whisper",
    label: "faster_whisper · faster-whisper（CPU int8）",
  },
  {
    value: "openai_whisper_api",
    label: "openai_whisper_api · 局域网 Whisper HTTP",
  },
];

const TTS_FALLBACK_OPTIONS: ReadonlyArray<{
  value: string;
  label: string;
}> = [
  {
    value: "edge_tts",
    label: "edge_tts · 零显存自动降级",
  },
  {
    value: "silent",
    label: "silent · 夜间仅文字，不发声",
  },
];

const JINGJING_REF_OPTIONS: ReadonlyArray<{
  value: string;
  label: string;
}> = [
  { value: "xie", label: "xie · 情绪导演参考母带（推荐）" },
  { value: "daily", label: "daily · 日常克隆参考母带" },
];

interface EzvizDraft {
  enabled: boolean;
  ip: string;
  port: string;
  username: string;
  verification_code: string;
  stream_path: string;
}

interface AudioDraft {
  enabled: boolean;
  wake_words: string[];
  wake_sensitivity: string;
  stt_provider: string;
  stt_backend: string;
  stt_api_url: string;
  followup_window_sec: string;
  tts_enabled: boolean;
  tts_provider: string;
  tts_base_url: string;
  jingjing_default_ref: string;
  jingjing_cfg_scale: string;
  tts_fallback_edge: boolean;
  tts_fallback_provider: string;
  tts_voice_id: string;
  edge_tts_voice: string;
  ezviz_speaker_enabled: boolean;
  echo_gate_ms: string;
}

interface VisionDraft {
  enabled: boolean;
  sample_interval_sec: string;
  sit_remind_minutes: string;
  cooldown_minutes: string;
  privacy_quiet_start: string;
  privacy_quiet_end: string;
}

function ezvizDraftFromSettings(section: EzvizSettings): EzvizDraft {
  return {
    enabled: section.enabled,
    ip: section.ip,
    port: String(section.port),
    username: section.username,
    verification_code: "",
    stream_path: section.stream_path,
  };
}

function audioDraftFromSettings(section: AudioSettings): AudioDraft {
  return {
    enabled: section.enabled,
    wake_words: [...section.wake_words],
    wake_sensitivity: String(section.wake_sensitivity),
    stt_provider: section.stt_provider,
    stt_backend: section.stt_backend || section.stt_provider,
    stt_api_url: section.stt_api_url ?? "",
    followup_window_sec: String(section.followup_window_sec ?? 10),
    tts_enabled: section.tts_enabled,
    tts_provider: section.tts_provider,
    tts_base_url: section.tts_base_url,
    jingjing_default_ref: section.jingjing_default_ref,
    jingjing_cfg_scale: String(section.jingjing_cfg_scale),
    tts_fallback_edge: section.tts_fallback_edge,
    tts_fallback_provider:
      section.tts_fallback_provider ||
      (section.tts_fallback_edge ? "edge_tts" : "silent"),
    tts_voice_id: section.tts_voice_id,
    edge_tts_voice: section.edge_tts_voice || section.tts_voice_id,
    ezviz_speaker_enabled: section.ezviz_speaker_enabled ?? false,
    echo_gate_ms: String(section.echo_gate_ms),
  };
}

function visionDraftFromSettings(
  section: VisionSettings,
): VisionDraft {
  return {
    enabled: section.enabled,
    sample_interval_sec: String(section.sample_interval_sec),
    sit_remind_minutes: String(section.sit_remind_minutes),
    cooldown_minutes: String(section.cooldown_minutes),
    privacy_quiet_start: section.privacy_quiet_start,
    privacy_quiet_end: section.privacy_quiet_end,
  };
}

function parseInteger(value: string): number | null {
  if (value.trim() === "") {
    return null;
  }
  const parsed = Number(value);
  if (!Number.isFinite(parsed) || !Number.isInteger(parsed)) {
    return null;
  }
  return parsed;
}

function parseNumber(value: string): number | null {
  if (value.trim() === "") {
    return null;
  }
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : null;
}

const TIME_PATTERN = /^([01]\d|2[0-3]):[0-5]\d$/;

function ToggleSwitch({
  checked,
  label,
  disabled,
  onChange,
}: {
  checked: boolean;
  label: string;
  disabled?: boolean;
  onChange: (next: boolean) => void;
}) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      aria-label={label}
      disabled={disabled}
      className={`settings-switch ${
        checked ? "settings-switch-on" : ""
      }`}
      onClick={() => onChange(!checked)}
    >
      <span className="settings-switch-thumb" aria-hidden="true" />
    </button>
  );
}

function ToggleRow({
  title,
  hint,
  checked,
  disabled,
  onChange,
}: {
  title: string;
  hint: string;
  checked: boolean;
  disabled?: boolean;
  onChange: (next: boolean) => void;
}) {
  return (
    <div className="settings-toggle-row">
      <div className="min-w-0">
        <div className="settings-label">{title}</div>
        <div className="settings-hint">{hint}</div>
      </div>
      <ToggleSwitch
        checked={checked}
        label={title}
        disabled={disabled}
        onChange={onChange}
      />
    </div>
  );
}

function TestFeedback({
  result,
  error,
}: {
  result: SettingsTestResponse | null;
  error: string | null;
}) {
  if (result === null && error === null) {
    return null;
  }
  const ok = result?.ok === true;
  return (
    <div
      className={`settings-alert ${
        ok ? "settings-alert-success" : "settings-alert-error"
      }`}
      role="status"
    >
      {ok ? (
        <CheckCircle2 className="h-4 w-4 shrink-0" />
      ) : (
        <AlertTriangle className="h-4 w-4 shrink-0" />
      )}
      {error !== null ? (
        <span className="min-w-0 break-words">{error}</span>
      ) : result !== null ? (
        <div className="min-w-0">
          <div className="font-medium">
            {result.ok ? "连接成功" : "连接失败"}
            <span className="ml-2 font-normal opacity-70">
              耗时 {result.latency_ms ?? "—"} ms
            </span>
          </div>
          <div className="mt-0.5 break-words">
            {result.summary}
          </div>
        </div>
      ) : null}
    </div>
  );
}

export function MediaEzvizTab() {
  const settings = useSettingsStore((state) => state.settings);
  const saveSection = useSettingsStore((state) => state.saveSection);
  const savingSection = useSettingsStore(
    (state) => state.savingSection,
  );
  const showToast = useAppStore((state) => state.showToast);

  const [ezvizDraft, setEzvizDraft] = useState<EzvizDraft | null>(
    () =>
      settings ? ezvizDraftFromSettings(settings.ezviz) : null,
  );
  const [audioDraft, setAudioDraft] =
    useState<AudioDraft | null>(() =>
      settings ? audioDraftFromSettings(settings.audio) : null,
    );
  const [visionDraft, setVisionDraft] =
    useState<VisionDraft | null>(() =>
      settings ? visionDraftFromSettings(settings.vision) : null,
    );

  const [newWakeWord, setNewWakeWord] = useState("");
  const [ezvizError, setEzvizError] = useState<string | null>(
    null,
  );
  const [audioError, setAudioError] = useState<string | null>(
    null,
  );
  const [visionError, setVisionError] = useState<string | null>(
    null,
  );

  const [ezvizTesting, setEzvizTesting] = useState(false);
  const [ezvizTest, setEzvizTest] =
    useState<SettingsTestResponse | null>(null);
  const [ezvizTestError, setEzvizTestError] = useState<
    string | null
  >(null);
  const [ttsTesting, setTtsTesting] = useState(false);
  const [ttsTest, setTtsTest] =
    useState<SettingsTestResponse | null>(null);
  const [ttsTestError, setTtsTestError] = useState<string | null>(
    null,
  );

  useEffect(() => {
    if (settings) {
      setEzvizDraft(ezvizDraftFromSettings(settings.ezviz));
    }
  }, [settings?.ezviz]);

  useEffect(() => {
    if (settings) {
      setAudioDraft(audioDraftFromSettings(settings.audio));
    }
  }, [settings?.audio]);

  useEffect(() => {
    if (settings) {
      setVisionDraft(visionDraftFromSettings(settings.vision));
    }
  }, [settings?.vision]);

  const updateEzviz = (patch: Partial<EzvizDraft>): void => {
    setEzvizDraft((current) =>
      current ? { ...current, ...patch } : current,
    );
  };

  const updateAudio = (patch: Partial<AudioDraft>): void => {
    setAudioDraft((current) =>
      current ? { ...current, ...patch } : current,
    );
  };

  const updateVision = (patch: Partial<VisionDraft>): void => {
    setVisionDraft((current) =>
      current ? { ...current, ...patch } : current,
    );
  };

  const handleSaveEzviz = async (): Promise<void> => {
    if (!ezvizDraft) {
      return;
    }
    setEzvizError(null);
    const port = parseInteger(ezvizDraft.port);
    if (port === null || port < 1 || port > 65535) {
      setEzvizError("端口必须是 1 ~ 65535 之间的整数。");
      return;
    }
    const payload: EzvizSettingsUpdate = {
      enabled: ezvizDraft.enabled,
      ip: ezvizDraft.ip.trim(),
      port,
      username: ezvizDraft.username.trim(),
      stream_path: ezvizDraft.stream_path.trim(),
    };
    const verificationCode = ezvizDraft.verification_code.trim();
    if (verificationCode.length > 0) {
      payload.verification_code = verificationCode;
    }
    const ok = await saveSection("ezviz", payload);
    if (!ok) {
      setEzvizError(
        useSettingsStore.getState().error ?? "保存萤石配置失败",
      );
      showToast("保存萤石配置失败", "error");
      return;
    }
    showToast("萤石配置已保存并热生效", "success");
  };

  const handleTestEzviz = async (): Promise<void> => {
    setEzvizTesting(true);
    setEzvizTest(null);
    setEzvizTestError(null);
    try {
      const result = await apiClient.testSettings("ezviz");
      setEzvizTest(result);
    } catch (error) {
      setEzvizTestError(getErrorMessage(error));
    } finally {
      setEzvizTesting(false);
    }
  };

  const handleSaveAudio = async (): Promise<void> => {
    if (!audioDraft) {
      return;
    }
    setAudioError(null);
    const sensitivity = parseNumber(audioDraft.wake_sensitivity);
    if (
      sensitivity === null ||
      sensitivity < 0 ||
      sensitivity > 1
    ) {
      setAudioError("唤醒灵敏度必须在 0 ~ 1 之间。");
      return;
    }
    const cfgScale = parseNumber(audioDraft.jingjing_cfg_scale);
    if (
      cfgScale === null ||
      cfgScale < 0.5 ||
      cfgScale > 2.0
    ) {
      setAudioError(
        "jingjing_cfg_scale 必须位于 0.5 ~ 2.0 之间（硬上限 2.0，严禁 ≥ 4，避免跑偏音色）。",
      );
      return;
    }
    const followup = parseNumber(audioDraft.followup_window_sec);
    if (followup === null || followup <= 0 || followup > 120) {
      setAudioError("免唤醒追问窗口必须大于 0 秒且不超过 120 秒。");
      return;
    }
    const sttBackend = audioDraft.stt_backend.trim() || "sensevoice_onnx";
    const sttApiUrl = audioDraft.stt_api_url.trim();
    if (sttBackend === "openai_whisper_api" && sttApiUrl.length === 0) {
      setAudioError("openai_whisper_api 需要填写局域网 Whisper 接口地址。");
      return;
    }
    const echoGate = parseInteger(audioDraft.echo_gate_ms);
    if (echoGate === null || echoGate < 0) {
      setAudioError("回声门控毫秒数必须是非负整数。");
      return;
    }
    const baseUrl = audioDraft.tts_base_url.trim();
    if (baseUrl.length === 0) {
      setAudioError("TTS Base URL 不能为空。");
      return;
    }
    const payload: AudioSettingsUpdate = {
      enabled: audioDraft.enabled,
      wake_words: audioDraft.wake_words,
      wake_sensitivity: sensitivity,
      stt_provider: audioDraft.stt_provider.trim() || "sensevoice",
      stt_backend: sttBackend,
      stt_api_url: sttApiUrl,
      followup_window_sec: followup,
      tts_enabled: audioDraft.tts_enabled,
      tts_provider: audioDraft.tts_provider,
      tts_base_url: baseUrl,
      jingjing_default_ref: audioDraft.jingjing_default_ref,
      jingjing_cfg_scale: cfgScale,
      tts_fallback_edge: audioDraft.tts_fallback_provider === "edge_tts",
      tts_fallback_provider: audioDraft.tts_fallback_provider,
      tts_voice_id: audioDraft.edge_tts_voice.trim() || "zh-CN-XiaoyiNeural",
      edge_tts_voice:
        audioDraft.edge_tts_voice.trim() || "zh-CN-XiaoyiNeural",
      ezviz_speaker_enabled: audioDraft.ezviz_speaker_enabled,
      echo_gate_ms: echoGate,
    };
    const ok = await saveSection("audio", payload);
    if (!ok) {
      setAudioError(
        useSettingsStore.getState().error ?? "保存音频配置失败",
      );
      showToast("保存音频配置失败", "error");
      return;
    }
    showToast("语音与音频配置已保存并热生效", "success");
  };

  const handleTestTts = async (): Promise<void> => {
    void audioPlayer.unlock();
    setTtsTesting(true);
    setTtsTest(null);
    setTtsTestError(null);
    try {
      const result = await apiClient.testSettings("tts");
      setTtsTest(result);
      if (result.ok && result.audio_url) {
        void audioPlayer.play({
          message_id: "tts-settings-test",
          audio_url: result.audio_url,
          text: "测试一下，喂，听得见吗？",
          is_instant_wake: false,
          mood: "normal",
          provider: result.provider_used,
          fallback_used: result.fallback_used,
        });
      }
    } catch (error) {
      setTtsTestError(getErrorMessage(error));
    } finally {
      setTtsTesting(false);
    }
  };

  const handleSaveVision = async (): Promise<void> => {
    if (!visionDraft) {
      return;
    }
    setVisionError(null);
    const sampleInterval = parseNumber(
      visionDraft.sample_interval_sec,
    );
    if (sampleInterval === null || sampleInterval <= 0) {
      setVisionError("视觉采样间隔必须大于 0 秒。");
      return;
    }
    const sitRemind = parseInteger(visionDraft.sit_remind_minutes);
    if (sitRemind === null || sitRemind < 0) {
      setVisionError("久坐提醒分钟数必须是非负整数。");
      return;
    }
    const cooldown = parseInteger(visionDraft.cooldown_minutes);
    if (cooldown === null || cooldown < 0) {
      setVisionError("冷却分钟数必须是非负整数。");
      return;
    }
    if (
      !TIME_PATTERN.test(visionDraft.privacy_quiet_start) ||
      !TIME_PATTERN.test(visionDraft.privacy_quiet_end)
    ) {
      setVisionError(
        "隐私勿扰起止时间必须是 HH:MM 格式（00:00 ~ 23:59）。",
      );
      return;
    }
    const payload: VisionSettingsUpdate = {
      enabled: visionDraft.enabled,
      sample_interval_sec: sampleInterval,
      sit_remind_minutes: sitRemind,
      cooldown_minutes: cooldown,
      privacy_quiet_start: visionDraft.privacy_quiet_start,
      privacy_quiet_end: visionDraft.privacy_quiet_end,
    };
    const ok = await saveSection("vision", payload);
    if (!ok) {
      setVisionError(
        useSettingsStore.getState().error ?? "保存视觉配置失败",
      );
      showToast("保存视觉配置失败", "error");
      return;
    }
    showToast("视觉感知与隐私勿扰配置已保存并热生效", "success");
  };

  const handleAddWakeWord = (): void => {
    const candidate = newWakeWord.trim();
    if (candidate.length === 0) {
      return;
    }
    setAudioDraft((current) => {
      if (!current) {
        return current;
      }
      if (current.wake_words.includes(candidate)) {
        return current;
      }
      return {
        ...current,
        wake_words: [...current.wake_words, candidate],
      };
    });
    setNewWakeWord("");
  };

  const handleRemoveWakeWord = (word: string): void => {
    setAudioDraft((current) =>
      current
        ? {
            ...current,
            wake_words: current.wake_words.filter(
              (item) => item !== word,
            ),
          }
        : current,
    );
  };

  if (!ezvizDraft || !audioDraft || !visionDraft) {
    return (
      <p className="settings-hint">
        正在读取萤石、音频与视觉配置…
      </p>
    );
  }

  const ezvizMask = settings?.ezviz.verification_code;
  const ttsCfgScaleNumber = parseNumber(
    audioDraft.jingjing_cfg_scale,
  );
  const ttsCfgScaleInvalid =
    ttsCfgScaleNumber === null ||
    ttsCfgScaleNumber < 0.5 ||
    ttsCfgScaleNumber > 2.0;
  const savingEzviz = savingSection === "ezviz";
  const savingAudio = savingSection === "audio";
  const savingVision = savingSection === "vision";

  return (
    <div className="settings-tab-panel">
      <section className="settings-section">
        <div className="settings-section-head">
          <Camera className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">
            萤石摄像头（CS-C6CN-3B2WFR 局域网直连）
          </h3>
        </div>
        <p className="settings-section-desc">
          读写 ezviz 分组。保存后立即重启 RTSP 拉流任务；验证码由后端加密
          落盘，API 只返回脱敏掩码。
        </p>
        <div className="settings-panel">
          <div className="settings-info-card">
            <ShieldCheck className="h-4 w-4 shrink-0 text-gold" />
            <span>
              纯局域网直连（554 RTSP），禁用 ONVIF / 云 API；抽帧仅在内存
              流转、零落盘；设备硬上限 15 FPS，推荐使用子码流。
            </span>
          </div>

          <div className="settings-grid mt-3">
            <div className="settings-field settings-field-wide">
              <ToggleRow
                title="启用萤石 RTSP 拉流"
                hint="关闭后仅保留配置，不启动摄像头媒体管线。"
                checked={ezvizDraft.enabled}
                onChange={(next) =>
                  updateEzviz({ enabled: next })
                }
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-ezviz-ip"
              >
                摄像头 IP
              </label>
              <input
                id="settings-ezviz-ip"
                type="text"
                className="settings-input"
                value={ezvizDraft.ip}
                placeholder="192.168.1.100"
                onChange={(event) =>
                  updateEzviz({ ip: event.target.value })
                }
                spellCheck={false}
                autoComplete="off"
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-ezviz-port"
              >
                端口（默认 554）
              </label>
              <input
                id="settings-ezviz-port"
                type="number"
                min={1}
                max={65535}
                step={1}
                className="settings-input"
                value={ezvizDraft.port}
                onChange={(event) =>
                  updateEzviz({ port: event.target.value })
                }
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-ezviz-username"
              >
                用户名
              </label>
              <input
                id="settings-ezviz-username"
                type="text"
                className="settings-input"
                value={ezvizDraft.username}
                placeholder="admin"
                onChange={(event) =>
                  updateEzviz({ username: event.target.value })
                }
                spellCheck={false}
                autoComplete="off"
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-ezviz-code"
              >
                设备验证码
              </label>
              <input
                id="settings-ezviz-code"
                type="password"
                className="settings-input"
                value={ezvizDraft.verification_code}
                placeholder={
                  ezvizMask?.configured
                    ? `已配置 ${ezvizMask.masked}，留空不覆盖原密文`
                    : "尚未配置，可粘贴设备验证码"
                }
                onChange={(event) =>
                  updateEzviz({
                    verification_code: event.target.value,
                  })
                }
                autoComplete="new-password"
                spellCheck={false}
              />
            </div>

            <div className="settings-field settings-field-wide">
              <label
                className="settings-label"
                htmlFor="settings-ezviz-stream"
              >
                码流路径
              </label>
              <div className="settings-inline-row">
                <input
                  id="settings-ezviz-stream"
                  type="text"
                  className="settings-input"
                  value={ezvizDraft.stream_path}
                  placeholder={SUB_STREAM_PATH}
                  onChange={(event) =>
                    updateEzviz({
                      stream_path: event.target.value,
                    })
                  }
                  spellCheck={false}
                  autoComplete="off"
                />
                <button
                  type="button"
                  className={`settings-quick-button ${
                    ezvizDraft.stream_path === SUB_STREAM_PATH
                      ? "settings-quick-button-active"
                      : ""
                  }`}
                  onClick={() =>
                    updateEzviz({
                      stream_path: SUB_STREAM_PATH,
                    })
                  }
                >
                  子码流
                </button>
                <button
                  type="button"
                  className={`settings-quick-button ${
                    ezvizDraft.stream_path === MAIN_STREAM_PATH
                      ? "settings-quick-button-active"
                      : ""
                  }`}
                  onClick={() =>
                    updateEzviz({
                      stream_path: MAIN_STREAM_PATH,
                    })
                  }
                >
                  主码流
                </button>
              </div>
              <span className="settings-hint">
                子码流 {SUB_STREAM_PATH}（低带宽 / 推荐）；主码流{" "}
                {MAIN_STREAM_PATH}（更高清但更耗带宽）。
              </span>
            </div>
          </div>

          {ezvizError ? (
            <div
              className="settings-alert settings-alert-error mt-3"
              role="alert"
            >
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span className="min-w-0 break-words">
                {ezvizError}
              </span>
            </div>
          ) : null}

          <TestFeedback
            result={ezvizTest}
            error={ezvizTestError}
          />

          <div className="settings-actions settings-actions-tight">
            <button
              type="button"
              className="settings-button settings-button-gold"
              onClick={() => {
                void handleSaveEzviz();
              }}
              disabled={savingSection !== null}
            >
              {savingEzviz ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Save className="h-3.5 w-3.5" />
              )}
              保存萤石配置
            </button>
            <button
              type="button"
              className="settings-button"
              onClick={() => {
                void handleTestEzviz();
              }}
              disabled={ezvizTesting || savingSection !== null}
            >
              {ezvizTesting ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Camera className="h-3.5 w-3.5" />
              )}
              测试拉流
            </button>
            <span className="settings-hint">
              测试拉流调用 POST /api/settings/test/ezviz，使用已保存的配置。
            </span>
          </div>
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <Mic className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">
            语音唤醒与 jingjing-voice TTS
          </h3>
        </div>
        <p className="settings-section-desc">
          读写 audio 分组。唤醒词、灵敏度与 TTS 引擎保存后热重载到音频管线
          与 TTS 服务。
        </p>
        <div className="settings-panel">
          <div className="settings-grid">
            <div className="settings-field settings-field-wide">
              <ToggleRow
                title="启用本地语音唤醒（audio.enabled）"
                hint="开启后按唤醒词唤醒并走本地 VAD/STT 管线；关闭时仍可手动点击说话。"
                checked={audioDraft.enabled}
                onChange={(next) =>
                  updateAudio({ enabled: next })
                }
              />
            </div>

            <div className="settings-field settings-field-wide">
              <span className="settings-label">唤醒词列表</span>
              <div className="settings-chip-list">
                {audioDraft.wake_words.length === 0 ? (
                  <span className="settings-hint">
                    暂无唤醒词
                  </span>
                ) : (
                  audioDraft.wake_words.map((word) => (
                    <span
                      key={word}
                      className="settings-chip"
                    >
                      {word}
                      <button
                        type="button"
                        className="settings-chip-remove"
                        onClick={() =>
                          handleRemoveWakeWord(word)
                        }
                        aria-label={`移除唤醒词 ${word}`}
                        title={`移除唤醒词 ${word}`}
                      >
                        <X className="h-3 w-3" />
                      </button>
                    </span>
                  ))
                )}
              </div>
              <div className="settings-inline-row">
                <input
                  type="text"
                  className="settings-input"
                  value={newWakeWord}
                  placeholder="输入新的唤醒词，例如：大肥鱼"
                  onChange={(event) =>
                    setNewWakeWord(event.target.value)
                  }
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      event.preventDefault();
                      handleAddWakeWord();
                    }
                  }}
                  maxLength={24}
                />
                <button
                  type="button"
                  className="settings-button"
                  onClick={handleAddWakeWord}
                >
                  <Plus className="h-3.5 w-3.5" />
                  添加
                </button>
              </div>
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-wake-sensitivity"
              >
                唤醒灵敏度
              </label>
              <input
                id="settings-wake-sensitivity"
                type="number"
                min={0}
                max={1}
                step={0.05}
                className="settings-input"
                value={audioDraft.wake_sensitivity}
                onChange={(event) =>
                  updateAudio({
                    wake_sensitivity: event.target.value,
                  })
                }
              />
              <span className="settings-hint">
                0 ~ 1，越高越容易误唤醒。
              </span>
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-stt-backend"
              >
                STT 引擎（stt_backend）
              </label>
              <select
                id="settings-stt-backend"
                className="settings-select"
                value={audioDraft.stt_backend}
                onChange={(event) =>
                  updateAudio({
                    stt_backend: event.target.value,
                  })
                }
              >
                {STT_BACKEND_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
              <span className="settings-hint">
                全部在 CPU 上运行；仅 openai_whisper_api 需要下面的 URL。
              </span>
            </div>

            <div className="settings-field settings-field-wide">
              <label
                className="settings-label"
                htmlFor="settings-stt-api-url"
              >
                Whisper HTTP 接口地址（stt_api_url）
              </label>
              <input
                id="settings-stt-api-url"
                type="url"
                className="settings-input"
                value={audioDraft.stt_api_url}
                placeholder="http://192.168.0.100:9000/v1/audio/transcriptions"
                onChange={(event) =>
                  updateAudio({
                    stt_api_url: event.target.value,
                  })
                }
                spellCheck={false}
                autoComplete="off"
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-followup-window"
              >
                免唤醒追问窗口（秒）
              </label>
              <input
                id="settings-followup-window"
                type="number"
                min={1}
                max={120}
                step={1}
                className="settings-input"
                value={audioDraft.followup_window_sec}
                onChange={(event) =>
                  updateAudio({
                    followup_window_sec: event.target.value,
                  })
                }
              />
              <span className="settings-hint">
                唤醒后在这段时间内无需再次说唤醒词。
              </span>
            </div>

            <div className="settings-field settings-field-wide">
              <ToggleRow
                title="启用语音播报（tts_enabled）"
                hint="关闭后仅以文字气泡回复，不合成语音。"
                checked={audioDraft.tts_enabled}
                onChange={(next) =>
                  updateAudio({ tts_enabled: next })
                }
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-tts-provider"
              >
                TTS 引擎
              </label>
              <select
                id="settings-tts-provider"
                className="settings-select"
                value={audioDraft.tts_provider}
                onChange={(event) =>
                  updateAudio({
                    tts_provider: event.target.value,
                  })
                }
              >
                {TTS_PROVIDER_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
              <span className="settings-hint">
                首选 jingjing-voice Breeze TTS 2；edge_tts 为零显存保底，
                disabled 则只回复文字。
              </span>
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-jingjing-ref"
              >
                参考母带（jingjing_default_ref）
              </label>
              <select
                id="settings-jingjing-ref"
                className="settings-select"
                value={audioDraft.jingjing_default_ref}
                onChange={(event) =>
                  updateAudio({
                    jingjing_default_ref: event.target.value,
                  })
                }
              >
                {JINGJING_REF_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
            </div>

            <div className="settings-field settings-field-wide">
              <label
                className="settings-label"
                htmlFor="settings-tts-base-url"
              >
                Breeze 服务地址
              </label>
              <input
                id="settings-tts-base-url"
                type="url"
                className="settings-input"
                value={audioDraft.tts_base_url}
                placeholder="http://192.168.0.x:8772/v1/audio/speech"
                onChange={(event) =>
                  updateAudio({
                    tts_base_url: event.target.value,
                  })
                }
                spellCheck={false}
                autoComplete="off"
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-cfg-scale"
              >
                jingjing_cfg_scale
              </label>
              <input
                id="settings-cfg-scale"
                type="number"
                min={0.5}
                max={2}
                step={0.1}
                className="settings-input"
                value={audioDraft.jingjing_cfg_scale}
                onChange={(event) =>
                  updateAudio({
                    jingjing_cfg_scale: event.target.value,
                  })
                }
              />
              <span
                className={`settings-hint ${
                  ttsCfgScaleInvalid
                    ? "settings-hint-error"
                    : ""
                }`}
              >
                严格限制在 0.5 ~ 2.0；严禁 ≥ 4，实测会拉偏音色。当前值
                {ttsCfgScaleInvalid ? "不在允许范围内" : "合法"}。
              </span>
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-echo-gate"
              >
                回声门控（echo_gate_ms）
              </label>
              <input
                id="settings-echo-gate"
                type="number"
                min={0}
                step={50}
                className="settings-input"
                value={audioDraft.echo_gate_ms}
                onChange={(event) =>
                  updateAudio({
                    echo_gate_ms: event.target.value,
                  })
                }
              />
              <span className="settings-hint">
                TTS 播报结束后的静音尾音窗口，防止自我唤醒。
              </span>
            </div>

            <div className="settings-field settings-field-wide">
              <label
                className="settings-label"
                htmlFor="settings-tts-fallback"
              >
                5090 关机降级策略
              </label>
              <select
                id="settings-tts-fallback"
                className="settings-select"
                value={audioDraft.tts_fallback_provider}
                onChange={(event) =>
                  updateAudio({
                    tts_fallback_provider: event.target.value,
                  })
                }
              >
                {TTS_FALLBACK_OPTIONS.map((option) => (
                  <option key={option.value} value={option.value}>
                    {option.label}
                  </option>
                ))}
              </select>
              <span className="settings-hint">
                1.5 秒连接超时 + 60 秒熔断；到期自动半开试探，白天恢复鲸鱼娘声线。
              </span>
            </div>

            <div className="settings-field settings-field-wide">
              <ToggleRow
                title="摄像头喇叭喊话（ezviz_speaker_enabled）"
                hint="仅在 SDK / Windows Bridge 模式且已开启时生效；RTSP-only 会静默跳过。"
                checked={audioDraft.ezviz_speaker_enabled}
                onChange={(next) =>
                  updateAudio({
                    ezviz_speaker_enabled: next,
                  })
                }
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-tts-voice"
              >
                Edge-TTS 声线（edge_tts_voice）
              </label>
              <input
                id="settings-tts-voice"
                type="text"
                className="settings-input"
                value={audioDraft.edge_tts_voice}
                placeholder="zh-CN-XiaoyiNeural"
                onChange={(event) =>
                  updateAudio({
                    edge_tts_voice: event.target.value,
                  })
                }
                spellCheck={false}
                autoComplete="off"
              />
            </div>
          </div>

          {audioError ? (
            <div
              className="settings-alert settings-alert-error mt-3"
              role="alert"
            >
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span className="min-w-0 break-words">
                {audioError}
              </span>
            </div>
          ) : null}

          <TestFeedback result={ttsTest} error={ttsTestError} />

          <div className="settings-actions settings-actions-tight">
            <button
              type="button"
              className="settings-button settings-button-gold"
              onClick={() => {
                void handleSaveAudio();
              }}
              disabled={savingSection !== null}
            >
              {savingAudio ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Save className="h-3.5 w-3.5" />
              )}
              保存语音与音频配置
            </button>
            <button
              type="button"
              className="settings-button"
              onClick={() => {
                void handleTestTts();
              }}
              disabled={ttsTesting || savingSection !== null}
            >
              {ttsTesting ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Mic className="h-3.5 w-3.5" />
              )}
              测试语音并试听
            </button>
            <span className="settings-hint">
              调用 POST /api/settings/test/tts，成功后会直接用
              audioPlayer 试听并驱动小鲸鱼口型；同时显示实际引擎与降级状态。
            </span>
          </div>
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <Eye className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">
            视觉感知与隐私勿扰
          </h3>
        </div>
        <p className="settings-section-desc">
          读写 vision 分组。采样帧仅在内存流转，隐私勿扰时段内不触发视觉
          关怀与主动搭话。
        </p>
        <div className="settings-panel">
          <div className="settings-grid">
            <div className="settings-field settings-field-wide">
              <ToggleRow
                title="启用视觉感知"
                hint="开启后按采样间隔在内存做在位检测与 VLM 语义摘要。"
                checked={visionDraft.enabled}
                onChange={(next) =>
                  updateVision({ enabled: next })
                }
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-vision-interval"
              >
                采样间隔（秒）
              </label>
              <input
                id="settings-vision-interval"
                type="number"
                min={0.1}
                step={0.5}
                className="settings-input"
                value={visionDraft.sample_interval_sec}
                onChange={(event) =>
                  updateVision({
                    sample_interval_sec: event.target.value,
                  })
                }
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-vision-sit"
              >
                久坐提醒（分钟）
              </label>
              <input
                id="settings-vision-sit"
                type="number"
                min={0}
                step={1}
                className="settings-input"
                value={visionDraft.sit_remind_minutes}
                onChange={(event) =>
                  updateVision({
                    sit_remind_minutes: event.target.value,
                  })
                }
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-vision-cooldown"
              >
                同类关怀冷却（分钟）
              </label>
              <input
                id="settings-vision-cooldown"
                type="number"
                min={0}
                step={1}
                className="settings-input"
                value={visionDraft.cooldown_minutes}
                onChange={(event) =>
                  updateVision({
                    cooldown_minutes: event.target.value,
                  })
                }
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-vision-quiet-start"
              >
                隐私勿扰开始
              </label>
              <input
                id="settings-vision-quiet-start"
                type="time"
                className="settings-input"
                value={visionDraft.privacy_quiet_start}
                onChange={(event) =>
                  updateVision({
                    privacy_quiet_start: event.target.value,
                  })
                }
              />
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-vision-quiet-end"
              >
                隐私勿扰结束
              </label>
              <input
                id="settings-vision-quiet-end"
                type="time"
                className="settings-input"
                value={visionDraft.privacy_quiet_end}
                onChange={(event) =>
                  updateVision({
                    privacy_quiet_end: event.target.value,
                  })
                }
              />
            </div>
          </div>

          {visionError ? (
            <div
              className="settings-alert settings-alert-error mt-3"
              role="alert"
            >
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span className="min-w-0 break-words">
                {visionError}
              </span>
            </div>
          ) : null}

          <div className="settings-actions settings-actions-tight">
            <button
              type="button"
              className="settings-button settings-button-gold"
              onClick={() => {
                void handleSaveVision();
              }}
              disabled={savingSection !== null}
            >
              {savingVision ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Save className="h-3.5 w-3.5" />
              )}
              保存视觉与隐私配置
            </button>
          </div>
        </div>
      </section>
    </div>
  );
}

export default MediaEzvizTab;
