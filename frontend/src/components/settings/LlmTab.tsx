import { useEffect, useRef, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  Eye,
  EyeOff,
  Link2,
  Loader2,
  RefreshCw,
  Save,
  SlidersHorizontal,
  Sparkles,
} from "lucide-react";

import { apiClient, getErrorMessage } from "../../services/apiClient";
import { useAppStore } from "../../store/useAppStore";
import { useSettingsStore } from "../../store/useSettingsStore";
import type {
  LlmModelsRequest,
  LlmSettings,
  LlmSettingsUpdate,
  SettingsTestResponse,
} from "../../types/protocol";

interface LlmFormState {
  base_url: string;
  api_key: string;
  chat_model: string;
  vision_model: string;
  temperature: string;
  max_context_messages: string;
}

interface ModelsStatus {
  text: string;
  tone: "info" | "error";
}

const EMPTY_FORM: LlmFormState = {
  base_url: "",
  api_key: "",
  chat_model: "",
  vision_model: "",
  temperature: "0.7",
  max_context_messages: "20",
};

function formFromSettings(
  settings: LlmSettings | null | undefined,
): LlmFormState {
  if (!settings) {
    return { ...EMPTY_FORM };
  }
  return {
    base_url: settings.base_url,
    api_key: "",
    chat_model: settings.chat_model,
    vision_model: settings.vision_model,
    temperature: String(settings.temperature),
    max_context_messages: String(settings.max_context_messages),
  };
}

export function LlmTab() {
  const settings = useSettingsStore((state) => state.settings);
  const saveSection = useSettingsStore((state) => state.saveSection);
  const saving = useSettingsStore(
    (state) => state.savingSection === "llm",
  );
  const showToast = useAppStore((state) => state.showToast);

  const [form, setForm] = useState<LlmFormState>(() =>
    formFromSettings(settings?.llm),
  );
  const [showApiKey, setShowApiKey] = useState(false);
  const [validateError, setValidateError] = useState<string | null>(
    null,
  );
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] =
    useState<SettingsTestResponse | null>(null);
  const [testError, setTestError] = useState<string | null>(null);
  const [models, setModels] = useState<string[]>([]);
  const [modelsLoading, setModelsLoading] = useState(false);
  const [modelsStatus, setModelsStatus] =
    useState<ModelsStatus | null>(null);
  const [chatModelMode, setChatModelMode] = useState<
    "select" | "manual"
  >("select");
  const autoFetchedRef = useRef(false);

  useEffect(() => {
    setForm(formFromSettings(settings?.llm));
  }, [settings?.llm]);

  const updateForm = (patch: Partial<LlmFormState>): void => {
    setForm((current) => ({ ...current, ...patch }));
  };

  const fetchModels = async (silent: boolean): Promise<void> => {
    const baseUrl = form.base_url.trim();
    if (!baseUrl) {
      if (!silent) {
        setModelsStatus({
          text: "请先填写 Base URL。",
          tone: "error",
        });
      }
      return;
    }
    setModelsLoading(true);
    if (!silent) {
      setModelsStatus(null);
    }
    const payload: LlmModelsRequest = { base_url: baseUrl };
    const apiKey = form.api_key.trim();
    if (apiKey) {
      payload.api_key = apiKey;
    }
    try {
      const result = await apiClient.fetchLlmModels(payload);
      if (result.ok) {
        setModels(result.models);
        setModelsStatus({
          text:
            result.message ||
            `已获取 ${result.models.length} 个可用模型`,
          tone: "info",
        });
      } else {
        setModelsStatus({
          text: result.message || "模型列表拉取失败。",
          tone: "error",
        });
      }
    } catch (error) {
      setModelsStatus({
        text: `模型列表拉取失败：${getErrorMessage(error)}`,
        tone: "error",
      });
    } finally {
      setModelsLoading(false);
    }
  };

  useEffect(() => {
    if (autoFetchedRef.current) {
      return;
    }
    if (!form.base_url.trim()) {
      return;
    }
    autoFetchedRef.current = true;
    void fetchModels(true);
  }, []);

  const handleSave = async (): Promise<void> => {
    setValidateError(null);
    const temperature = Number(form.temperature);
    const maxContextMessages = Number(form.max_context_messages);
    if (
      !Number.isFinite(temperature) ||
      temperature < 0 ||
      temperature > 2
    ) {
      setValidateError("Temperature 必须在 0 ~ 2 之间。");
      return;
    }
    if (
      !Number.isInteger(maxContextMessages) ||
      maxContextMessages < 1 ||
      maxContextMessages > 200
    ) {
      setValidateError(
        "最大上下文消息数必须是 1 ~ 200 之间的整数。",
      );
      return;
    }

    const payload: LlmSettingsUpdate = {
      base_url: form.base_url.trim(),
      chat_model: form.chat_model.trim(),
      vision_model: form.vision_model.trim(),
      temperature,
      max_context_messages: maxContextMessages,
    };
    const apiKey = form.api_key.trim();
    if (apiKey.length > 0) {
      // 留空时不发送该字段，后端不会覆盖已加密保存的原密钥。
      payload.api_key = apiKey;
    }

    const ok = await saveSection("llm", payload);
    if (!ok) {
      showToast("保存大模型配置失败", "error");
      return;
    }
    setForm((current) => ({ ...current, api_key: "" }));
    showToast("大模型配置已保存并热重载", "success");
  };

  const handleTest = async (): Promise<void> => {
    setTesting(true);
    setTestError(null);
    setTestResult(null);
    try {
      const result = await apiClient.testSettings("llm");
      setTestResult(result);
    } catch (error) {
      setTestError(getErrorMessage(error));
    } finally {
      setTesting(false);
    }
  };

  const apiKeyConfigured = settings?.llm.api_key.configured ?? false;
  const apiKeyMasked = settings?.llm.api_key.masked ?? "";
  const chatModelOptions = [...models];
  if (
    form.chat_model &&
    !chatModelOptions.includes(form.chat_model)
  ) {
    chatModelOptions.unshift(form.chat_model);
  }
  const visionModelOptions = models.filter(
    (model) => model !== "follow_active",
  );
  const visionFallback =
    form.vision_model &&
    form.vision_model !== "follow_active" &&
    !visionModelOptions.includes(form.vision_model)
      ? form.vision_model
      : null;

  return (
    <div className="settings-tab-panel">
      <section className="settings-section">
        <div className="settings-section-head">
          <Link2 className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">
            服务地址与 API Key
          </h3>
        </div>
        <p className="settings-section-desc">
          兼容 OpenAI Chat Completions 协议的本地或远程网关，例如
          llama.cpp / LM Studio / llama-swap。
        </p>
        <div className="settings-panel">
          <div className="settings-grid">
            <div className="settings-field settings-field-wide">
              <label
                className="settings-label"
                htmlFor="settings-llm-base-url"
              >
                Base URL
              </label>
              <input
                id="settings-llm-base-url"
                type="url"
                className="settings-input"
                value={form.base_url}
                placeholder="http://192.168.0.58:1234/v1"
                onChange={(event) =>
                  updateForm({ base_url: event.target.value })
                }
                spellCheck={false}
                autoComplete="off"
              />
              <span className="settings-hint">
                需包含 /v1 前缀，连通测试会请求 {"{base_url}"}/models。
              </span>
            </div>

            <div className="settings-field settings-field-wide">
              <label
                className="settings-label"
                htmlFor="settings-llm-api-key"
              >
                API Key
              </label>
              <div className="settings-input-group">
                <input
                  id="settings-llm-api-key"
                  type={showApiKey ? "text" : "password"}
                  className="settings-input"
                  value={form.api_key}
                  placeholder={
                    apiKeyConfigured
                      ? `已配置 ${apiKeyMasked}，留空保存不会覆盖原密文`
                      : "尚未配置，可粘贴 API Key"
                  }
                  onChange={(event) =>
                    updateForm({ api_key: event.target.value })
                  }
                  autoComplete="new-password"
                  spellCheck={false}
                />
                <button
                  type="button"
                  className="settings-icon-button"
                  onClick={() => setShowApiKey((value) => !value)}
                  aria-label={
                    showApiKey ? "隐藏 API Key" : "显示 API Key"
                  }
                  title={showApiKey ? "隐藏 API Key" : "显示 API Key"}
                >
                  {showApiKey ? (
                    <EyeOff className="h-4 w-4" />
                  ) : (
                    <Eye className="h-4 w-4" />
                  )}
                </button>
              </div>
              <span className="settings-hint">
                {apiKeyConfigured
                  ? `后端已配置密钥：${apiKeyMasked}（脱敏显示）。`
                  : "后端尚未配置 API Key。"}
                此处留空并保存时不会发送 api_key 字段，不会覆盖原密文。
              </span>
            </div>
          </div>
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <Sparkles className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">模型选择</h3>
        </div>
        <p className="settings-section-desc">
          对话模型与视觉模型可分别指定；视觉模型支持跟随当前激活模型。
        </p>
        <div className="settings-panel">
          <div
            className="settings-inline-row"
            style={{ marginBottom: 12 }}
          >
            <button
              type="button"
              className="settings-quick-button"
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
              }}
              onClick={() => {
                void fetchModels(false);
              }}
              disabled={modelsLoading || !form.base_url.trim()}
              title="从上游 /models 拉取可用模型"
            >
              {modelsLoading ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <RefreshCw className="h-3.5 w-3.5" />
              )}
              刷新列表
            </button>
            {modelsLoading ? (
              <span className="settings-hint">正在拉取模型列表…</span>
            ) : modelsStatus ? (
              <span
                className="settings-hint"
                role="status"
                style={
                  modelsStatus.tone === "error"
                    ? { color: "rgba(255, 160, 160, 0.92)" }
                    : undefined
                }
              >
                {modelsStatus.text}
              </span>
            ) : (
              <span className="settings-hint">
                {form.base_url.trim()
                  ? "打开本页时会自动拉取；上游离线时可手动输入。"
                  : "请先填写 Base URL，再拉取模型列表。"}
              </span>
            )}
          </div>
          <div className="settings-grid">
            <div className="settings-field">
              <div
                className="settings-inline-row"
                style={{ justifyContent: "space-between" }}
              >
                <label
                  className="settings-label"
                  htmlFor="settings-llm-chat-model"
                >
                  对话模型（chat_model）
                </label>
                <button
                  type="button"
                  className="settings-quick-button"
                  onClick={() =>
                    setChatModelMode((mode) =>
                      mode === "select" ? "manual" : "select",
                    )
                  }
                  title={
                    chatModelMode === "select"
                      ? "切换为手动输入模型 ID"
                      : "切换为从模型列表选择"
                  }
                >
                  {chatModelMode === "select" ? "手动输入" : "下拉选择"}
                </button>
              </div>
              {chatModelMode === "select" ? (
                <select
                  id="settings-llm-chat-model"
                  className="settings-select"
                  value={form.chat_model}
                  onChange={(event) =>
                    updateForm({ chat_model: event.target.value })
                  }
                >
                  {!form.chat_model ? (
                    <option value="">请选择模型</option>
                  ) : null}
                  {chatModelOptions.map((model) => (
                    <option key={model} value={model}>
                      {model}
                      {model === form.chat_model &&
                      !models.includes(model)
                        ? "（当前配置）"
                        : ""}
                    </option>
                  ))}
                </select>
              ) : (
                <input
                  id="settings-llm-chat-model"
                  type="text"
                  className="settings-input"
                  value={form.chat_model}
                  placeholder="glm-5.3-flash / deepseek-v4.1-1214"
                  onChange={(event) =>
                    updateForm({ chat_model: event.target.value })
                  }
                  spellCheck={false}
                  autoComplete="off"
                />
              )}
              <span className="settings-hint">
                主对话与工具调用使用的模型 ID。当前值不在上游列表时会作为兜底选项保留，不会静默改写。
              </span>
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-llm-vision-model"
              >
                视觉模型（vision_model）
              </label>
              <select
                id="settings-llm-vision-model"
                className="settings-select"
                value={form.vision_model}
                onChange={(event) =>
                  updateForm({ vision_model: event.target.value })
                }
              >
                <option value="follow_active">
                  跟随当前活跃模型（推荐 · 防 llama-swap 卸载显存）
                </option>
                {visionFallback ? (
                  <option value={visionFallback}>
                    {visionFallback}（当前配置）
                  </option>
                ) : null}
                {visionModelOptions.map((model) => (
                  <option key={model} value={model}>
                    {model}
                  </option>
                ))}
              </select>
              <span className="settings-hint">
                第一项固定为 follow_active，让视觉请求跟随当前激活模型，防止 llama-swap 误切模型导致 KV 缓存失效、响应变慢。
              </span>
            </div>
          </div>
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <SlidersHorizontal className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">生成参数</h3>
        </div>
        <p className="settings-section-desc">
          Temperature 与最大上下文消息数会随保存热重载到对话编排器。
        </p>
        <div className="settings-panel">
          <div className="settings-grid">
            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-llm-temperature"
              >
                Temperature
              </label>
              <input
                id="settings-llm-temperature"
                type="number"
                min={0}
                max={2}
                step={0.1}
                className="settings-input"
                value={form.temperature}
                onChange={(event) =>
                  updateForm({ temperature: event.target.value })
                }
              />
              <span className="settings-hint">
                允许范围 0 ~ 2，越低越稳定，越高越活泼。
              </span>
            </div>

            <div className="settings-field">
              <label
                className="settings-label"
                htmlFor="settings-llm-max-context"
              >
                最大上下文消息数（max_context_messages）
              </label>
              <input
                id="settings-llm-max-context"
                type="number"
                min={1}
                max={200}
                step={1}
                className="settings-input"
                value={form.max_context_messages}
                onChange={(event) =>
                  updateForm({
                    max_context_messages: event.target.value,
                  })
                }
              />
              <span className="settings-hint">
                1 ~ 200 的整数，超过会被后端校验拒绝。
              </span>
            </div>
          </div>
        </div>
      </section>

      {validateError ? (
        <div
          className="settings-alert settings-alert-error"
          role="alert"
        >
          <AlertTriangle className="h-4 w-4 shrink-0" />
          <span>{validateError}</span>
        </div>
      ) : null}

      {testError ? (
        <div
          className="settings-alert settings-alert-error"
          role="alert"
        >
          <AlertTriangle className="h-4 w-4 shrink-0" />
          <span>连通测试请求失败：{testError}</span>
        </div>
      ) : null}

      {testResult ? (
        <div
          className={`settings-alert ${
            testResult.ok
              ? "settings-alert-success"
              : "settings-alert-error"
          }`}
          role="status"
        >
          {testResult.ok ? (
            <CheckCircle2 className="h-4 w-4 shrink-0" />
          ) : (
            <AlertTriangle className="h-4 w-4 shrink-0" />
          )}
          <div className="min-w-0">
            <div className="font-medium">
              {testResult.ok ? "连接成功" : "连接失败"}
              <span className="ml-2 font-normal opacity-70">
                耗时 {testResult.latency_ms ?? "—"} ms
              </span>
            </div>
            <div className="mt-0.5 break-words">
              {testResult.summary}
            </div>
          </div>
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
          保存配置
        </button>
        <button
          type="button"
          className="settings-button"
          onClick={() => {
            void handleTest();
          }}
          disabled={testing}
        >
          {testing ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : (
            <Link2 className="h-3.5 w-3.5" />
          )}
          测试连接
        </button>
        <span className="settings-hint">
          测试连接调用 POST /api/settings/test/llm，使用后端已保存的配置；
          修改后请先保存。
        </span>
      </div>
    </div>
  );
}

export default LlmTab;
