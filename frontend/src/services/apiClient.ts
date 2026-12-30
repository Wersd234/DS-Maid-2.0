import type * as Protocol from "../types/protocol";

const DEFAULT_TIMEOUT_MS = 15_000;

interface RequestOptions {
  method?: "GET" | "POST" | "PUT" | "DELETE";
  /** JSON request body. Serialized automatically. */
  json?: unknown;
  /** Raw body (used by multipart asset uploads). */
  body?: BodyInit;
  timeoutMs?: number;
}

/**
 * Error raised for every failed REST call. The backend error envelope
 * `{ error: { code, message, detail } }` is preserved verbatim.
 */
export class ApiClientError extends Error {
  readonly code: string;
  readonly status: number;
  readonly detail: string | null;

  constructor(
    message: string,
    code: string,
    status: number,
    detail: string | null,
  ) {
    super(message);
    this.name = "ApiClientError";
    this.code = code;
    this.status = status;
    this.detail = detail;
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function createApiError(
  body: unknown,
  status: number,
  statusText: string,
): ApiClientError {
  if (isRecord(body) && isRecord(body.error)) {
    const rawCode = body.error.code;
    const rawMessage = body.error.message;
    const rawDetail = body.error.detail;
    const code =
      typeof rawCode === "string" && rawCode.length > 0
        ? rawCode
        : `HTTP_${status}`;
    const message =
      typeof rawMessage === "string" && rawMessage.length > 0
        ? rawMessage
        : statusText || "请求失败";
    const detail = typeof rawDetail === "string" ? rawDetail : null;
    return new ApiClientError(message, code, status, detail);
  }
  return new ApiClientError(
    statusText || "请求失败",
    `HTTP_${status}`,
    status,
    null,
  );
}

/** Convert an unknown thrown value into a human-readable message. */
export function getErrorMessage(error: unknown): string {
  if (error instanceof ApiClientError) {
    return error.message;
  }
  if (error instanceof Error) {
    return error.message;
  }
  return "请求失败";
}

function buildQuery(
  params: Record<string, string | number | boolean | undefined | null>,
): string {
  const pairs: string[] = [];
  for (const [key, value] of Object.entries(params)) {
    if (value === undefined || value === null) {
      continue;
    }
    pairs.push(
      `${encodeURIComponent(key)}=${encodeURIComponent(String(value))}`,
    );
  }
  return pairs.length > 0 ? `?${pairs.join("&")}` : "";
}

async function request<T>(
  path: string,
  options: RequestOptions = {},
): Promise<T> {
  const method = options.method ?? "GET";
  const controller = new AbortController();
  const timeoutId = window.setTimeout(
    () => controller.abort(),
    options.timeoutMs ?? DEFAULT_TIMEOUT_MS,
  );

  const headers: Record<string, string> = { Accept: "application/json" };
  let body: BodyInit | undefined;
  if (options.json !== undefined) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.json);
  } else if (options.body !== undefined) {
    body = options.body;
  }

  try {
    const response = await fetch(path, {
      method,
      headers,
      body,
      signal: controller.signal,
    });

    const text = await response.text();
    let parsed: unknown = null;
    if (text.length > 0) {
      try {
        parsed = JSON.parse(text) as unknown;
      } catch {
        parsed = null;
      }
    }

    if (!response.ok) {
      throw createApiError(parsed, response.status, response.statusText);
    }
    if (text.length === 0) {
      return undefined as T;
    }
    return parsed as T;
  } catch (error) {
    if (error instanceof ApiClientError) {
      throw error;
    }
    if (
      error instanceof DOMException &&
      error.name === "AbortError"
    ) {
      throw new ApiClientError(
        "请求超时或已取消",
        "REQUEST_TIMEOUT",
        0,
        null,
      );
    }
    throw new ApiClientError(getErrorMessage(error), "NETWORK_ERROR", 0, null);
  } finally {
    window.clearTimeout(timeoutId);
  }
}

/**
 * Thin typed wrapper around the REST contract. Every URL stays relative so
 * the Vite dev proxy and Nginx can forward `/api` to `maid-core`.
 */
export const apiClient = {
  // --- health and hardware metrics -------------------------------------
  getHealth: () => request<Protocol.HealthResponse>("/api/health"),

  getSystemMetrics: () =>
    request<Protocol.SystemMetricsResponse>("/api/system/metrics"),

  // --- chat, tools and proactive DND -----------------------------------
  getChatHistory: (
    params: Protocol.ChatHistoryQuery = {},
  ) =>
    request<Protocol.ChatHistoryResponse>(
      `/api/chat/history${buildQuery({
        session_id: params.session_id ?? "main",
        limit: params.limit ?? 50,
        before_id: params.before_id,
      })}`,
    ),

  sendChat: (payload: Protocol.ChatSendRequest) =>
    request<Protocol.ChatSendResponse>("/api/chat/send", {
      method: "POST",
      json: payload,
    }),

  confirmTool: (auditId: string, approved: boolean) =>
    request<Protocol.ToolConfirmResponse>(
      `/api/tools/confirm/${encodeURIComponent(auditId)}`,
      {
        method: "POST",
        json: { approved } satisfies Protocol.ToolConfirmRequest,
      },
    ),

  getToolLogs: (limit = 50) =>
    request<Protocol.ToolLogsResponse>(
      `/api/tools/logs${buildQuery({ limit })}`,
    ),

  setDnd: (minutes: number) =>
    request<Protocol.DndResponse>("/api/proactive/dnd", {
      method: "POST",
      json: { minutes } satisfies Protocol.DndRequest,
    }),

  // --- settings centre --------------------------------------------------
  getSettings: () => request<Protocol.SettingsResponse>("/api/settings"),

  updateSettings: <K extends Protocol.SettingsSection>(
    section: K,
    payload: Protocol.SettingsUpdateBySection[K],
  ) =>
    request<Protocol.SettingsResponse[K]>(`/api/settings/${section}`, {
      method: "PUT",
      json: payload,
    }),

  testSettings: (target: Protocol.SettingsTestTarget) =>
    request<Protocol.SettingsTestResponse>(
      `/api/settings/test/${encodeURIComponent(target)}`,
      { method: "POST" },
    ),

  fetchLlmModels: (payload: Protocol.LlmModelsRequest = {}) =>
    request<Protocol.LlmModelsResponse>("/api/settings/llm/models", {
      method: "POST",
      json: payload,
    }),

  // --- plugins and MCP --------------------------------------------------
  getPlugins: () => request<Protocol.PluginsResponse>("/api/plugins"),

  updatePlugin: (
    pluginId: string,
    payload: Protocol.PluginUpdateRequest,
  ) =>
    request<Protocol.PluginRecord>(
      `/api/plugins/${encodeURIComponent(pluginId)}`,
      { method: "PUT", json: payload },
    ),

  createMcpServer: (payload: Protocol.McpServerCreateRequest) =>
    request<Protocol.PluginRecord>("/api/plugins/mcp", {
      method: "POST",
      json: payload,
    }),

  deleteMcpServer: (pluginId: string) =>
    request<Protocol.McpServerDeleteResponse>(
      `/api/plugins/mcp/${encodeURIComponent(pluginId)}`,
      { method: "DELETE" },
    ),

  // --- persona cards ----------------------------------------------------
  getPersonaCards: () =>
    request<Protocol.PersonaCardsResponse>("/api/persona/cards"),

  getPersonaCard: (filename: string) =>
    request<Protocol.PersonaCardDetail>(
      `/api/persona/cards/${encodeURIComponent(filename)}`,
    ),

  putPersonaCard: (filename: string, yaml: string) =>
    request<Protocol.PersonaCardSaveResponse>(
      `/api/persona/cards/${encodeURIComponent(filename)}`,
      { method: "PUT", json: { yaml } },
    ),

  // --- external model assets -------------------------------------------
  getAssetsList: () =>
    request<Protocol.AssetsListResponse>("/api/assets/list"),

  uploadAsset: (category: Protocol.AssetCategory, file: File) => {
    const form = new FormData();
    form.append("file", file);
    return request<Protocol.AssetUploadResponse>(
      `/api/assets/upload${buildQuery({ category })}`,
      { method: "POST", body: form },
    );
  },

  // --- long-term memories ----------------------------------------------
  getMemories: () =>
    request<Protocol.MemoriesResponse>("/api/memories"),

  createMemory: (payload: Protocol.MemoryCreateRequest) =>
    request<Protocol.MemoryItem>("/api/memories", {
      method: "POST",
      json: payload,
    }),

  updateMemory: (
    memoryId: string,
    payload: Protocol.MemoryUpdateRequest,
  ) =>
    request<Protocol.MemoryItem>(
      `/api/memories/${encodeURIComponent(memoryId)}`,
      { method: "PUT", json: payload },
    ),

  deleteMemory: (memoryId: string) =>
    request<Protocol.MemoryDeleteResponse>(
      `/api/memories/${encodeURIComponent(memoryId)}`,
      { method: "DELETE" },
    ),
};
