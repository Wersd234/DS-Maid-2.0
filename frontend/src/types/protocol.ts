/**
 * Frontend protocol types.
 *
 * This file is the TypeScript mirror of `docs/03_API_AND_WS_CONTRACT.md`.
 * REST paths, field names, WebSocket event names and payload keys must stay
 * identical to that document. Extra backend-only fields are intentionally not
 * added here so that the contract remains the single source of truth.
 */

// ---------------------------------------------------------------------------
// Shared semantic and renderer types (docs/04_FRONTEND_3D_L2D_ECO.md §1)
// ---------------------------------------------------------------------------

export type RenderMode = "live2d" | "minimal";
export type MoodType =
  | "normal"
  | "happy"
  | "thinking"
  | "worried"
  | "pout"
  | "sleepy";
export type ActionType = "none" | "bow" | "wave" | "note" | "remind" | "sit";
export type IdleTarget = "window" | "table" | "cabinet" | "bed" | null;
export type AvatarBodyType =
  | "默认体型"
  | "体型1"
  | "体型2";
export type AvatarExpressionName =
  | "屑屑眼"
  | "黑脸"
  | "加载"
  | "爱心眼"
  | "> <"
  | "脸红"
  | "流泪"
  | "流冷汗"
  | "圈圈眼"
  | "兔牙";
export type AvatarMotionName =
  | "举手"
  | "竖手指"
  | "脱袖"
  | "待机";

export interface AvatarAppearancePayload {
  accessories: Record<string, boolean>;
  body_type: AvatarBodyType | null;
  expression: AvatarExpressionName | null;
  motion: AvatarMotionName | null;
  reset_expression: boolean;
}

export type EcoMode = "active" | "eco_sleep";
export type EcoReason =
  | "tab_hidden"
  | "idle_timeout"
  | "user_away"
  | "manual";

export type ChatChannel =
  | "web_voice"
  | "web_text"
  | "im_discord"
  | "im_qq"
  | "proactive";
export type ChatRole = "user" | "assistant" | "tool" | "system";
export type ToolStatus = "running" | "succeeded" | "failed";
export type PresenceStatus = "present" | "away";

export type Live2dBgType = "image_fx" | "video";
export type SettingsTestTarget =
  | "llm"
  | "ezviz"
  | "tts"
  | "nextcloud"
  | "discord"
  | "harness";
export type RiskLevel = "L1" | "L2" | "L3";

export interface AvatarMoodBinding {
  vrm_blendshape: string;
  live2d_expression: string;
}

export interface AvatarActionBinding {
  vrm_animation: string;
  live2d_motion_group: string;
}

export interface AvatarBindingConfig {
  mood_map: Record<MoodType, AvatarMoodBinding>;
  action_map: Record<ActionType, AvatarActionBinding>;
}

// ---------------------------------------------------------------------------
// Error envelope (contract §1)
// ---------------------------------------------------------------------------

export interface ApiErrorDetail {
  code: string;
  message: string;
  detail?: string | null;
}

export interface ApiErrorResponse {
  error: ApiErrorDetail;
}

// ---------------------------------------------------------------------------
// Health and hardware metrics (contract §2.1)
// ---------------------------------------------------------------------------

export interface LlmComponent {
  configured: boolean;
  connected: boolean;
  model: string;
}

export interface EzvizComponent {
  enabled: boolean;
  connected: boolean;
}

export interface AudioWakeComponent {
  enabled: boolean;
  state: string;
  stt_backend?: string;
  model_ready?: boolean;
}

export interface VisionComponent {
  enabled: boolean;
  user_present: boolean | null;
}

export interface DiscordComponent {
  enabled: boolean;
  connected: boolean;
}

export interface NextcloudComponent {
  enabled: boolean;
  connected: boolean;
}

export interface HealthComponents {
  llm: LlmComponent;
  ezviz: EzvizComponent;
  audio_wake: AudioWakeComponent;
  vision: VisionComponent;
  discord: DiscordComponent;
  nextcloud: NextcloudComponent;
}

export interface HealthResponse {
  status: "ok";
  version: string;
  components: HealthComponents;
  active_visual_clients: number;
  dnd_until: string | null;
}

export interface GpuMetrics {
  available: boolean;
  name: string | null;
  temp_c: number | null;
  vram_used_mb: number | null;
  vram_total_mb: number | null;
  utilization_pct: number | null;
}

export interface SystemMetricsResponse {
  cpu_percent: number;
  cpu_temp_c: number | null;
  memory_used_gb: number;
  memory_total_gb: number;
  memory_percent: number;
  disk_free_gb: number;
  gpu: GpuMetrics;
  sampled_at: string;
}

// ---------------------------------------------------------------------------
// Chat, tool approval and proactive DND (contract §2.2)
// ---------------------------------------------------------------------------

export interface ChatHistoryItem {
  id: string;
  session_id: string;
  channel: ChatChannel;
  role: ChatRole;
  content: string;
  clean_text: string | null;
  mood: MoodType | null;
  action: ActionType | null;
  tool_name: string | null;
  created_at: string;
}

export interface ChatHistoryQuery {
  session_id?: string;
  limit?: number;
  before_id?: string;
}

export interface ChatHistoryResponse {
  items: ChatHistoryItem[];
  has_more: boolean;
}

export interface ChatSendRequest {
  text: string;
  channel: ChatChannel;
  session_id: string;
  enable_tts: boolean;
}

export interface ChatSendResponse {
  message_id: string;
  status: "accepted";
}

export interface ToolConfirmRequest {
  approved: boolean;
}

export interface ToolConfirmResponse {
  audit_id: string;
  status: "approved" | "rejected";
}

export interface ToolLogItem {
  id: string;
  tool_name: string;
  plugin_id: string;
  risk_level: RiskLevel;
  arguments_json: string;
  status: string;
  result_summary: string | null;
  error_message: string | null;
  duration_ms: number | null;
  created_at: string;
}

export interface ToolLogsResponse {
  items: ToolLogItem[];
  count: number;
  has_more: boolean;
}

export interface DndRequest {
  minutes: number;
}

export interface DndResponse {
  dnd_until: string | null;
}

// ---------------------------------------------------------------------------
// Settings centre (contract §2.3)
// ---------------------------------------------------------------------------

export interface SecretMask {
  configured: boolean;
  masked: string;
}

export interface LlmSettings {
  base_url: string;
  api_key: SecretMask;
  chat_model: string;
  vision_model: string;
  temperature: number;
  max_context_messages: number;
}

export interface LlmModelsRequest {
  base_url?: string;
  api_key?: string;
}

export interface LlmModelsResponse {
  ok: boolean;
  models: string[];
  count?: number;
  message: string;
}

export interface DisplayEcoSettings {
  render_mode: RenderMode;
  active_vrm_file: string | null;
  active_room_glb: string | null;
  active_live2d_model: string | null;
  live2d_bg_type: Live2dBgType;
  live2d_bg_day: string | null;
  live2d_bg_night: string | null;
  live2d_bg_video_day: string | null;
  live2d_bg_video_night: string | null;
  live2d_bg_fx_enabled: boolean;
  live2d_bg_parallax: boolean;
  target_fps: number;
  eco_auto_enabled: boolean;
  eco_hidden_delay_sec: number;
  eco_idle_timeout_min: number;
  eco_away_timeout_min: number;
}

export interface PersonaSettings {
  active_card_file: string;
  user_title: string;
}

export interface EzvizSettings {
  enabled: boolean;
  ip: string;
  port: number;
  username: string;
  verification_code: SecretMask;
  stream_path: string;
}

export interface AudioSettings {
  enabled: boolean;
  wake_words: string[];
  wake_sensitivity: number;
  stt_provider: string;
  stt_backend: string;
  stt_api_url: string;
  followup_window_sec: number;
  tts_enabled: boolean;
  tts_provider: string;
  tts_base_url: string;
  jingjing_default_ref: string;
  jingjing_cfg_scale: number;
  tts_fallback_edge: boolean;
  tts_fallback_provider: string;
  tts_voice_id: string;
  edge_tts_voice: string;
  ezviz_speaker_enabled: boolean;
  echo_gate_ms: number;
}

export interface VisionSettings {
  enabled: boolean;
  sample_interval_sec: number;
  sit_remind_minutes: number;
  cooldown_minutes: number;
  privacy_quiet_start: string;
  privacy_quiet_end: string;
}

export interface SettingsResponse {
  llm: LlmSettings;
  display_eco: DisplayEcoSettings;
  persona: PersonaSettings;
  ezviz: EzvizSettings;
  audio: AudioSettings;
  vision: VisionSettings;
}

export type SettingsSection = keyof SettingsResponse;

/**
 * PUT bodies for secrets accept a plaintext string. The GET representation
 * (`SecretMask`) is deliberately not accepted here: sending a mask back would
 * overwrite the stored credential with a placeholder.
 */
export type LlmSettingsUpdate = Partial<Omit<LlmSettings, "api_key">> & {
  api_key?: string;
};
export type DisplayEcoSettingsUpdate = Partial<DisplayEcoSettings>;
export type PersonaSettingsUpdate = Partial<PersonaSettings>;
export type EzvizSettingsUpdate = Partial<
  Omit<EzvizSettings, "verification_code">
> & {
  verification_code?: string;
};
export type AudioSettingsUpdate = Partial<AudioSettings>;
export type VisionSettingsUpdate = Partial<VisionSettings>;

export interface SettingsUpdateBySection {
  llm: LlmSettingsUpdate;
  display_eco: DisplayEcoSettingsUpdate;
  persona: PersonaSettingsUpdate;
  ezviz: EzvizSettingsUpdate;
  audio: AudioSettingsUpdate;
  vision: VisionSettingsUpdate;
}

export interface SettingsTestResponse {
  ok: boolean;
  latency_ms: number | null;
  summary: string;
  message?: string;
  provider_used?: string;
  fallback_used?: boolean;
  audio_url?: string | null;
}

// ---------------------------------------------------------------------------
// Plugins and external MCP servers (contract §2.4)
// ---------------------------------------------------------------------------

export type PluginType = "builtin" | "mcp";
export type McpTransport = "sse" | "streamable_http" | "stdio";

export interface PluginToolInfo {
  name: string;
  description: string;
  default_risk: RiskLevel;
  risk_level: RiskLevel;
  display_label: string;
  parameters_schema: Record<string, unknown>;
}

export interface PluginRecord {
  plugin_id: string;
  plugin_type: PluginType;
  enabled: boolean;
  config: Record<string, unknown>;
  risk_overrides: Record<string, RiskLevel>;
  updated_at: string | null;
  label: string;
  description: string;
  tools: PluginToolInfo[];
}

export interface PluginsResponse {
  plugins: PluginRecord[];
  mcp_servers: PluginRecord[];
  count: number;
}

export interface PluginUpdateRequest {
  enabled?: boolean;
  config?: Record<string, unknown>;
  risk_overrides?: Record<string, RiskLevel>;
}

export interface McpServerCreateRequest {
  plugin_id?: string;
  name?: string;
  transport?: McpTransport;
  enabled?: boolean;
  url?: string;
  command?: string;
  args?: string[];
  env?: Record<string, string>;
  headers?: Record<string, string>;
  config?: Record<string, unknown>;
}

export interface McpServerDeleteResponse {
  plugin_id: string;
  deleted: boolean;
  status: "ok";
}

// ---------------------------------------------------------------------------
// Persona cards (contract §2.5)
// ---------------------------------------------------------------------------

export interface PersonaCardMeta {
  filename: string;
  card_id: string | null;
  name: string | null;
  aliases: string[];
  language: string | null;
  valid: boolean;
  active: boolean;
  error: string | null;
  size_bytes: number;
}

export interface PersonaCardsResponse {
  cards: PersonaCardMeta[];
  items: PersonaCardMeta[];
  count: number;
  active_card_file: string | null;
}

export interface PersonaCardDetail {
  filename: string;
  card_id: string;
  active: boolean;
  valid: boolean;
  yaml: string;
  raw_yaml: string;
  parsed: Record<string, unknown>;
}

export type PersonaAvatarBinding = AvatarBindingConfig & {
  tts?: Record<string, unknown>;
};

export interface PersonaCardSaveResponse extends PersonaCardDetail {
  reloaded: boolean;
  avatar_binding: PersonaAvatarBinding;
}

// ---------------------------------------------------------------------------
// External model assets (contract §2.6)
// ---------------------------------------------------------------------------

export type AssetCategory = "vrm" | "live2d" | "room";
export type AssetScanCategory =
  | "vrm"
  | "live2d"
  | "background"
  | "room";

export interface AssetItem {
  category: AssetScanCategory;
  path: string;
  url: string;
  expressions?: string[];
  motions?: string[];
}

export interface AssetsListResponse {
  vrm: string[];
  live2d: string[];
  backgrounds: string[];
  room: string[];
  rooms: string[];
  items: AssetItem[];
  count: number;
}

export interface AssetUploadResponse {
  ok: boolean;
  category: AssetCategory;
  filename: string;
  size_bytes: number;
  path?: string;
  url?: string;
  files?: string[];
  model3_json?: string[];
}

// ---------------------------------------------------------------------------
// Long-term memories (contract §2.7)
// ---------------------------------------------------------------------------

export interface MemoryItem {
  id: string;
  category: string;
  content: string;
  importance: number;
  source_channel: string;
  enabled: boolean;
  created_at: string;
  updated_at: string;
}

export interface MemoriesResponse {
  items: MemoryItem[];
  memories: MemoryItem[];
  count: number;
}

export interface MemoryCreateRequest {
  category: string;
  content: string;
  importance: number;
}

export interface MemoryUpdateRequest {
  category?: string;
  content?: string;
  importance?: number;
  enabled?: boolean;
}

export interface MemoryDeleteResponse {
  id: string;
  deleted: boolean;
  status: "ok";
}

// ---------------------------------------------------------------------------
// WebSocket envelopes (contract §3)
// ---------------------------------------------------------------------------

export interface WsFrame<TType extends string, TPayload> {
  type: TType;
  ts: string;
  payload: TPayload;
}

// --- Client -> Server events ----------------------------------------------

export interface ClientHelloPayload {
  client_id: string;
  render_mode: RenderMode;
  eco_mode: EcoMode;
}

export interface ClientEcoStatePayload {
  eco_mode: EcoMode;
  reason: EcoReason;
}

export interface ChatSendPayload {
  text: string;
  channel: ChatChannel;
  enable_tts: boolean;
}

export interface ChatCancelPayload {
  message_id?: string;
}

export interface AudioPlaybackStatePayload {
  playing: boolean;
  message_id: string;
}

export type AudioInterruptPayload = Record<string, never>;
export type PingPayload = Record<string, never>;

export interface ToolConfirmReplyPayload {
  audit_id: string;
  approved: boolean;
}

export interface ClientEventPayloadMap {
  "client.hello": ClientHelloPayload;
  "client.eco_state": ClientEcoStatePayload;
  "chat.send": ChatSendPayload;
  "chat.cancel": ChatCancelPayload;
  "audio.playback_state": AudioPlaybackStatePayload;
  "audio.interrupt": AudioInterruptPayload;
  "tool.confirm_reply": ToolConfirmReplyPayload;
  "ping": PingPayload;
}

export type ClientEventType = keyof ClientEventPayloadMap;
export type ClientEventOf<T extends ClientEventType> = WsFrame<
  T,
  ClientEventPayloadMap[T]
>;
export type ClientEvent = ClientEventOf<ClientEventType>;

// --- Server -> Client events ----------------------------------------------

export type PongPayload = Record<string, never>;

export interface ChatUserEchoPayload {
  message_id: string;
  channel: ChatChannel;
  text: string;
}

export interface ChatDeltaPayload {
  message_id: string;
  delta: string;
}

export interface ChatDonePayload {
  message_id: string;
  clean_text: string;
  mood: MoodType;
  action: ActionType;
  cancelled?: boolean;
}

export interface AvatarStatePayload {
  mood: MoodType;
  action: ActionType;
  speaking: boolean;
  idle_target: IdleTarget;
}

export interface AudioPlayPayload {
  message_id: string;
  audio_url: string;
  text: string;
  is_instant_wake: boolean;
  mood?: string;
  provider?: string;
  fallback_used?: boolean;
}

export interface ToolStatusPayload {
  audit_id: string;
  tool_name: string;
  display_label: string;
  status: ToolStatus;
}

export interface ToolConfirmRequestPayload {
  audit_id: string;
  tool_name: string;
  plugin_id: string;
  summary: string;
  arguments: Record<string, unknown>;
  expires_in_sec: number;
}

export interface PresenceUpdatePayload {
  status: PresenceStatus;
  away_minutes: number;
  continuous_sit_minutes: number;
}

export interface SystemMetricsPayload {
  cpu_percent: number;
  memory_percent: number;
  gpu_temp_c: number | null;
  alert: string | null;
}

export interface PersonaReloadedPayload {
  card_id: string;
  avatar_binding: PersonaAvatarBinding;
}

export interface ServerErrorPayload {
  code: string;
  message: string;
}

export interface ServerEventPayloadMap {
  pong: PongPayload;
  "chat.user_echo": ChatUserEchoPayload;
  "chat.delta": ChatDeltaPayload;
  "chat.done": ChatDonePayload;
  "avatar.state": AvatarStatePayload;
  "avatar.appearance": AvatarAppearancePayload;
  "audio.play": AudioPlayPayload;
  "tool.status": ToolStatusPayload;
  "tool.confirm_request": ToolConfirmRequestPayload;
  "presence.update": PresenceUpdatePayload;
  "system.metrics": SystemMetricsPayload;
  "persona.reloaded": PersonaReloadedPayload;
  error: ServerErrorPayload;
}

export type ServerEventType = keyof ServerEventPayloadMap;
export type ServerEventOf<T extends ServerEventType> = WsFrame<
  T,
  ServerEventPayloadMap[T]
>;
export type ServerEvent = ServerEventOf<ServerEventType>;

export const CLIENT_EVENT_TYPES: readonly ClientEventType[] = [
  "client.hello",
  "client.eco_state",
  "chat.send",
  "chat.cancel",
  "audio.playback_state",
  "audio.interrupt",
  "tool.confirm_reply",
  "ping",
];

export const SERVER_EVENT_TYPES: readonly ServerEventType[] = [
  "pong",
  "chat.user_echo",
  "chat.delta",
  "chat.done",
  "avatar.state",
  "avatar.appearance",
  "audio.play",
  "tool.status",
  "tool.confirm_request",
  "presence.update",
  "system.metrics",
  "persona.reloaded",
  "error",
];
