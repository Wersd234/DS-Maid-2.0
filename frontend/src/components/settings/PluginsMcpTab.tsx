import {
  useCallback,
  useEffect,
  useId,
  useState,
} from "react";
import type { LucideIcon } from "lucide-react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronUp,
  Cloud,
  Loader2,
  MessageSquare,
  Plug,
  Plus,
  Puzzle,
  RefreshCw,
  Save,
  ScrollText,
  Server,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";

import { apiClient, getErrorMessage } from "../../services/apiClient";
import { useAppStore } from "../../store/useAppStore";
import type {
  McpServerCreateRequest,
  McpTransport,
  PluginRecord,
  PluginToolInfo,
  PluginsResponse,
  RiskLevel,
  SecretMask,
  SettingsTestResponse,
  SettingsTestTarget,
  ToolLogItem,
} from "../../types/protocol";

const RISK_LEVELS: readonly RiskLevel[] = ["L1", "L2", "L3"];
const PLUGIN_ORDER: readonly string[] = [
  "harness",
  "nextcloud",
  "discord",
  "avatar",
];

const TEST_TARGET_BY_PLUGIN: Readonly<
  Record<string, SettingsTestTarget>
> = {
  harness: "harness",
  nextcloud: "nextcloud",
  discord: "discord",
};

const AVATAR_PLUGIN_FALLBACK: PluginRecord = {
  plugin_id: "avatar",
  plugin_type: "builtin",
  enabled: true,
  config: {},
  risk_overrides: {},
  updated_at: null,
  label: "Live2D 外观",
  description:
    "Live2D 鲸鱼娘的换装、表情与动作插件（由核心直接注册，只读展示）。",
  tools: [
    {
      name: "avatar_set_appearance",
      description:
        "调整 Live2D 鲸鱼娘的外观：戴/摘眼镜、显示/隐藏尾巴、切换体型、表情与动作。",
      default_risk: "L1",
      risk_level: "L1",
      display_label: "正在调整鲸鱼娘外观…",
      parameters_schema: {},
    },
  ],
};

const MCP_NAME_PATTERN = /^[A-Za-z0-9._-]{1,128}$/;

interface NextcloudConfigDraft {
  base_url: string;
  username: string;
  app_password: string;
  default_calendar: string;
  notes_dir: string;
  verify_ssl: boolean;
}

interface DiscordConfigDraft {
  bot_token: string;
  allowed_user_ids: string;
  default_channel_id: string;
  contact_aliases: string;
}

interface McpConfigDraft {
  transport: McpTransport;
  url: string;
  command: string;
  args: string;
  env: string;
  headers: string;
}

interface BuildConfigResult {
  config: Record<string, unknown>;
  error: string | null;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return (
    typeof value === "object" &&
    value !== null &&
    !Array.isArray(value)
  );
}

function readString(value: unknown, fallback = ""): string {
  return typeof value === "string" ? value : fallback;
}

function readBoolean(value: unknown, fallback: boolean): boolean {
  return typeof value === "boolean" ? value : fallback;
}

function readStringArray(value: unknown): string[] {
  if (!Array.isArray(value)) {
    return [];
  }
  return value.filter(
    (item): item is string => typeof item === "string",
  );
}

function readStringRecord(value: unknown): Record<string, string> {
  if (!isRecord(value)) {
    return {};
  }
  const result: Record<string, string> = {};
  for (const [key, raw] of Object.entries(value)) {
    if (typeof raw === "string") {
      result[key] = raw;
    }
  }
  return result;
}

function readSecretMask(value: unknown): SecretMask {
  if (
    isRecord(value) &&
    typeof value.configured === "boolean" &&
    typeof value.masked === "string"
  ) {
    return {
      configured: value.configured,
      masked: value.masked,
    };
  }
  return { configured: false, masked: "" };
}

function formatStringRecord(record: Record<string, string>): string {
  if (Object.keys(record).length === 0) {
    return "";
  }
  return JSON.stringify(record, null, 2);
}

function nextcloudDraftFrom(
  config: Record<string, unknown>,
): NextcloudConfigDraft {
  return {
    base_url: readString(config.base_url),
    username: readString(config.username),
    app_password: "",
    default_calendar: readString(
      config.default_calendar,
      "primary",
    ),
    notes_dir: readString(config.notes_dir, "/Notes"),
    verify_ssl: readBoolean(config.verify_ssl, true),
  };
}

function formatContactAliases(
  aliases: Record<string, string>,
): string {
  return Object.entries(aliases)
    .map(([alias, id]) => `${alias}=${id}`)
    .join("\n");
}

function discordDraftFrom(
  config: Record<string, unknown>,
): DiscordConfigDraft {
  return {
    bot_token: "",
    allowed_user_ids: readStringArray(
      config.allowed_user_ids,
    ).join(", "),
    default_channel_id: readString(config.default_channel_id),
    contact_aliases: formatContactAliases(
      readStringRecord(config.contact_aliases),
    ),
  };
}

function mcpDraftFrom(
  config: Record<string, unknown>,
): McpConfigDraft {
  const rawTransport = readString(config.transport, "sse");
  const transport: McpTransport =
    rawTransport === "stdio" ||
    rawTransport === "streamable_http"
      ? rawTransport
      : "sse";
  return {
    transport,
    url: readString(config.url),
    command: readString(config.command),
    args: readStringArray(config.args).join("\n"),
    env: formatStringRecord(readStringRecord(config.env)),
    headers: formatStringRecord(
      readStringRecord(config.headers),
    ),
  };
}

function riskLevelsFrom(
  plugin: PluginRecord,
): Record<string, RiskLevel> {
  const levels: Record<string, RiskLevel> = {
    ...plugin.risk_overrides,
  };
  for (const tool of plugin.tools) {
    levels[tool.name] =
      plugin.risk_overrides[tool.name] ?? tool.risk_level;
  }
  return levels;
}

function parseArgs(text: string): string[] {
  return text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);
}

function parseIdList(text: string): string[] {
  const ids = text
    .split(/[\s,，]+/)
    .map((item) => item.trim())
    .filter((item) => item.length > 0);
  return Array.from(new Set(ids));
}

function parseContactAliases(text: string): {
  value: Record<string, string>;
  error: string | null;
} {
  const result: Record<string, string> = {};
  const lines = text.split(/\r?\n/);
  for (let index = 0; index < lines.length; index += 1) {
    const line = (lines[index] ?? "").trim();
    if (line.length === 0) {
      continue;
    }
    const separator = line.indexOf("=");
    if (
      separator <= 0 ||
      separator === line.length - 1
    ) {
      return {
        value: result,
        error: `联系人别名第 ${index + 1} 行格式应为 alias=id`,
      };
    }
    const alias = line.slice(0, separator).trim();
    const id = line.slice(separator + 1).trim();
    if (alias.length === 0 || id.length === 0) {
      return {
        value: result,
        error: `联系人别名第 ${index + 1} 行不能为空`,
      };
    }
    result[alias] = id;
  }
  return { value: result, error: null };
}

function parseStringRecordJson(
  text: string,
  label: string,
): { value: Record<string, string>; error: string | null } {
  const trimmed = text.trim();
  if (trimmed.length === 0) {
    return { value: {}, error: null };
  }
  let parsed: unknown;
  try {
    parsed = JSON.parse(trimmed) as unknown;
  } catch {
    return {
      value: {},
      error: `${label} 不是合法 JSON`,
    };
  }
  if (!isRecord(parsed)) {
    return {
      value: {},
      error: `${label} 必须是 JSON 对象`,
    };
  }
  const result: Record<string, string> = {};
  for (const [key, raw] of Object.entries(parsed)) {
    if (typeof raw !== "string") {
      return {
        value: {},
        error: `${label}.${key} 必须是字符串`,
      };
    }
    result[key] = raw;
  }
  return { value: result, error: null };
}

function buildRiskOverrides(
  tools: PluginToolInfo[],
  levels: Record<string, RiskLevel>,
): Record<string, RiskLevel> {
  const overrides: Record<string, RiskLevel> = {};
  for (const tool of tools) {
    overrides[tool.name] = levels[tool.name] ?? tool.risk_level;
  }
  return overrides;
}

function buildPluginConfig(
  plugin: PluginRecord,
  nextcloud: NextcloudConfigDraft,
  discord: DiscordConfigDraft,
  mcp: McpConfigDraft,
): BuildConfigResult {
  if (plugin.plugin_id === "nextcloud") {
    const config: Record<string, unknown> = {
      base_url: nextcloud.base_url.trim(),
      username: nextcloud.username.trim(),
      default_calendar:
        nextcloud.default_calendar.trim() || "primary",
      notes_dir: nextcloud.notes_dir.trim() || "/Notes",
      verify_ssl: nextcloud.verify_ssl,
    };
    const password = nextcloud.app_password.trim();
    if (password.length > 0) {
      config.app_password = password;
    }
    return { config, error: null };
  }

  if (plugin.plugin_id === "discord") {
    const aliases = parseContactAliases(
      discord.contact_aliases,
    );
    if (aliases.error !== null) {
      return { config: {}, error: aliases.error };
    }
    const config: Record<string, unknown> = {
      allowed_user_ids: parseIdList(discord.allowed_user_ids),
      default_channel_id:
        discord.default_channel_id.trim() || null,
      contact_aliases: aliases.value,
    };
    const token = discord.bot_token.trim();
    if (token.length > 0) {
      config.bot_token = token;
    }
    return { config, error: null };
  }

  if (plugin.plugin_type === "mcp") {
    const env = parseStringRecordJson(mcp.env, "环境变量 env");
    if (env.error !== null) {
      return { config: {}, error: env.error };
    }
    const headers = parseStringRecordJson(
      mcp.headers,
      "请求头 headers",
    );
    if (headers.error !== null) {
      return { config: {}, error: headers.error };
    }
    const config: Record<string, unknown> = {
      transport: mcp.transport,
    };
    if (mcp.transport === "stdio") {
      const command = mcp.command.trim();
      if (command.length === 0) {
        return {
          config: {},
          error: "stdio 传输方式必须填写 command。",
        };
      }
      config.command = command;
      config.args = parseArgs(mcp.args);
    } else {
      const url = mcp.url.trim();
      if (url.length === 0) {
        return {
          config: {},
          error: `${mcp.transport} 传输方式必须填写 url。`,
        };
      }
      config.url = url;
    }
    if (Object.keys(env.value).length > 0) {
      config.env = env.value;
    }
    if (Object.keys(headers.value).length > 0) {
      config.headers = headers.value;
    }
    return { config, error: null };
  }

  return { config: {}, error: null };
}

function sortPluginList(list: PluginRecord[]): PluginRecord[] {
  const unique = new Map<string, PluginRecord>();
  for (const plugin of list) {
    unique.set(plugin.plugin_id, plugin);
  }
  const result = Array.from(unique.values());
  result.sort((left, right) => {
    const leftBuiltin = left.plugin_type === "builtin";
    const rightBuiltin = right.plugin_type === "builtin";
    if (leftBuiltin && rightBuiltin) {
      const leftRank = PLUGIN_ORDER.indexOf(left.plugin_id);
      const rightRank = PLUGIN_ORDER.indexOf(right.plugin_id);
      const lp =
        leftRank === -1 ? PLUGIN_ORDER.length : leftRank;
      const rp =
        rightRank === -1 ? PLUGIN_ORDER.length : rightRank;
      if (lp !== rp) {
        return lp - rp;
      }
      return left.plugin_id.localeCompare(right.plugin_id);
    }
    if (leftBuiltin !== rightBuiltin) {
      return leftBuiltin ? -1 : 1;
    }
    return left.plugin_id.localeCompare(right.plugin_id);
  });
  return result;
}

function buildPluginList(
  response: PluginsResponse,
): PluginRecord[] {
  const byId = new Map<string, PluginRecord>();
  for (const plugin of response.plugins) {
    byId.set(plugin.plugin_id, plugin);
  }
  for (const plugin of response.mcp_servers) {
    byId.set(plugin.plugin_id, plugin);
  }
  if (!byId.has("avatar")) {
    byId.set("avatar", AVATAR_PLUGIN_FALLBACK);
  }
  return sortPluginList(Array.from(byId.values()));
}

function pluginIcon(plugin: PluginRecord): LucideIcon {
  if (plugin.plugin_id === "harness") {
    return Server;
  }
  if (plugin.plugin_id === "nextcloud") {
    return Cloud;
  }
  if (plugin.plugin_id === "discord") {
    return MessageSquare;
  }
  if (plugin.plugin_id === "avatar") {
    return Sparkles;
  }
  return Plug;
}

function riskBadgeClass(level: RiskLevel): string {
  if (level === "L1") {
    return "settings-badge settings-badge-risk-l1";
  }
  if (level === "L2") {
    return "settings-badge settings-badge-risk-l2";
  }
  return "settings-badge settings-badge-risk-l3";
}

function statusBadge(status: string): {
  label: string;
  className: string;
} {
  switch (status) {
    case "succeeded":
      return {
        label: "成功",
        className: "settings-badge settings-badge-success",
      };
    case "failed":
      return {
        label: "失败",
        className: "settings-badge settings-badge-error",
      };
    case "running":
      return {
        label: "执行中",
        className: "settings-badge settings-badge-info",
      };
    case "pending_confirm":
      return {
        label: "待确认",
        className: "settings-badge settings-badge-warn",
      };
    case "rejected":
      return {
        label: "已拒绝",
        className: "settings-badge settings-badge-muted",
      };
    default:
      return { label: status, className: "settings-badge" };
  }
}

function formatTime(iso: string): string {
  const timestamp = Date.parse(iso);
  if (!Number.isFinite(timestamp)) {
    return iso;
  }
  return new Date(timestamp).toLocaleString("zh-CN", {
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function summarizeArguments(raw: string): string {
  const trimmed = raw.trim();
  if (trimmed.length === 0) {
    return "{}";
  }
  try {
    const parsed: unknown = JSON.parse(trimmed);
    return JSON.stringify(parsed) ?? trimmed;
  } catch {
    return trimmed;
  }
}

function truncate(text: string, maxLength: number): string {
  if (text.length <= maxLength) {
    return text;
  }
  return `${text.slice(0, maxLength)}…`;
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
            {result.message ?? result.summary}
          </div>
        </div>
      ) : null}
    </div>
  );
}

function McpFields({
  draft,
  disabled,
  onChange,
}: {
  draft: McpConfigDraft;
  disabled?: boolean;
  onChange: (patch: Partial<McpConfigDraft>) => void;
}) {
  const idPrefix = useId();
  const isStdio = draft.transport === "stdio";
  return (
    <div className="settings-grid">
      <div className="settings-field">
        <label
          className="settings-label"
          htmlFor={`${idPrefix}-transport`}
        >
          传输方式
        </label>
        <select
          id={`${idPrefix}-transport`}
          className="settings-select"
          value={draft.transport}
          disabled={disabled}
          onChange={(event) =>
            onChange({
              transport:
                event.target.value === "stdio" ||
                event.target.value === "streamable_http"
                  ? event.target.value
                  : "sse",
            })
          }
        >
          <option value="sse">sse</option>
          <option value="streamable_http">
            streamable_http
          </option>
          <option value="stdio">stdio</option>
        </select>
        <span className="settings-hint">
          远程 MCP 用 sse / streamable_http（填 URL），本地进程用
          stdio（填 command 与 args）。
        </span>
      </div>

      {isStdio ? (
        <>
          <div className="settings-field">
            <label
              className="settings-label"
              htmlFor={`${idPrefix}-command`}
            >
              command
            </label>
            <input
              id={`${idPrefix}-command`}
              type="text"
              className="settings-input"
              value={draft.command}
              placeholder="npx"
              disabled={disabled}
              onChange={(event) =>
                onChange({ command: event.target.value })
              }
              spellCheck={false}
              autoComplete="off"
            />
          </div>
          <div className="settings-field settings-field-wide">
            <label
              className="settings-label"
              htmlFor={`${idPrefix}-args`}
            >
              args（每行一个参数）
            </label>
            <textarea
              id={`${idPrefix}-args`}
              className="settings-textarea settings-textarea-sm"
              rows={3}
              value={draft.args}
              placeholder={"-y\nexample-mcp"}
              disabled={disabled}
              spellCheck={false}
              onChange={(event) =>
                onChange({ args: event.target.value })
              }
            />
          </div>
        </>
      ) : (
        <div className="settings-field">
          <label
            className="settings-label"
            htmlFor={`${idPrefix}-url`}
          >
            url
          </label>
          <input
            id={`${idPrefix}-url`}
            type="url"
            className="settings-input"
            value={draft.url}
            placeholder="http://mcp.example.local/sse"
            disabled={disabled}
            onChange={(event) =>
              onChange({ url: event.target.value })
            }
            spellCheck={false}
            autoComplete="off"
          />
        </div>
      )}

      <div className="settings-field">
        <label
          className="settings-label"
          htmlFor={`${idPrefix}-env`}
        >
          env（JSON 对象）
        </label>
        <textarea
          id={`${idPrefix}-env`}
          className="settings-textarea settings-textarea-sm"
          rows={3}
          value={draft.env}
          placeholder={'{\n  "API_KEY": "..."\n}'}
          disabled={disabled}
          spellCheck={false}
          onChange={(event) =>
            onChange({ env: event.target.value })
          }
        />
      </div>

      <div className="settings-field">
        <label
          className="settings-label"
          htmlFor={`${idPrefix}-headers`}
        >
          headers（JSON 对象）
        </label>
        <textarea
          id={`${idPrefix}-headers`}
          className="settings-textarea settings-textarea-sm"
          rows={3}
          value={draft.headers}
          placeholder={'{\n  "Authorization": "Bearer ..."\n}'}
          disabled={disabled}
          spellCheck={false}
          onChange={(event) =>
            onChange({ headers: event.target.value })
          }
        />
        <span className="settings-hint">
          留空表示不设置；env / headers 的值必须是字符串。
        </span>
      </div>
    </div>
  );
}

function PluginCard({
  plugin,
  readOnly,
  onUpdated,
  onDeleted,
}: {
  plugin: PluginRecord;
  readOnly: boolean;
  onUpdated: (updated: PluginRecord) => void;
  onDeleted: (pluginId: string) => void;
}) {
  const showToast = useAppStore((state) => state.showToast);
  const Icon = pluginIcon(plugin);
  const testTarget = TEST_TARGET_BY_PLUGIN[plugin.plugin_id] ?? null;

  const [enabled, setEnabled] = useState(plugin.enabled);
  const [nextcloud, setNextcloud] =
    useState<NextcloudConfigDraft>(() =>
      nextcloudDraftFrom(plugin.config),
    );
  const [discord, setDiscord] = useState<DiscordConfigDraft>(
    () => discordDraftFrom(plugin.config),
  );
  const [mcpDraft, setMcpDraft] = useState<McpConfigDraft>(
    () => mcpDraftFrom(plugin.config),
  );
  const [riskLevels, setRiskLevels] = useState<
    Record<string, RiskLevel>
  >(() => riskLevelsFrom(plugin));
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [testing, setTesting] = useState(false);
  const [testResult, setTestResult] =
    useState<SettingsTestResponse | null>(null);
  const [testError, setTestError] = useState<string | null>(
    null,
  );

  useEffect(() => {
    setEnabled(plugin.enabled);
    setNextcloud(nextcloudDraftFrom(plugin.config));
    setDiscord(discordDraftFrom(plugin.config));
    setMcpDraft(mcpDraftFrom(plugin.config));
    setRiskLevels(riskLevelsFrom(plugin));
    setError(null);
  }, [plugin]);

  const handleSave = async (): Promise<void> => {
    if (readOnly) {
      return;
    }
    setError(null);
    const { config, error: configError } = buildPluginConfig(
      plugin,
      nextcloud,
      discord,
      mcpDraft,
    );
    if (configError !== null) {
      setError(configError);
      return;
    }
    setSaving(true);
    try {
      const updated = await apiClient.updatePlugin(
        plugin.plugin_id,
        {
          enabled,
          config,
          risk_overrides: buildRiskOverrides(
            plugin.tools,
            riskLevels,
          ),
        },
      );
      onUpdated(updated);
      showToast(
        `${plugin.label} 配置已保存并热刷新工具注册表`,
        "success",
      );
    } catch (caught) {
      const message = getErrorMessage(caught);
      setError(message);
      showToast(`保存 ${plugin.label} 失败`, "error");
    } finally {
      setSaving(false);
    }
  };

  const handleTest = async (): Promise<void> => {
    if (testTarget === null) {
      return;
    }
    setTesting(true);
    setTestResult(null);
    setTestError(null);
    try {
      const result = await apiClient.testSettings(testTarget);
      setTestResult(result);
    } catch (caught) {
      setTestError(getErrorMessage(caught));
    } finally {
      setTesting(false);
    }
  };

  const handleDelete = async (): Promise<void> => {
    if (
      plugin.plugin_type !== "mcp" ||
      readOnly ||
      deleting
    ) {
      return;
    }
    const confirmed = window.confirm(
      `确定删除外部 MCP Server「${plugin.plugin_id}」吗？此操作不可撤销。`,
    );
    if (!confirmed) {
      return;
    }
    setDeleting(true);
    setError(null);
    try {
      await apiClient.deleteMcpServer(plugin.plugin_id);
      onDeleted(plugin.plugin_id);
      showToast(
        `已删除外部 MCP Server ${plugin.plugin_id}`,
        "success",
      );
    } catch (caught) {
      const message = getErrorMessage(caught);
      setError(message);
      showToast(`删除 ${plugin.plugin_id} 失败`, "error");
    } finally {
      setDeleting(false);
    }
  };

  const nextcloudPassword = readSecretMask(
    plugin.config.app_password,
  );
  const discordToken = readSecretMask(
    plugin.config.bot_token,
  );
  const isNextcloud = plugin.plugin_id === "nextcloud";
  const isDiscord = plugin.plugin_id === "discord";
  const isHarness = plugin.plugin_id === "harness";
  const isAvatar = plugin.plugin_id === "avatar";
  const isMcp = plugin.plugin_type === "mcp";
  const canTest = !readOnly && testTarget !== null;
  const testDisabled = !canTest || testing || saving || deleting;
  const testTitle = canTest
    ? "使用后端已保存的配置测试连通性"
    : isAvatar
      ? "该核心内置插件只读展示，暂不提供连通测试"
      : isMcp
        ? "外部 MCP Server 暂未接入连通测试接口"
        : "该插件暂不支持连通测试";

  return (
    <article className="plugin-card">
      <div className="plugin-card-head">
        <div className="plugin-card-title-row">
          <span className="plugin-card-icon">
            <Icon className="h-4 w-4" />
          </span>
          <div className="min-w-0">
            <div className="flex flex-wrap items-center gap-2">
              <h4 className="plugin-card-title">
                {plugin.label}
              </h4>
              <span className="settings-badge">
                {plugin.plugin_type === "builtin"
                  ? "内置插件"
                  : "外部 MCP"}
              </span>
              {readOnly ? (
                <span className="settings-badge settings-badge-muted">
                  只读
                </span>
              ) : null}
            </div>
            <div className="plugin-card-id">
              {plugin.plugin_id}
            </div>
            <p className="plugin-card-desc">
              {plugin.description}
            </p>
          </div>
        </div>
        <div className="plugin-card-switch">
          <span className="settings-hint">
            {enabled ? "已启用" : "已停用"}
          </span>
          <ToggleSwitch
            checked={enabled}
            label={`${plugin.label} 开关`}
            disabled={readOnly || saving || deleting}
            onChange={setEnabled}
          />
        </div>
      </div>

      {readOnly ? (
        <div className="settings-alert settings-alert-info">
          <Sparkles className="h-4 w-4 shrink-0" />
          <span>
            此核心内置插件由后端直接注册，当前 /api/plugins 未暴露可写
            配置记录，因此这里只读展示已注册工具与风险级。
          </span>
        </div>
      ) : null}

      {isNextcloud ? (
        <div className="settings-grid">
          <div className="settings-field settings-field-wide">
            <label
              className="settings-label"
              htmlFor={`plugin-nextcloud-url-${plugin.plugin_id}`}
            >
              Nextcloud URL
            </label>
            <input
              id={`plugin-nextcloud-url-${plugin.plugin_id}`}
              type="url"
              className="settings-input"
              value={nextcloud.base_url}
              placeholder="https://nextcloud.example.local"
              disabled={readOnly || saving}
              onChange={(event) =>
                setNextcloud((current) => ({
                  ...current,
                  base_url: event.target.value,
                }))
              }
              spellCheck={false}
              autoComplete="off"
            />
          </div>
          <div className="settings-field">
            <label
              className="settings-label"
              htmlFor={`plugin-nextcloud-user-${plugin.plugin_id}`}
            >
              账号（username）
            </label>
            <input
              id={`plugin-nextcloud-user-${plugin.plugin_id}`}
              type="text"
              className="settings-input"
              value={nextcloud.username}
              placeholder="maid"
              disabled={readOnly || saving}
              onChange={(event) =>
                setNextcloud((current) => ({
                  ...current,
                  username: event.target.value,
                }))
              }
              spellCheck={false}
              autoComplete="off"
            />
          </div>
          <div className="settings-field">
            <label
              className="settings-label"
              htmlFor={`plugin-nextcloud-password-${plugin.plugin_id}`}
            >
              应用密码（脱敏）
            </label>
            <input
              id={`plugin-nextcloud-password-${plugin.plugin_id}`}
              type="password"
              className="settings-input"
              value={nextcloud.app_password}
              placeholder={
                nextcloudPassword.configured
                  ? `已配置 ${nextcloudPassword.masked}，留空不覆盖原密文`
                  : "尚未配置，可粘贴应用密码"
              }
              disabled={readOnly || saving}
              onChange={(event) =>
                setNextcloud((current) => ({
                  ...current,
                  app_password: event.target.value,
                }))
              }
              autoComplete="new-password"
              spellCheck={false}
            />
            <span className="settings-hint">
              敏感字段留空保存时不会发送 app_password，不会覆盖后端
              原密文。
            </span>
          </div>
          <div className="settings-field">
            <label
              className="settings-label"
              htmlFor={`plugin-nextcloud-calendar-${plugin.plugin_id}`}
            >
              默认日历
            </label>
            <input
              id={`plugin-nextcloud-calendar-${plugin.plugin_id}`}
              type="text"
              className="settings-input"
              value={nextcloud.default_calendar}
              placeholder="primary"
              disabled={readOnly || saving}
              onChange={(event) =>
                setNextcloud((current) => ({
                  ...current,
                  default_calendar: event.target.value,
                }))
              }
              spellCheck={false}
              autoComplete="off"
            />
          </div>
          <div className="settings-field">
            <label
              className="settings-label"
              htmlFor={`plugin-nextcloud-notes-${plugin.plugin_id}`}
            >
              笔记目录
            </label>
            <input
              id={`plugin-nextcloud-notes-${plugin.plugin_id}`}
              type="text"
              className="settings-input"
              value={nextcloud.notes_dir}
              placeholder="/Notes"
              disabled={readOnly || saving}
              onChange={(event) =>
                setNextcloud((current) => ({
                  ...current,
                  notes_dir: event.target.value,
                }))
              }
              spellCheck={false}
              autoComplete="off"
            />
          </div>
          <div className="settings-field settings-field-wide">
            <div className="settings-toggle-row">
              <div className="min-w-0">
                <div className="settings-label">
                  校验 SSL 证书（局域网自签证书请关闭）
                </div>
                <div className="settings-hint">
                  关闭后 CalDAV 与 WebDAV 将跳过 SSL
                  证书校验，仅建议在可信局域网使用。
                </div>
              </div>
              <ToggleSwitch
                checked={nextcloud.verify_ssl}
                label="校验 SSL 证书"
                disabled={readOnly || saving}
                onChange={(next) =>
                  setNextcloud((current) => ({
                    ...current,
                    verify_ssl: next,
                  }))
                }
              />
            </div>
          </div>
        </div>
      ) : null}

      {isDiscord ? (
        <div className="settings-grid">
          <div className="settings-field settings-field-wide">
            <label
              className="settings-label"
              htmlFor={`plugin-discord-token-${plugin.plugin_id}`}
            >
              Bot Token（脱敏）
            </label>
            <input
              id={`plugin-discord-token-${plugin.plugin_id}`}
              type="password"
              className="settings-input"
              value={discord.bot_token}
              placeholder={
                discordToken.configured
                  ? `已配置 ${discordToken.masked}，留空不覆盖原密文`
                  : "尚未配置，可粘贴 Bot Token"
              }
              disabled={readOnly || saving}
              onChange={(event) =>
                setDiscord((current) => ({
                  ...current,
                  bot_token: event.target.value,
                }))
              }
              autoComplete="new-password"
              spellCheck={false}
            />
            <span className="settings-hint">
              敏感字段留空保存时不会发送 bot_token，不会覆盖后端原密文。
            </span>
          </div>
          <div className="settings-field settings-field-wide">
            <label
              className="settings-label"
              htmlFor={`plugin-discord-whitelist-${plugin.plugin_id}`}
            >
              白名单用户 ID（allowed_user_ids）
            </label>
            <input
              id={`plugin-discord-whitelist-${plugin.plugin_id}`}
              type="text"
              className="settings-input"
              value={discord.allowed_user_ids}
              placeholder="123456789, 987654321"
              disabled={readOnly || saving}
              onChange={(event) =>
                setDiscord((current) => ({
                  ...current,
                  allowed_user_ids: event.target.value,
                }))
              }
              spellCheck={false}
              autoComplete="off"
            />
            <span className="settings-hint">
              逗号或换行分隔；非白名单用户的消息会被直接忽略，防止陌生人
              操控管家。
            </span>
          </div>
          <div className="settings-field">
            <label
              className="settings-label"
              htmlFor={`plugin-discord-channel-${plugin.plugin_id}`}
            >
              默认频道 ID
            </label>
            <input
              id={`plugin-discord-channel-${plugin.plugin_id}`}
              type="text"
              className="settings-input"
              value={discord.default_channel_id}
              placeholder="可留空"
              disabled={readOnly || saving}
              onChange={(event) =>
                setDiscord((current) => ({
                  ...current,
                  default_channel_id: event.target.value,
                }))
              }
              spellCheck={false}
              autoComplete="off"
            />
          </div>
          <div className="settings-field settings-field-wide">
            <label
              className="settings-label"
              htmlFor={`plugin-discord-aliases-${plugin.plugin_id}`}
            >
              联系人别名（contact_aliases）
            </label>
            <textarea
              id={`plugin-discord-aliases-${plugin.plugin_id}`}
              className="settings-textarea settings-textarea-sm"
              rows={3}
              value={discord.contact_aliases}
              placeholder={"老王=123456789\n小李=987654321"}
              disabled={readOnly || saving}
              spellCheck={false}
              onChange={(event) =>
                setDiscord((current) => ({
                  ...current,
                  contact_aliases: event.target.value,
                }))
              }
            />
            <span className="settings-hint">
              每行一个 alias=id，用于让 LLM 用昵称定位联系人。
            </span>
          </div>
        </div>
      ) : null}

      {isHarness ? (
        <p className="settings-hint">
          服务器 Harness 为只读硬件探针（psutil / sysfs / 只读 Docker
          代理），无额外配置项；保存仅更新开关与工具风险级覆盖。
        </p>
      ) : null}

      {isMcp ? (
        <McpFields
          draft={mcpDraft}
          disabled={readOnly || saving}
          onChange={(patch) =>
            setMcpDraft((current) => ({
              ...current,
              ...patch,
            }))
          }
        />
      ) : null}

      {!isNextcloud &&
      !isDiscord &&
      !isHarness &&
      !isAvatar &&
      !isMcp ? (
        <p className="settings-hint">
          该内置插件暂无专属配置表单。
        </p>
      ) : null}

      <div className="plugin-tool-section">
        <div className="plugin-section-label">
          已注册工具与风险级覆盖
        </div>
        {plugin.tools.length === 0 ? (
          <p className="settings-hint">
            该插件当前没有注册工具。
          </p>
        ) : (
          <div className="plugin-tool-list">
            {plugin.tools.map((tool) => {
              const level =
                riskLevels[tool.name] ?? tool.risk_level;
              return (
                <div
                  key={tool.name}
                  className="plugin-tool-row"
                >
                  <div className="plugin-tool-info">
                    <div className="plugin-tool-name">
                      {tool.name}
                    </div>
                    <div className="plugin-tool-desc">
                      {tool.description ||
                        tool.display_label}
                    </div>
                    <div className="plugin-tool-default">
                      默认风险 {tool.default_risk}
                    </div>
                  </div>
                  <div className="plugin-tool-risk">
                    <select
                      className="settings-select settings-select-compact"
                      value={level}
                      disabled={readOnly || saving}
                      aria-label={`${tool.name} 风险级别`}
                      onChange={(event) => {
                        const value = event.target.value;
                        if (
                          value === "L1" ||
                          value === "L2" ||
                          value === "L3"
                        ) {
                          setRiskLevels((current) => ({
                            ...current,
                            [tool.name]: value,
                          }));
                        }
                      }}
                    >
                      {RISK_LEVELS.map((risk) => (
                        <option key={risk} value={risk}>
                          {risk}
                        </option>
                      ))}
                    </select>
                    <span className={riskBadgeClass(level)}>
                      当前 {level}
                    </span>
                  </div>
                </div>
              );
            })}
          </div>
        )}
      </div>

      {error !== null ? (
        <div
          className="settings-alert settings-alert-error"
          role="alert"
        >
          <AlertTriangle className="h-4 w-4 shrink-0" />
          <span className="min-w-0 break-words">{error}</span>
        </div>
      ) : null}

      <TestFeedback result={testResult} error={testError} />

      <div className="plugin-card-actions">
        <button
          type="button"
          className="settings-button settings-button-gold"
          onClick={() => {
            void handleSave();
          }}
          disabled={readOnly || saving || deleting}
          title={
            readOnly
              ? "只读插件，无法在此保存"
              : "保存开关、配置与工具风险级覆盖"
          }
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
          disabled={testDisabled}
          title={testTitle}
        >
          {testing ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : (
            <Plug className="h-3.5 w-3.5" />
          )}
          测试连通
        </button>
        {isMcp ? (
          <button
            type="button"
            className="settings-button settings-button-danger"
            onClick={() => {
              void handleDelete();
            }}
            disabled={deleting || saving}
          >
            {deleting ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Trash2 className="h-3.5 w-3.5" />
            )}
            删除 MCP
          </button>
        ) : null}
      </div>
    </article>
  );
}

function McpCreateForm({
  onCancel,
  onCreated,
}: {
  onCancel: () => void;
  onCreated: (created: PluginRecord) => void;
}) {
  const [name, setName] = useState("");
  const [enabled, setEnabled] = useState(true);
  const [draft, setDraft] = useState<McpConfigDraft>({
    transport: "sse",
    url: "",
    command: "",
    args: "",
    env: "",
    headers: "",
  });
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  const handleSubmit = async (): Promise<void> => {
    setError(null);
    const trimmedName = name.trim();
    if (!MCP_NAME_PATTERN.test(trimmedName)) {
      setError(
        "MCP Server 名称只能包含字母、数字、点、下划线和连字符（1~128 字符）。",
      );
      return;
    }
    const env = parseStringRecordJson(
      draft.env,
      "环境变量 env",
    );
    if (env.error !== null) {
      setError(env.error);
      return;
    }
    const headers = parseStringRecordJson(
      draft.headers,
      "请求头 headers",
    );
    if (headers.error !== null) {
      setError(headers.error);
      return;
    }

    const payload: McpServerCreateRequest = {
      name: trimmedName,
      transport: draft.transport,
      enabled,
    };
    if (draft.transport === "stdio") {
      const command = draft.command.trim();
      if (command.length === 0) {
        setError("stdio 传输方式必须填写 command。");
        return;
      }
      payload.command = command;
      payload.args = parseArgs(draft.args);
    } else {
      const url = draft.url.trim();
      if (url.length === 0) {
        setError(
          `${draft.transport} 传输方式必须填写 url。`,
        );
        return;
      }
      payload.url = url;
    }
    if (Object.keys(env.value).length > 0) {
      payload.env = env.value;
    }
    if (Object.keys(headers.value).length > 0) {
      payload.headers = headers.value;
    }

    setSubmitting(true);
    try {
      const created = await apiClient.createMcpServer(payload);
      onCreated(created);
    } catch (caught) {
      setError(getErrorMessage(caught));
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="plugin-create-panel">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="settings-section-title">
            新增外部 MCP Server
          </h3>
          <p className="settings-section-desc">
            调用 POST /api/plugins/mcp 注册新的 MCP 配置，支持 sse /
            streamable_http / stdio。
          </p>
        </div>
        <button
          type="button"
          className="settings-button settings-button-ghost"
          onClick={onCancel}
          disabled={submitting}
        >
          <X className="h-3.5 w-3.5" />
          取消
        </button>
      </div>

      <div className="settings-grid">
        <div className="settings-field">
          <label
            className="settings-label"
            htmlFor="plugin-mcp-create-name"
          >
            MCP Server 名称
          </label>
          <input
            id="plugin-mcp-create-name"
            type="text"
            className="settings-input"
            value={name}
            placeholder="filesystem"
            disabled={submitting}
            onChange={(event) => setName(event.target.value)}
            spellCheck={false}
            autoComplete="off"
          />
          <span className="settings-hint">
            后端会自动加上 mcp: 前缀，最终 plugin_id 为
            mcp:名称。
          </span>
        </div>
      </div>

      <div className="mt-3">
        <McpFields
          draft={draft}
          disabled={submitting}
          onChange={(patch) =>
            setDraft((current) => ({
              ...current,
              ...patch,
            }))
          }
        />
      </div>

      <div className="settings-toggle-row mt-3">
        <div className="min-w-0">
          <div className="settings-label">创建后立即启用</div>
          <div className="settings-hint">
            关闭时仍会创建配置，但不会注册其工具。
          </div>
        </div>
        <ToggleSwitch
          checked={enabled}
          label="创建后立即启用"
          disabled={submitting}
          onChange={setEnabled}
        />
      </div>

      {error !== null ? (
        <div
          className="settings-alert settings-alert-error mt-3"
          role="alert"
        >
          <AlertTriangle className="h-4 w-4 shrink-0" />
          <span className="min-w-0 break-words">{error}</span>
        </div>
      ) : null}

      <div className="settings-actions settings-actions-tight">
        <button
          type="button"
          className="settings-button settings-button-gold"
          onClick={() => {
            void handleSubmit();
          }}
          disabled={submitting}
        >
          {submitting ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : (
            <Plus className="h-3.5 w-3.5" />
          )}
          创建 MCP Server
        </button>
        <span className="settings-hint">
          创建成功后立即刷新 ToolRegistry，新工具将出现在对应卡片中。
        </span>
      </div>
    </div>
  );
}

export function PluginsMcpTab() {
  const showToast = useAppStore((state) => state.showToast);

  const [plugins, setPlugins] = useState<PluginRecord[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [showMcpForm, setShowMcpForm] = useState(false);

  const [logsExpanded, setLogsExpanded] = useState(false);
  const [logs, setLogs] = useState<ToolLogItem[] | null>(null);
  const [logsLoading, setLogsLoading] = useState(false);
  const [logsError, setLogsError] = useState<string | null>(null);
  const [logsHasMore, setLogsHasMore] = useState(false);

  const loadPlugins = useCallback(async (): Promise<void> => {
    setLoading(true);
    setError(null);
    try {
      const response = await apiClient.getPlugins();
      setPlugins(buildPluginList(response));
    } catch (caught) {
      setError(getErrorMessage(caught));
    } finally {
      setLoading(false);
    }
  }, []);

  const loadLogs = useCallback(async (): Promise<void> => {
    setLogsLoading(true);
    setLogsError(null);
    try {
      const response = await apiClient.getToolLogs(50);
      setLogs(response.items);
      setLogsHasMore(response.has_more);
    } catch (caught) {
      setLogsError(getErrorMessage(caught));
    } finally {
      setLogsLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadPlugins();
  }, [loadPlugins]);

  const handleUpdated = (updated: PluginRecord): void => {
    setPlugins((current) =>
      sortPluginList(
        current.map((plugin) =>
          plugin.plugin_id === updated.plugin_id
            ? updated
            : plugin,
        ),
      ),
    );
  };

  const handleDeleted = (pluginId: string): void => {
    setPlugins((current) =>
      current.filter(
        (plugin) => plugin.plugin_id !== pluginId,
      ),
    );
  };

  const handleCreated = (created: PluginRecord): void => {
    setPlugins((current) =>
      sortPluginList([...current, created]),
    );
    setShowMcpForm(false);
    showToast(
      `已新增外部 MCP Server ${created.plugin_id}`,
      "success",
    );
  };

  const handleToggleLogs = (): void => {
    const next = !logsExpanded;
    setLogsExpanded(next);
    if (next && logs === null && !logsLoading) {
      void loadLogs();
    }
  };

  const builtinCount = plugins.filter(
    (plugin) => plugin.plugin_type === "builtin",
  ).length;
  const mcpCount = plugins.filter(
    (plugin) => plugin.plugin_type === "mcp",
  ).length;

  return (
    <div className="settings-tab-panel">
      <section className="settings-section">
        <div className="settings-section-head">
          <Puzzle className="h-4 w-4 text-gold" />
          <h3 className="settings-section-title">
            插件与 MCP 中心
          </h3>
        </div>
        <p className="settings-section-desc">
          通过 GET /api/plugins 读取内置插件与外部 MCP Server。每张卡片
          支持独立开关、专属配置表单、工具风险级覆盖、保存与连通测试；
          敏感字段留空不会覆盖后端原密文。
        </p>
        <div className="settings-actions">
          <button
            type="button"
            className="settings-button"
            onClick={() => {
              void loadPlugins();
            }}
            disabled={loading}
          >
            <RefreshCw
              className={`h-3.5 w-3.5 ${
                loading ? "animate-spin" : ""
              }`}
            />
            刷新插件列表
          </button>
          <button
            type="button"
            className="settings-button settings-button-gold"
            onClick={() => setShowMcpForm(true)}
            disabled={showMcpForm}
          >
            <Plus className="h-3.5 w-3.5" />
            新增外部 MCP Server
          </button>
          <span className="settings-hint">
            内置 {builtinCount} 个 · 外部 MCP {mcpCount} 个 · 共{" "}
            {plugins.length} 个
          </span>
        </div>
      </section>

      {showMcpForm ? (
        <McpCreateForm
          onCancel={() => setShowMcpForm(false)}
          onCreated={handleCreated}
        />
      ) : null}

      {error !== null ? (
        <div
          className="settings-alert settings-alert-error"
          role="alert"
        >
          <AlertTriangle className="h-4 w-4 shrink-0" />
          <span className="min-w-0 break-words">
            插件列表读取失败：{error}
          </span>
        </div>
      ) : null}

      {loading && plugins.length === 0 ? (
        <p className="settings-hint">正在读取插件列表…</p>
      ) : null}

      <div className="plugin-card-list">
        {plugins.map((plugin) => (
          <PluginCard
            key={plugin.plugin_id}
            plugin={plugin}
            readOnly={plugin.plugin_id === "avatar"}
            onUpdated={handleUpdated}
            onDeleted={handleDeleted}
          />
        ))}
      </div>

      <section className="settings-section">
        <div className="settings-panel">
          <div className="audit-header">
            <div className="settings-section-head">
              <ScrollText className="h-4 w-4 text-gold" />
              <h3 className="settings-section-title">
                工具调用审计日志
              </h3>
            </div>
            <div className="audit-header-actions">
              <button
                type="button"
                className="settings-button settings-button-ghost"
                onClick={() => {
                  void loadLogs();
                }}
                disabled={logsLoading}
              >
                <RefreshCw
                  className={`h-3.5 w-3.5 ${
                    logsLoading ? "animate-spin" : ""
                  }`}
                />
                刷新
              </button>
              <button
                type="button"
                className="settings-button"
                onClick={handleToggleLogs}
                aria-expanded={logsExpanded}
              >
                {logsExpanded ? (
                  <ChevronUp className="h-3.5 w-3.5" />
                ) : (
                  <ChevronDown className="h-3.5 w-3.5" />
                )}
                {logsExpanded ? "收起日志" : "展开日志"}
              </button>
            </div>
          </div>
          <p className="settings-section-desc">
            来自 GET /api/tools/logs?limit=50，仅展示最近 50 条工具调用
            记录。
          </p>

          {logsExpanded ? (
            <div className="audit-table-wrap">
              {logsLoading && logs === null ? (
                <p className="settings-hint">
                  正在读取工具调用日志…
                </p>
              ) : null}
              {logsError !== null ? (
                <div
                  className="settings-alert settings-alert-error"
                  role="alert"
                >
                  <AlertTriangle className="h-4 w-4 shrink-0" />
                  <span className="min-w-0 break-words">
                    日志读取失败：{logsError}
                  </span>
                </div>
              ) : null}
              {logs !== null && logs.length === 0 ? (
                <p className="settings-hint">
                  暂无工具调用审计记录。
                </p>
              ) : null}
              {logs !== null && logs.length > 0 ? (
                <table className="audit-table">
                  <thead>
                    <tr>
                      <th>时间</th>
                      <th>工具名</th>
                      <th>风险级</th>
                      <th>状态</th>
                      <th>耗时</th>
                      <th>入参摘要</th>
                    </tr>
                  </thead>
                  <tbody>
                    {logs.map((item) => {
                      const status = statusBadge(item.status);
                      const args = summarizeArguments(
                        item.arguments_json,
                      );
                      return (
                        <tr key={item.id}>
                          <td className="audit-time">
                            {formatTime(item.created_at)}
                          </td>
                          <td>
                            <div className="audit-tool-name">
                              {item.tool_name}
                            </div>
                            <div className="audit-tool-plugin">
                              {item.plugin_id}
                            </div>
                          </td>
                          <td>
                            <span
                              className={riskBadgeClass(
                                item.risk_level,
                              )}
                            >
                              {item.risk_level}
                            </span>
                          </td>
                          <td>
                            <span className={status.className}>
                              {status.label}
                            </span>
                          </td>
                          <td className="audit-duration">
                            {item.duration_ms === null
                              ? "—"
                              : `${item.duration_ms} ms`}
                          </td>
                          <td>
                            <code
                              className="audit-args"
                              title={item.arguments_json}
                            >
                              {truncate(args, 90)}
                            </code>
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              ) : null}
              {logsHasMore ? (
                <p className="settings-hint audit-footnote">
                  仅显示最近 50 条，仍有更早的记录。
                </p>
              ) : null}
            </div>
          ) : null}
        </div>
      </section>
    </div>
  );
}

export default PluginsMcpTab;
