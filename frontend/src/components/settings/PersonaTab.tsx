import {
  useCallback,
  useEffect,
  useState,
} from "react";
import {
  AlertTriangle,
  FileText,
  Loader2,
  RefreshCw,
  Save,
  ShieldCheck,
  Sparkles,
  UserRound,
} from "lucide-react";

import {
  ApiClientError,
  apiClient,
  getErrorMessage,
} from "../../services/apiClient";
import { useAppStore } from "../../store/useAppStore";
import { useSettingsStore } from "../../store/useSettingsStore";
import type {
  PersonaCardDetail,
  PersonaCardMeta,
} from "../../types/protocol";

interface CreditField {
  label: string;
  value: string;
}

interface CreditsView {
  live2d: CreditField[];
  voice: CreditField[];
  vrm: CreditField[];
  licenseNote: string;
}

const FALLBACK_LICENSE_NOTE =
  "个人非商用本地生活助手自娱及合规内容创作使用。严禁将 3D、Live2D 或 TTS 语音模型权重二次销售、重新分发、提交至公开代码仓库或打包进公开镜像；公开展示或转载时请完整保留角色与声音模型原作者署名及原仓库链接，并标明合成语音。";

function asRecord(value: unknown): Record<string, unknown> | null {
  if (
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value)
  ) {
    return value as Record<string, unknown>;
  }
  return null;
}

function pickString(
  record: Record<string, unknown> | null,
  key: string,
  fallback: string,
): string {
  if (record === null) {
    return fallback;
  }
  const value = record[key];
  if (typeof value === "string" && value.trim().length > 0) {
    return value.trim();
  }
  return fallback;
}

function readCredits(
  parsed: Record<string, unknown> | null,
): CreditsView {
  const meta = asRecord(parsed?.meta);
  const credits = asRecord(meta?.credits);
  const live2d = asRecord(credits?.live2d);
  const voice = asRecord(credits?.voice_tts);
  const vrm = asRecord(credits?.vrm_3d);
  return {
    live2d: [
      {
        label: "模型",
        value: pickString(
          live2d,
          "model_name",
          "DeepSeek-chan（大肥鱼）",
        ),
      },
      {
        label: "绘师 / 分层",
        value: pickString(
          live2d,
          "illustrator_and_layers",
          "神宫凉子 (Bilibili: 神宫凉子)",
        ),
      },
      {
        label: "建模绑定",
        value: pickString(
          live2d,
          "live2d_rigger",
          "霓虹猫_NeonNeko",
        ),
      },
      {
        label: "来源",
        value: pickString(
          live2d,
          "source",
          "神宫凉子免费配布模型",
        ),
      },
    ],
    voice: [
      {
        label: "模型",
        value: pickString(
          voice,
          "model_name",
          "二创大肥鱼哦鲸鲸鲸鱼娘（deepseek娘）声音模型 (jingjing-voice)",
        ),
      },
      {
        label: "作者",
        value: pickString(
          voice,
          "author",
          "B站 @萌音nya (https://space.bilibili.com/548945918)",
        ),
      },
      {
        label: "源码仓库",
        value: pickString(
          voice,
          "source_repo",
          "https://github.com/mynya/jingjing-voice",
        ),
      },
      {
        label: "上游许可",
        value: pickString(
          voice,
          "upstream_license",
          "BreezeBlue Research and Non-Commercial License / IndexTTS License (仅限研究与非商业用途)",
        ),
      },
    ],
    vrm: [
      {
        label: "原始角色",
        value: pickString(vrm, "original_character", "上善无形"),
      },
      {
        label: "衍生设计",
        value: pickString(vrm, "derivative_design", "ZipZipPipe"),
      },
    ],
    licenseNote: pickString(
      credits,
      "license_note",
      FALLBACK_LICENSE_NOTE,
    ),
  };
}

function formatPersonaError(error: unknown): string {
  if (error instanceof ApiClientError) {
    return error.detail
      ? `${error.message}（${error.detail}）`
      : error.message;
  }
  return getErrorMessage(error);
}

function CreditsBlock({
  title,
  fields,
}: {
  title: string;
  fields: CreditField[];
}) {
  return (
    <div className="settings-credits-block">
      <div className="settings-credits-label">{title}</div>
      <dl className="settings-credits-list">
        {fields.map((field) => (
          <div
            key={field.label}
            className="settings-credits-row"
          >
            <dt>{field.label}</dt>
            <dd>{field.value}</dd>
          </div>
        ))}
      </dl>
    </div>
  );
}

function CreditsCard({ credits }: { credits: CreditsView }) {
  return (
    <section
      className="settings-credits-card"
      aria-label="关于与模型署名"
    >
      <div className="settings-section-head">
        <ShieldCheck className="h-4 w-4 text-gold" />
        <h3 className="settings-section-title">
          关于与模型署名
        </h3>
      </div>
      <div className="settings-credits-grid">
        <CreditsBlock title="Live2D 模型" fields={credits.live2d} />
        <CreditsBlock
          title="声音模型（TTS）"
          fields={credits.voice}
        />
      </div>
      <div className="settings-credits-vrm">
        <CreditsBlock title="3D VRM 模型" fields={credits.vrm} />
      </div>
      <p className="settings-credits-note">
        {credits.licenseNote}
      </p>
    </section>
  );
}

export function PersonaTab() {
  const settings = useSettingsStore((state) => state.settings);
  const saveSection = useSettingsStore((state) => state.saveSection);
  const showToast = useAppStore((state) => state.showToast);

  const [cards, setCards] = useState<PersonaCardMeta[]>([]);
  const [cardsLoading, setCardsLoading] = useState(false);
  const [cardsError, setCardsError] = useState<string | null>(null);
  const [selectedFile, setSelectedFile] = useState("");
  const [switching, setSwitching] = useState(false);

  const [detail, setDetail] = useState<PersonaCardDetail | null>(
    null,
  );
  const [yamlText, setYamlText] = useState("");
  const [detailLoading, setDetailLoading] = useState(false);
  const [reloadDetailKey, setReloadDetailKey] = useState(0);
  const [cardSaving, setCardSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  const [userTitle, setUserTitle] = useState("");
  const [titleSaving, setTitleSaving] = useState(false);

  const activeCardFile = settings?.persona.active_card_file ?? null;

  const loadCards = useCallback(async (): Promise<void> => {
    setCardsLoading(true);
    setCardsError(null);
    try {
      const response = await apiClient.getPersonaCards();
      setCards(response.cards);
      setSelectedFile((current) => {
        if (
          current &&
          response.cards.some(
            (card) => card.filename === current,
          )
        ) {
          return current;
        }
        return (
          response.active_card_file ??
          response.cards.find((card) => card.active)?.filename ??
          response.cards[0]?.filename ??
          ""
        );
      });
    } catch (error) {
      setCardsError(getErrorMessage(error));
    } finally {
      setCardsLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadCards();
  }, [loadCards]);

  useEffect(() => {
    if (settings?.persona.user_title !== undefined) {
      setUserTitle(settings.persona.user_title);
    }
  }, [settings?.persona.user_title]);

  useEffect(() => {
    if (!selectedFile) {
      return;
    }
    let cancelled = false;
    setDetailLoading(true);
    setSaveError(null);
    apiClient
      .getPersonaCard(selectedFile)
      .then((card) => {
        if (cancelled) {
          return;
        }
        setDetail(card);
        setYamlText(card.raw_yaml);
      })
      .catch((error: unknown) => {
        if (cancelled) {
          return;
        }
        setDetail(null);
        setYamlText("");
        setSaveError(formatPersonaError(error));
      })
      .finally(() => {
        if (!cancelled) {
          setDetailLoading(false);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [selectedFile, reloadDetailKey]);

  const handleSelectCard = async (
    filename: string,
  ): Promise<void> => {
    if (filename === selectedFile) {
      return;
    }
    const previousFile =
      activeCardFile ?? selectedFile;
    setSelectedFile(filename);
    if (filename === activeCardFile) {
      return;
    }
    setSwitching(true);
    try {
      const ok = await saveSection("persona", {
        active_card_file: filename,
      });
      if (ok) {
        showToast(`已切换人设卡 ${filename}`, "success");
      } else {
        setSelectedFile(previousFile);
        showToast("切换人设卡失败，请检查人设卡校验结果", "error");
      }
    } finally {
      setSwitching(false);
    }
  };

  const handleSaveCard = async (): Promise<void> => {
    if (!selectedFile) {
      showToast("请先选择一张人设卡", "error");
      return;
    }
    setCardSaving(true);
    setSaveError(null);
    try {
      const result = await apiClient.putPersonaCard(
        selectedFile,
        yamlText,
      );
      setDetail(result);
      setYamlText(result.raw_yaml);
      await loadCards();
      await useSettingsStore.getState().loadSettings();
      showToast("人设卡已校验、保存并热重载", "success");
    } catch (error) {
      setSaveError(formatPersonaError(error));
      showToast("人设卡保存失败，原人设卡未被破坏", "error");
    } finally {
      setCardSaving(false);
    }
  };

  const handleSaveTitle = async (): Promise<void> => {
    const title = userTitle.trim();
    if (title.length === 0) {
      showToast("默认称呼不能为空", "error");
      return;
    }
    setTitleSaving(true);
    try {
      const ok = await saveSection("persona", {
        user_title: title,
      });
      if (ok) {
        const saved = useSettingsStore.getState().settings;
        if (saved?.persona.user_title !== undefined) {
          setUserTitle(saved.persona.user_title);
        }
        showToast("默认称呼已保存并热生效", "success");
      } else {
        showToast("默认称呼保存失败", "error");
      }
    } finally {
      setTitleSaving(false);
    }
  };

  const selectedMeta =
    cards.find((card) => card.filename === selectedFile) ??
    null;
  const credits = readCredits(detail?.parsed ?? null);

  return (
    <div className="settings-tab-panel">
      <section className="settings-section">
        <div className="settings-section-head">
          <UserRound className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">
            角色人设卡
          </h3>
        </div>
        <p className="settings-section-desc">
          人设卡来自 GET /api/persona/cards。切换后会热重载
          PersonaManager，并同步最新的 avatar_binding 映射表。
        </p>
        <div className="settings-panel">
          {cardsLoading ? (
            <p className="settings-hint">正在读取人设卡列表…</p>
          ) : null}
          {cardsError ? (
            <div
              className="settings-alert settings-alert-error"
              role="alert"
            >
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <span>人设卡列表读取失败：{cardsError}</span>
            </div>
          ) : null}
          {!cardsLoading && !cardsError && cards.length === 0 ? (
            <p className="settings-hint">
              未在 character_cards 目录发现 .yaml / .yml 人设卡。
            </p>
          ) : null}
          {cards.length > 0 ? (
            <div className="settings-card-list">
              {cards.map((card) => {
                const selected = card.filename === selectedFile;
                return (
                  <button
                    key={card.filename}
                    type="button"
                    className={`settings-card-item ${
                      selected
                        ? "settings-card-item-active"
                        : ""
                    }`}
                    onClick={() => {
                      void handleSelectCard(card.filename);
                    }}
                    disabled={switching || !card.valid}
                    aria-pressed={selected}
                    title={
                      card.valid
                        ? `切换到 ${card.name ?? card.filename}`
                        : "人设卡校验失败，无法切换"
                    }
                  >
                    <span className="flex items-center justify-between gap-2">
                      <span className="text-[12.5px] font-medium text-cream/90">
                        {card.name ?? card.filename}
                      </span>
                      {card.active ? (
                        <span className="settings-badge settings-badge-gold">
                          当前生效
                        </span>
                      ) : null}
                    </span>
                    <span className="mt-0.5 block text-[11px] text-cream/45">
                      {card.filename}
                      {card.card_id
                        ? ` · ${card.card_id}`
                        : ""}
                    </span>
                    {card.aliases.length > 0 ? (
                      <span className="mt-0.5 block text-[11px] text-cream/40">
                        别名：{card.aliases.join(" / ")}
                      </span>
                    ) : null}
                    {!card.valid && card.error ? (
                      <span className="mt-1 block text-[11px] leading-snug text-rose-300/90">
                        校验失败：{card.error}
                      </span>
                    ) : null}
                  </button>
                );
              })}
            </div>
          ) : null}
          <div className="settings-card-toolbar">
            <button
              type="button"
              className="settings-button settings-button-ghost"
              onClick={() => {
                void loadCards();
              }}
              disabled={cardsLoading}
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${
                  cardsLoading ? "animate-spin" : ""
                }`}
              />
              刷新人设卡
            </button>
            {selectedMeta ? (
              <span className="settings-hint">
                当前查看：{selectedMeta.filename}
                {selectedMeta.language
                  ? ` · ${selectedMeta.language}`
                  : ""}
                {` · ${selectedMeta.size_bytes} bytes`}
              </span>
            ) : null}
          </div>
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <Sparkles className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">默认称呼</h3>
        </div>
        <p className="settings-section-desc">
          快捷修改默认称呼 user_title，保存后立即热重载到对话编排器。
        </p>
        <div className="settings-panel">
          <div className="settings-title-row">
            <div className="settings-field min-w-0 flex-1">
              <label
                className="settings-label"
                htmlFor="settings-persona-title"
              >
                user_title
              </label>
              <input
                id="settings-persona-title"
                type="text"
                className="settings-input"
                value={userTitle}
                placeholder="主人"
                onChange={(event) =>
                  setUserTitle(event.target.value)
                }
                maxLength={40}
              />
            </div>
            <button
              type="button"
              className="settings-button"
              onClick={() => {
                void handleSaveTitle();
              }}
              disabled={titleSaving}
            >
              {titleSaving ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Save className="h-3.5 w-3.5" />
              )}
              保存称呼
            </button>
          </div>
        </div>
      </section>

      <section className="settings-section">
        <div className="settings-section-head">
          <FileText className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">
            YAML 源码编辑器
          </h3>
        </div>
        <p className="settings-section-desc">
          通过 GET /api/persona/cards/{"{filename}"} 加载完整源码。保存时由
          后端校验 YAML 与 PersonaCard Schema，校验失败会高亮返回报错且
          不会破坏原卡。
        </p>
        <div className="settings-panel">
          <div className="settings-editor-head">
            <span className="settings-label">
              {selectedFile
                ? `${selectedFile}${detail?.valid === false ? "（当前无效）" : ""}`
                : "未选择人设卡"}
            </span>
            <span className="settings-hint">
              {detailLoading
                ? "正在加载源码…"
                : `${yamlText.length} 字符`}
            </span>
          </div>

          {detailLoading ? (
            <p className="settings-hint">
              正在从后端读取 YAML 源码…
            </p>
          ) : (
            <textarea
              className="settings-textarea settings-textarea-code"
              value={yamlText}
              onChange={(event) =>
                setYamlText(event.target.value)
              }
              spellCheck={false}
              wrap="off"
              aria-label="人设卡 YAML 源码"
              placeholder="请选择一张人设卡以加载 YAML 源码"
              disabled={selectedFile.length === 0}
            />
          )}

          {saveError ? (
            <div
              className="settings-alert settings-alert-error mt-3"
              role="alert"
              aria-live="assertive"
            >
              <AlertTriangle className="h-4 w-4 shrink-0" />
              <div className="min-w-0">
                <div className="font-medium">
                  后端校验 / 保存失败
                </div>
                <pre className="settings-error-detail">
                  {saveError}
                </pre>
              </div>
            </div>
          ) : null}

          <div className="settings-actions settings-actions-tight">
            <button
              type="button"
              className="settings-button settings-button-gold"
              onClick={() => {
                void handleSaveCard();
              }}
              disabled={cardSaving || selectedFile.length === 0}
            >
              {cardSaving ? (
                <Loader2 className="h-3.5 w-3.5 animate-spin" />
              ) : (
                <Save className="h-3.5 w-3.5" />
              )}
              保存并热重载
            </button>
            <button
              type="button"
              className="settings-button settings-button-ghost"
              onClick={() =>
                setReloadDetailKey((value) => value + 1)
              }
              disabled={
                detailLoading || selectedFile.length === 0
              }
            >
              <RefreshCw
                className={`h-3.5 w-3.5 ${
                  detailLoading ? "animate-spin" : ""
                }`}
              />
              重新加载源码
            </button>
          </div>
        </div>
      </section>

      <CreditsCard credits={credits} />
    </div>
  );
}

export default PersonaTab;
