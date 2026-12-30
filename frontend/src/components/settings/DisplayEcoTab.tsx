import type { ChangeEvent } from "react";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  Film,
  Gauge,
  Image as ImageIcon,
  Loader2,
  Monitor,
  RefreshCw,
  Save,
  Sparkles,
  Upload,
} from "lucide-react";

import { apiClient, getErrorMessage } from "../../services/apiClient";
import { useAppStore } from "../../store/useAppStore";
import { useSettingsStore } from "../../store/useSettingsStore";
import type {
  AssetsListResponse,
  DisplayEcoSettings,
  Live2dBgType,
  RenderMode,
} from "../../types/protocol";

const FPS_OPTIONS: readonly number[] = [24, 30, 60];

const MODE_OPTIONS: ReadonlyArray<{
  value: RenderMode;
  label: string;
}> = [
  { value: "live2d", label: "Live2D" },
  { value: "minimal", label: "极简" },
];

const BG_TYPE_OPTIONS: ReadonlyArray<{
  value: Live2dBgType;
  label: string;
  hint: string;
}> = [
  {
    value: "image_fx",
    label: "概念图 + 特效",
    hint: "静态日/夜概念图叠加动态氛围特效与鼠标视差",
  },
  {
    value: "video",
    label: "循环视频",
    hint: "日/夜背景使用循环视频，适合更沉浸的航海氛围",
  },
];

const IMAGE_PATTERN = /\.(png|jpe?g|webp)$/i;
const VIDEO_PATTERN = /\.(mp4|webm)$/i;

function basename(path: string): string {
  const segments = path.split("/");
  return segments[segments.length - 1] ?? path;
}

function withCurrentOption(
  options: readonly string[],
  current: string | null,
): string[] {
  if (!current || current.length === 0) {
    return [...options];
  }
  return options.includes(current)
    ? [...options]
    : [current, ...options];
}

function toNonNegativeInteger(value: string): number {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) {
    return 0;
  }
  return Math.max(0, Math.round(parsed));
}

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

export function DisplayEcoTab() {
  const settings = useSettingsStore((state) => state.settings);
  const saveSection = useSettingsStore((state) => state.saveSection);
  const saving = useSettingsStore(
    (state) => state.savingSection === "display_eco",
  );
  const setRenderMode = useAppStore((state) => state.setRenderMode);
  const showToast = useAppStore((state) => state.showToast);

  const [draft, setDraft] = useState<DisplayEcoSettings | null>(
    () => settings?.display_eco ?? null,
  );
  const [assets, setAssets] = useState<AssetsListResponse | null>(
    null,
  );
  const [assetsLoading, setAssetsLoading] = useState(false);
  const [assetsError, setAssetsError] = useState<string | null>(
    null,
  );
  const [uploading, setUploading] = useState<
    "background" | "live2d" | null
  >(null);
  const [saveError, setSaveError] = useState<string | null>(null);

  const backgroundInputRef = useRef<HTMLInputElement | null>(
    null,
  );
  const live2dInputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    if (settings?.display_eco) {
      setDraft(settings.display_eco);
    }
  }, [settings?.display_eco]);

  const loadAssets = useCallback(async (): Promise<void> => {
    setAssetsLoading(true);
    setAssetsError(null);
    try {
      const response = await apiClient.getAssetsList();
      setAssets(response);
    } catch (error) {
      setAssetsError(getErrorMessage(error));
    } finally {
      setAssetsLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadAssets();
  }, [loadAssets]);

  const backgroundOptions = useMemo(
    () => assets?.backgrounds ?? [],
    [assets],
  );
  const imageOptions = useMemo(
    () => backgroundOptions.filter((path) => IMAGE_PATTERN.test(path)),
    [backgroundOptions],
  );
  const videoOptions = useMemo(
    () => backgroundOptions.filter((path) => VIDEO_PATTERN.test(path)),
    [backgroundOptions],
  );
  const live2dOptions = useMemo(
    () => assets?.live2d ?? [],
    [assets],
  );

  const updateDraft = (patch: Partial<DisplayEcoSettings>): void => {
    setDraft((current) =>
      current ? { ...current, ...patch } : current,
    );
  };

  const handleBackgroundUpload = async (
    file: File,
  ): Promise<void> => {
    setUploading("background");
    try {
      const result = await apiClient.uploadAsset("live2d", file);
      await loadAssets();
      if (result.path) {
        const isVideo =
          VIDEO_PATTERN.test(result.filename) ||
          VIDEO_PATTERN.test(result.path);
        updateDraft(
          isVideo
            ? { live2d_bg_video_day: result.path }
            : { live2d_bg_day: result.path },
        );
      }
      showToast(`背景素材 ${result.filename} 已上传`, "success");
    } catch (error) {
      showToast(getErrorMessage(error), "error");
    } finally {
      setUploading(null);
    }
  };

  const handleLive2dZipUpload = async (
    file: File,
  ): Promise<void> => {
    setUploading("live2d");
    try {
      const result = await apiClient.uploadAsset("live2d", file);
      await loadAssets();
      const uploadedModel = result.model3_json?.[0];
      if (uploadedModel) {
        updateDraft({ active_live2d_model: uploadedModel });
      }
      showToast(`Live2D 模型包 ${result.filename} 已解压导入`, "success");
    } catch (error) {
      showToast(getErrorMessage(error), "error");
    } finally {
      setUploading(null);
    }
  };

  const handleBackgroundInputChange = (
    event: ChangeEvent<HTMLInputElement>,
  ): void => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (file) {
      void handleBackgroundUpload(file);
    }
  };

  const handleLive2dInputChange = (
    event: ChangeEvent<HTMLInputElement>,
  ): void => {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (file) {
      void handleLive2dZipUpload(file);
    }
  };

  const handleSave = async (): Promise<void> => {
    if (!draft) {
      return;
    }
    setSaveError(null);
    const ok = await saveSection("display_eco", {
      render_mode: draft.render_mode,
      active_live2d_model: draft.active_live2d_model,
      live2d_bg_type: draft.live2d_bg_type,
      live2d_bg_day: draft.live2d_bg_day,
      live2d_bg_night: draft.live2d_bg_night,
      live2d_bg_video_day: draft.live2d_bg_video_day,
      live2d_bg_video_night: draft.live2d_bg_video_night,
      live2d_bg_fx_enabled: draft.live2d_bg_fx_enabled,
      live2d_bg_parallax: draft.live2d_bg_parallax,
      target_fps: draft.target_fps,
      eco_auto_enabled: draft.eco_auto_enabled,
      eco_hidden_delay_sec: draft.eco_hidden_delay_sec,
      eco_idle_timeout_min: draft.eco_idle_timeout_min,
      eco_away_timeout_min: draft.eco_away_timeout_min,
    });
    if (!ok) {
      const message =
        useSettingsStore.getState().error ??
        "保存显示与节能配置失败";
      setSaveError(message);
      showToast("保存显示与节能配置失败", "error");
      return;
    }
    setRenderMode(draft.render_mode);
    showToast("显示与节能配置已保存并热生效", "success");
  };

  if (!draft) {
    return (
      <p className="settings-hint">
        正在读取显示与节能配置…
      </p>
    );
  }

  const isVideoBackground = draft.live2d_bg_type === "video";
  const dayOptions = withCurrentOption(
    isVideoBackground ? videoOptions : imageOptions,
    isVideoBackground
      ? draft.live2d_bg_video_day
      : draft.live2d_bg_day,
  );
  const nightOptions = withCurrentOption(
    isVideoBackground ? videoOptions : imageOptions,
    isVideoBackground
      ? draft.live2d_bg_video_night
      : draft.live2d_bg_night,
  );

  return (
    <div className="settings-tab-panel">
      <section className="settings-section">
        <div className="settings-section-head">
          <Monitor className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">渲染模式</h3>
        </div>
        <p className="settings-section-desc">
          仅提供 Live2D 与极简对话两种模式。极简模式会完全关闭
          Live2D 渲染，仅保留静态背景与对话界面。
        </p>
        <div
          className="settings-segmented"
          role="group"
          aria-label="渲染模式"
        >
          {MODE_OPTIONS.map((option) => (
            <button
              key={option.value}
              type="button"
              className={`settings-segment ${
                draft.render_mode === option.value
                  ? "settings-segment-active"
                  : ""
              }`}
              onClick={() =>
                updateDraft({ render_mode: option.value })
              }
              aria-pressed={draft.render_mode === option.value}
            >
              {option.label}
            </button>
          ))}
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <Sparkles className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">
            Live2D 模型与动态背景
          </h3>
        </div>
        <p className="settings-section-desc">
          素材列表来自 GET /api/assets/list，模型包与背景文件会完整保留
          原始目录结构。
        </p>
        <div className="settings-panel">
          <div className="settings-grid">
            <div className="settings-field settings-field-wide">
              <label
                className="settings-label"
                htmlFor="settings-live2d-model"
              >
                当前 Live2D 模型
              </label>
              <select
                id="settings-live2d-model"
                className="settings-select"
                value={draft.active_live2d_model ?? ""}
                onChange={(event) =>
                  updateDraft({
                    active_live2d_model:
                      event.target.value === ""
                        ? null
                        : event.target.value,
                  })
                }
              >
                <option value="">
                  自动（默认优先 DeepSeek免费公皮）
                </option>
                {withCurrentOption(
                  live2dOptions,
                  draft.active_live2d_model,
                ).map((path) => (
                  <option key={path} value={path}>
                    {basename(path)}
                  </option>
                ))}
              </select>
              <span className="settings-hint">
                保存后立即热切换渲染器；未选择的模型文件不会被修改或删除。
              </span>
            </div>

            <div className="settings-field settings-field-wide">
              <span className="settings-label">动态背景类型</span>
              <div
                className="settings-bg-options"
                role="group"
                aria-label="动态背景类型"
              >
                {BG_TYPE_OPTIONS.map((option) => (
                  <button
                    key={option.value}
                    type="button"
                    className={`settings-bg-option ${
                      draft.live2d_bg_type === option.value
                        ? "settings-bg-option-active"
                        : ""
                    }`}
                    onClick={() =>
                      updateDraft({
                        live2d_bg_type: option.value,
                      })
                    }
                    aria-pressed={
                      draft.live2d_bg_type === option.value
                    }
                  >
                    {option.value === "video" ? (
                      <Film className="h-4 w-4 text-gold" />
                    ) : (
                      <ImageIcon className="h-4 w-4 text-gold" />
                    )}
                    <span className="min-w-0 text-left">
                      <span className="block text-[12px] font-medium text-cream/90">
                        {option.label}
                      </span>
                      <span className="block text-[11px] leading-snug text-cream/45">
                        {option.hint}
                      </span>
                    </span>
                  </button>
                ))}
              </div>
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-bg-day"
              >
                {isVideoBackground
                  ? "日间循环视频"
                  : "日间背景图"}
              </label>
              <select
                id="settings-bg-day"
                className="settings-select"
                value={
                  isVideoBackground
                    ? draft.live2d_bg_video_day ?? ""
                    : draft.live2d_bg_day ?? ""
                }
                onChange={(event) =>
                  updateDraft(
                    isVideoBackground
                      ? {
                          live2d_bg_video_day:
                            event.target.value === ""
                              ? null
                              : event.target.value,
                        }
                      : {
                          live2d_bg_day:
                            event.target.value === ""
                              ? null
                              : event.target.value,
                        },
                  )
                }
              >
                <option value="">（未设置）</option>
                {dayOptions.map((path) => (
                  <option key={path} value={path}>
                    {basename(path)}
                  </option>
                ))}
              </select>
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-bg-night"
              >
                {isVideoBackground
                  ? "夜间循环视频"
                  : "夜间背景图"}
              </label>
              <select
                id="settings-bg-night"
                className="settings-select"
                value={
                  isVideoBackground
                    ? draft.live2d_bg_video_night ?? ""
                    : draft.live2d_bg_night ?? ""
                }
                onChange={(event) =>
                  updateDraft(
                    isVideoBackground
                      ? {
                          live2d_bg_video_night:
                            event.target.value === ""
                              ? null
                              : event.target.value,
                        }
                      : {
                          live2d_bg_night:
                            event.target.value === ""
                              ? null
                              : event.target.value,
                        },
                  )
                }
              >
                <option value="">（未设置）</option>
                {nightOptions.map((path) => (
                  <option key={path} value={path}>
                    {basename(path)}
                  </option>
                ))}
              </select>
            </div>

            <div className="settings-field settings-field-wide">
              <ToggleRow
                title="动态氛围特效"
                hint="在概念图上叠加呼吸光晕、星点与鲸鱼气泡等氛围特效。"
                checked={draft.live2d_bg_fx_enabled}
                onChange={(next) =>
                  updateDraft({ live2d_bg_fx_enabled: next })
                }
              />
            </div>

            <div className="settings-field settings-field-wide">
              <ToggleRow
                title="鼠标视差"
                hint="背景跟随鼠标产生轻微视差位移，关闭后背景完全静止以节省算力。"
                checked={draft.live2d_bg_parallax}
                onChange={(next) =>
                  updateDraft({ live2d_bg_parallax: next })
                }
              />
            </div>
          </div>

          <div className="settings-upload-row">
            <input
              ref={backgroundInputRef}
              type="file"
              accept=".png,.jpg,.jpeg,.webp,.mp4,.webm"
              className="hidden"
              onChange={handleBackgroundInputChange}
            />
            <input
              ref={live2dInputRef}
              type="file"
              accept=".zip"
              className="hidden"
              onChange={handleLive2dInputChange}
            />
            <button
              type="button"
              className="settings-button"
              onClick={() => backgroundInputRef.current?.click()}
              disabled={uploading !== null}
            >
              {uploading === "background" ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Upload className="h-3.5 w-3.5" />
              )}
              上传背景图 / 视频
            </button>
            <button
              type="button"
              className="settings-button"
              onClick={() => live2dInputRef.current?.click()}
              disabled={uploading !== null}
            >
              {uploading === "live2d" ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Upload className="h-3.5 w-3.5" />
              )}
              上传 Live2D .zip
            </button>
            <button
              type="button"
              className="settings-button settings-button-ghost"
              onClick={() => {
                void loadAssets();
              }}
              disabled={assetsLoading}
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${
                  assetsLoading ? "animate-spin" : ""
                }`}
              />
              刷新素材
            </button>
          </div>

          {assetsError ? (
            <div className="settings-alert settings-alert-error mt-3">
              <span>素材列表读取失败：{assetsError}</span>
            </div>
          ) : null}
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <Gauge className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">帧率上限</h3>
        </div>
        <p className="settings-section-desc">
          限制 Live2D 渲染循环的最高帧率；节能休眠时渲染会真正停止到
          0 FPS。
        </p>
        <div
          className="settings-segmented"
          role="group"
          aria-label="帧率上限"
        >
          {FPS_OPTIONS.map((fps) => (
            <button
              key={fps}
              type="button"
              className={`settings-segment ${
                draft.target_fps === fps
                  ? "settings-segment-active"
                  : ""
              }`}
              onClick={() => updateDraft({ target_fps: fps })}
              aria-pressed={draft.target_fps === fps}
            >
              {fps} fps
            </button>
          ))}
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <Sparkles className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">自动节能</h3>
        </div>
        <p className="settings-section-desc">
          四重自动节能：总开关、切页延迟、无操作超时与萤石离座超时。任一
          条件触发后会停止 requestAnimationFrame 并向后台同步 eco_sleep。
        </p>
        <div className="settings-panel">
          <ToggleRow
            title="自动节能总开关"
            hint="关闭后仅保留手动节能按钮，不会因切页/无操作/离座自动休眠。"
            checked={draft.eco_auto_enabled}
            onChange={(next) =>
              updateDraft({ eco_auto_enabled: next })
            }
          />
          <div className="settings-grid mt-3">
            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-eco-hidden"
              >
                切页延迟（秒）
              </label>
              <input
                id="settings-eco-hidden"
                type="number"
                min={0}
                step={1}
                className="settings-input"
                value={draft.eco_hidden_delay_sec}
                disabled={!draft.eco_auto_enabled}
                onChange={(event) =>
                  updateDraft({
                    eco_hidden_delay_sec: toNonNegativeInteger(
                      event.target.value,
                    ),
                  })
                }
              />
              <span className="settings-hint">
                标签页切到后台多少秒后进入节能休眠。
              </span>
            </div>
            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-eco-idle"
              >
                无操作超时（分钟）
              </label>
              <input
                id="settings-eco-idle"
                type="number"
                min={0}
                step={1}
                className="settings-input"
                value={draft.eco_idle_timeout_min}
                disabled={!draft.eco_auto_enabled}
                onChange={(event) =>
                  updateDraft({
                    eco_idle_timeout_min: toNonNegativeInteger(
                      event.target.value,
                    ),
                  })
                }
              />
              <span className="settings-hint">
                鼠标、键盘与触摸均无操作多少分钟后休眠。
              </span>
            </div>
            <div className="settings-field settings-field-wide">
              <label
                className="settings-label"
                htmlFor="settings-eco-away"
              >
                萤石离座超时（分钟）
              </label>
              <input
                id="settings-eco-away"
                type="number"
                min={0}
                step={1}
                className="settings-input"
                value={draft.eco_away_timeout_min}
                disabled={!draft.eco_auto_enabled}
                onChange={(event) =>
                  updateDraft({
                    eco_away_timeout_min: toNonNegativeInteger(
                      event.target.value,
                    ),
                  })
                }
              />
              <span className="settings-hint">
                萤石视觉判定人离开超过多少分钟后进入节能休眠，回到座位自动
                唤醒。
              </span>
            </div>
          </div>
        </div>
      </section>

      {saveError ? (
        <div
          className="settings-alert settings-alert-error"
          role="alert"
        >
          <span>{saveError}</span>
        </div>
      ) : null}

      <div className="settings-actions">
        <button
          type="button"
          className="settings-button settings-button-gold"
          onClick={() => {
            void handleSave();
          }}
          disabled={saving}
        >
          {saving ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : (
            <Save className="h-3.5 w-3.5" />
          )}
          保存并热生效
        </button>
        <span className="settings-hint">
          保存调用 PUT /api/settings/display_eco，渲染器、动态背景与节能
          控制器立即热生效。
        </span>
      </div>
    </div>
  );
}

export default DisplayEcoTab;
