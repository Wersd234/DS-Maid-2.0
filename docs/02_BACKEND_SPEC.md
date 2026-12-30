# 02 · Python 后端核心架构、数据库、插件与多模态规格

> **后台开发语言硬约束**：本项目后台（`backend/app/`）**全部使用 Python 3.12 + FastAPI + asyncio 开发**，所有接口输出格式必须严格遵守 `docs/03_API_AND_WS_CONTRACT.md`。

---

## 1. SQLite 数据库 Schema（`backend/app/core/database.py`）

使用 `aiosqlite` 管理单文件数据库 `/app/data/db/maid.db`，应用启动时在 `lifespan` 中自动执行 `CREATE TABLE IF NOT EXISTS` 并启用 `PRAGMA journal_mode=WAL;` 与 `PRAGMA foreign_keys=ON;`。

```sql
-- 1. 统一配置键值表（按模块分组存储 JSON，敏感字段先经 Fernet 加密再存密文）
CREATE TABLE IF NOT EXISTS app_settings (
    section         TEXT PRIMARY KEY,        -- 'llm' | 'display_eco' | 'ezviz' | 'audio' | 'vision' | 'persona'
    config_json     TEXT NOT NULL,           -- JSON 字符串（敏感项存为 {"__enc__": "<fernet_token>"}）
    updated_at      TEXT NOT NULL
);

-- 2. 插件与 MCP Server 配置表
CREATE TABLE IF NOT EXISTS plugin_configs (
    plugin_id       TEXT PRIMARY KEY,        -- 'harness' | 'nextcloud' | 'discord' | 'mcp:<name>'
    plugin_type     TEXT NOT NULL,           -- 'builtin' | 'mcp'
    enabled         INTEGER NOT NULL DEFAULT 0,
    risk_overrides  TEXT NOT NULL DEFAULT '{}', -- JSON: {"tool_name": "L1"|"L2"|"L3"}
    config_json     TEXT NOT NULL DEFAULT '{}', -- 含加密凭据
    updated_at      TEXT NOT NULL
);

-- 3. 统一多端对话消息表（Web / 语音 / Discord / QQ 共享主线）
CREATE TABLE IF NOT EXISTS messages (
    id              TEXT PRIMARY KEY,        -- UUIDv4
    session_id      TEXT NOT NULL DEFAULT 'main',
    channel         TEXT NOT NULL,           -- 'web_voice' | 'web_text' | 'im_discord' | 'im_qq' | 'proactive'
    role            TEXT NOT NULL,           -- 'user' | 'assistant' | 'tool' | 'system'
    content         TEXT NOT NULL,
    clean_text      TEXT,                    -- 剥离 [mood:...][action:...] 后的纯文本
    mood            TEXT,                    -- 情绪标签
    action          TEXT,                    -- 动作标签
    tool_calls_json TEXT,                    -- 若 role='assistant' 且调用了工具
    tool_call_id    TEXT,                    -- 若 role='tool'
    tool_name       TEXT,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session_time ON messages(session_id, created_at DESC);

-- 4. 工具调用与 L3 审批审计日志表
CREATE TABLE IF NOT EXISTS tool_audit_logs (
    id              TEXT PRIMARY KEY,
    tool_name       TEXT NOT NULL,
    plugin_id       TEXT NOT NULL,
    risk_level      TEXT NOT NULL,           -- 'L1' | 'L2' | 'L3'
    arguments_json  TEXT NOT NULL,
    status          TEXT NOT NULL,           -- 'pending_confirm' | 'approved' | 'rejected' | 'succeeded' | 'failed'
    result_summary  TEXT,
    error_message   TEXT,
    duration_ms     INTEGER,
    created_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_audit_time ON tool_audit_logs(created_at DESC);

-- 5. 长期记忆与用户画像表
CREATE TABLE IF NOT EXISTS memories (
    id              TEXT PRIMARY KEY,
    category        TEXT NOT NULL,           -- 'preference' | 'habit' | 'fact' | 'schedule_note'
    content         TEXT NOT NULL,
    importance      INTEGER NOT NULL DEFAULT 3, -- 1~5
    source_channel  TEXT NOT NULL DEFAULT 'manual',
    enabled         INTEGER NOT NULL DEFAULT 1,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

-- 6. 主动关怀冷却与临时勿扰表
CREATE TABLE IF NOT EXISTS proactive_state (
    key             TEXT PRIMARY KEY,        -- 'cooldown:sit_long' | 'cooldown:late_night' | 'dnd_until' | 'alert:gpu_hot'
    value_text      TEXT NOT NULL,           -- ISO8601 时间戳或状态值
    updated_at      TEXT NOT NULL
);
```

---

## 2. 凭据加密与脱敏规范（`backend/app/core/crypto.py`）

- **主密钥来源**：优先读取环境变量 `MAID_MASTER_KEY`；若为空，首次启动调用 `Fernet.generate_key()` 自动生成并写入 `/app/data/db/.master.key`（文件权限设为 `0o600`）。
- **加密标记约定**：所有敏感字段（`api_key`、`password`、`app_password`、`bot_token`、`rtsp_verification_code`）写入数据库 JSON 时存储为 `{"__enc__": "<token>"}`。
- **响应脱敏**：通过 REST API 返回给前端时，将加密字段统一替换为：
  ```json
  { "configured": true, "masked": "****ab12" }
  ```
- **保留原密文逻辑**：前端保存设置时，如果某个敏感字段传回 `null`、`""` 或与掩码相同，后端必须**保留数据库原有密文不变**；仅当用户显式传入新明文时才重新加密覆盖。

---

## 3. 角色人设卡加载与标签解析

### 3.1 `PersonaManager`（`backend/app/core/persona.py`）
- 启动时从 `/app/character_cards/` 加载当前激活的 YAML 文件（默认 `deepseek_maid.yaml`），使用 Pydantic 模型校验 7 个顶层块（`meta`、`identity`、`personality`、`channel_styles`、`prompts`、`triggers`、`avatar_binding`）。
- 提供 `build_system_prompt(channel: str, user_title: str, memories: list[str], vision_context: str | None) -> str`：
  1. 替换 `base_system_prompt` 中的 `{{char_name}}`、`{{user_title}}`、`{{current_time}}`（带星期几）、`{{channel_name}}`、`{{user_memory}}`、`{{vision_context}}`。
  2. 拼接 `channel_styles[channel].instruction`。
- 提供 `reload(card_id: str)` 支持前端编辑 YAML 后立即热生效，无需重启容器。

### 3.2 标签解析与 TTS 清洗（`backend/app/agent/tag_parser.py`）
- 正则匹配句首情绪与动作标签：
  ```python
  TAG_PATTERN = re.compile(r"^\s*(?:\[mood:([a-z_]+)\])?\s*(?:\[action:([a-z_]+)\])?\s*", re.IGNORECASE)
  ```
- 校验枚举白名单：
  - `mood` 允许值：`normal | happy | thinking | worried | pout | sleepy`（非法值降级为 `normal`）
  - `action` 允许值：`none | bow | wave | note | remind | sit`（非法值降级为 `none`）
- **流式解析注意事项**：LLM 流式返回前 20~40 个字符可能正好截断在 `[mood:hap` 处。因此 `StreamTagBuffer` 必须先缓冲开头字符直到遇到完整标签结束或确认开头不是 `[`，再立即派发 `avatar.state` 事件，并将**剥离控制标签后的正文**流式发往 `chat.delta`。
- **TTS 文本清洗函数 `sanitize_for_tts(text: str, provider: str) -> str`**：
  - 始终剥离 `[mood:...]`、`[action:...]`、Markdown 符号（`*`、`#`、`` ` ``）、URL 链接与连续空白；
  - **关键适配（`jingjing_breeze`）**：当 `provider == "jingjing_breeze"`（Breeze TTS 2）时，**必须保留中文内联发声事件 `[笑]`、`[叹气]`** 供语音模型自然演绎；当使用 `edge_tts` 或其他不支持该语法的引擎时，连同 `[笑]`、`[叹气]` 一并剔除。

---

## 4. 核心 Agent 编排与工具审批状态机

### 4.1 `AgentOrchestrator`（`backend/app/agent/orchestrator.py`）
统一入口 `handle_user_message(text: str, channel: str, session_id: str = "main", stream: bool = True)`：
1. 保存用户消息到 `messages` 表。
2. 通知前端状态变更：`avatar.state` -> `{ mood: "thinking", action: "note" }`。
3. 拉取近期对话窗口（默认最近 20 条）+ Top-10 启用的长期记忆 + 当前视觉情景摘要，拼装 `messages`。
4. 调用 `LLMClient`（OpenAI SDK `AsyncOpenAI`，传入当前启用插件的 OpenAI `tools` JSON Schema）。
5. **Tool Calling 循环（最大深度 `MAX_TOOL_ROUNDS = 5`，防止死循环）**：
   - 若模型返回 `tool_calls`：
     - 逐个查询 `ToolRegistry` 风险等级（`L1` / `L2` / `L3`）。
     - **L1 / L2**：写入 `tool_audit_logs`，推送 `tool.status(running)` 给前端，执行工具并把结果以 `role="tool"` 追加回上下文，继续下一轮 LLM 推理。
     - **L3（需确认）**：创建 `asyncio.Future` 挂起等待（超时 120 秒），写入 `tool_audit_logs(status="pending_confirm")`，向前端推送 `tool.confirm_request`（若来源是 Discord 则同时发带按钮确认消息）。
       - 用户批准 -> 执行工具并继续 LLM 循环；
       - 用户拒绝或超时 -> 返回给 LLM 工具结果 `{"status": "rejected_by_user", "message": "主人取消了该操作"}`，让管家礼貌回应“好哒，已取消～”。
6. 将最终回复持久化到 `messages`，推送 `chat.done`。
7. 若开启了语音播报（`web_voice` 或主动语音提醒），异步调用 `TTSService` 合成音频并推送给前端播放。

---

## 5. 核心插件实现规范（`backend/app/tools/`）

### 5.1 统一插件接口（`registry.py`）

```python
class RiskLevel(str, Enum):
    L1 = "L1"  # 只读安全，自动执行
    L2 = "L2"  # 可逆写入，默认自动执行（可在设置覆盖为 L3）
    L3 = "L3"  # 外发/删除/敏感，强制二次确认

class ToolDefinition(BaseModel):
    name: str
    plugin_id: str
    description: str
    parameters_schema: dict[str, Any]  # 标准 JSON Schema
    default_risk: RiskLevel
    handler: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]
```

### 5.2 插件 1：服务器 Harness（`harness_plugin.py`）
**全部为 `L1` 只读探针，严禁任何命令执行**：
- **`system_get_overview()`**：
  - 使用 `psutil` 读取 CPU 占用率、CPU 核心温度（优先读 `/host/sys/class/thermal/` 或 `psutil.sensors_temperatures()`）、内存（总量/已用/百分比）、根分区磁盘（若 `/host/rootfs` 存在则查之，否则查 `/`）、Uptime。
  - **可选电源功耗探针（`corsair-psu`）**：自动扫描 `/host/sys/class/hwmon/hwmon*/name`，若存在 `corsairpsu` 则读取 `power1_input`（微瓦 ÷ 1,000,000 -> 实时整机功耗 `psu_power_watts`），无该硬件时返回 `null`。
- **`system_get_gpu_status()`**：
  - 若 `pynvml` 可用且 NVIDIA 设备已挂载，返回**所有 GPU 列表**（适配 `serverhost` 三卡 `GPU 0/1/2`：`index`、`name`、`temp_c`、`vram_used_mb`、`vram_total_mb`、`utilization_pct`、`power_w`）；无 GPU 时优雅返回 `{"available": false, "gpus": [], "reason": "No NVIDIA GPU exposed to container"}`。
- **`system_check_services(service_names?: list[str])`**：
  - 若配置了 `DOCKER_PROXY_URL`（只读代理），请求 `GET {DOCKER_PROXY_URL}/containers/json?all=1`，仅返回容器名、状态（`running`/`exited`）和健康度，绝不暴露环境变量。
- **后台定时巡检**：`APScheduler` 每 60 秒采样一次概览指标推送给前端左上角状态徽章；若任意 GPU 温度、整机功耗或内存越过设置阈值且冷却时间已过，触发 `ProactiveEngine` 告警。

### 5.3 插件 2：Nextcloud（`nextcloud_plugin.py`）
配置项：`base_url`、`username`、`app_password`（加密）、`default_calendar`、`notes_dir`（默认 `/Notes`）。
- **`calendar_list_events(start_iso, end_iso, calendar_name?)`** (`L1`)：通过 `caldav.DAVClient`（`asyncio.to_thread` 包装）拉取时间区间内日程列表。
- **`calendar_create_event(title, start_iso, end_iso, location?, description?)`** (`L2`)：创建标准 `VEVENT`。
- **`calendar_delete_event(event_uid)`** (`L3`)：删除指定日程。
- **`tasks_list_todos(status="open")`** (`L1`) & **`tasks_add_todo(title, due_iso?)`** (`L2`)：操作 `VTODO`。
- **`files_search_or_append_note(action, query_or_content, filename?)`** (`L1`/`L2`)：通过 `webdav4` 检索或追加每日备忘。
- **会前提醒定时任务**：每 5 分钟拉取未来 30 分钟内的日程，距开始 15 分钟内且未提醒过（通过 `proactive_state` 去重）时触发主动提醒。

### 5.4 插件 3：Discord Bot（`discord_plugin.py`）
配置项：`bot_token`（加密）、`allowed_user_ids`（白名单，**非白名单用户消息直接忽略，防止陌生人操控管家**）、`default_channel_id`、`contact_aliases`（`{"老王": "123456789"}`）。
- **入站消息**：在 `FastAPI lifespan` 中作为后台 `asyncio.Task` 启动 `discord.Client`；监听私聊或指定频道 `@Bot`，将文本路由到 `AgentOrchestrator.handle_user_message(..., channel="im_discord")` 并回复。
- **出站工具**：
  - `discord_send_message(target_alias_or_id, content)` (`L3`)
  - `discord_send_status_card(channel_id, title, fields)` (`L2`)
  - `discord_read_recent_messages(channel_id, limit=10)` (`L1`)

### 5.5 通用 MCP 桥接器（`mcp_bridge.py`）
- 读取 `plugin_configs` 中所有 `plugin_type='mcp'` 且 `enabled=1` 的条目（支持 `sse` / `streamable-http` 远程 MCP 或容器内 `stdio` MCP）。
- 启动或热更新时调用 MCP `list_tools()`，自动将每个工具注册进 `ToolRegistry`（默认风险设为 `L2`，支持用户在设置页提升为 `L3`）。

---

## 6. 萤石（CS-C6CN-3B2WFR）音视频管线、海康 SDK 驱动与节能联动（`backend/app/media/`）

> **强约束**：本章所有实现必须严格遵循根目录的 `CAMERA_SDK_GUIDE.md`——**严禁使用 `open.ys7.com` / `pyezviz` / ONVIF / HTTP ISAPI**；设备硬上限为 `1920x1080 @ 15 FPS`。

### 6.1 `EzvizStreamManager`（`ezviz_stream.py`，554 端口 RTSP 音视频分流）
- 配置项：`enabled`、`ip`、`port`（默认 `554`）、`username`（默认 `admin`）、`verification_code`（加密）、`stream_path`（默认 `/h264/ch1/sub/av_stream`，按需可切主码流 `/h264/ch1/main/av_stream`）。
- 使用 `PyAV` 单连接解复用，优先 `UDP` 低延迟参数（`options={"rtsp_transport": "udp", "fflags": "nobuffer", "flags": "low_delay", "max_delay": "0", "stimeout": "5000000"}`，UDP 建连失败自动回退 `tcp`）：
  - **独立后台读流线程（硬性防延迟积压）**：持续快速读取数据包并**只覆盖保留最新 1 帧**，严禁在 AI 推理循环中直接同步 `read()`。
  - **音频输出**：重采样为 `16000Hz / mono / s16` PCM chunk，异步送入 `AudioPipeline` 队列。
  - **视频输出**：按 `vision_sample_interval_sec`（默认 15s）从最新帧缓冲区读取内存 RGB `numpy.ndarray`（**零落盘**）。
- **断流重连**：捕获 `av.AVError` / `EOFError`，按 `2s -> 5s -> 15s` 退避重连，实时通过事件总线更新摄像头连接状态。

### 6.1.1 `HikCameraSDK` 与云台/喊话插件（`hik_camera.py` + `camera_plugin.py`，8000 端口私有协议）
严格按 `CAMERA_SDK_GUIDE.md` 封装海康私有协议（响应实测 `~42ms`），支持 **Linux Docker 原生挂载 `libhcnetsdk.so`** 或 **Windows 宿主机 Bridge HTTP 代理** 两种模式，且内置 `admin` 失败码 1 自动回退 `EZ_LOCAL_USER` + `md5(验证码)[8:24]`：
- **异步 PTZ 队列**：独立工作线程 + `queue.Queue`，带单次转动看门狗超时自动发 `STOP`，绝不阻塞 FastAPI 事件循环。
- **暴露给 LLM 的摄像头工具（`camera_plugin.py`）**：
  - `camera_ptz_move(direction, duration_ms=800, speed=4)` (`L2`)：支持 `up/down/left/right/up_left/up_right/down_left/down_right`，到时自动发送 `dwStop=1` 停止。
  - `camera_goto_preset(preset_index)` (`L2`) / `camera_set_preset(preset_index)` (`L2`)：调用 `NET_DVR_PTZPreset_Other`（命令码 `39` / `8`）快速转向“书桌 / 客厅 / 门口”等预设视角。
  - **可选摄像头喇叭 TTS 输出**（`NET_DVR_StartVoiceCom_MR_V30` + `NET_DVR_VoiceComSendData`）：推送前先调 `NET_DVR_GetCurrentAudioCompress` 查询编码格式并转码按 20ms/40ms 分包发送，实现“电脑关音箱也能让女仆管家通过摄像头喊话提醒”（播报期间联动回声门控）。

### 6.2 `AudioPipeline`（`audio_pipeline.py`）
- **回声门控**：监听 `tts_playing: bool` 状态，TTS 播报期间（及结束后 500ms 尾音窗口）静默丢弃输入音频，防止自我唤醒循环。
- **状态流转**：`SLEEP_WAKEWORD`（运行 `openWakeWord`） -> 命中唤醒词（立刻发 `audio.instant_reply` 零延迟短语音 + 若网页休眠则唤醒） -> `LISTENING_VAD`（`Silero VAD` 截取语音段） -> 本地 STT（`SenseVoiceSmall` / `Faster-Whisper`） -> 交给 `AgentOrchestrator` -> 进入 10 秒免唤醒追问窗口 -> 超时回到 `SLEEP_WAKEWORD`。

### 6.2.1 `TTSService` 与 `jingjing-voice` 专属声线对接规范（`tts_service.py`）
首选接入 **`mynya/jingjing-voice`**（B站 `@萌音nya` 调优的 DeepSeek 鲸鱼娘明亮甜美慵懒屑感姐姐音），支持三档后端与自动降级：
1. **首选：`jingjing_breeze`（Breeze TTS 2 · 10s 参考母带，推荐）**
   - **部署与互联**：上游支持两种本地运行方式——12GB+ N卡跑官方满血 BF16 Breeze TTS 2（~7.7GB），或 8GB N卡 / AMD / 普通电脑跑 `Breeze-TTS-2.cpp` + `breeze-tts-2-q8_0.gguf`（~3.3GB，显存仅 ~4.3–5GB，支持 Vulkan/CUDA/CPU）。服务暴露标准 **OpenAI 兼容接口**（默认 `http://host.docker.internal:8772/v1/audio/speech`）。
   - **核心音色锁死参数**：
     - 从当前人设卡 `avatar_binding.tts.jingjing_breeze.mood_to_style[mood]` 自动查表选择对应 `style`（`tease / natural / happy / shy / cling / sad`）、10s 拼接母带（`refs/ref_jing_xie_10s.wav` 或 `refs/ref_jing_10s.wav`）及 `cfg_scale`；
     - **严禁将 `cfg_scale` 设为 ≥ 4**（实测会拉偏音色）：情绪导演模式固定 `cfg_scale = 2.0`，日常克隆模式用 `cfg_scale = 1.0`；
     - 文本经 `sanitize_for_tts(text, "jingjing_breeze")` 清洗后，保留 `[笑]`、`[叹气]` 内联发声事件以增强活人感。
   - **输出与缓存**：返回 WAV 音频落盘到 `/app/assets/audio_cache/<msg_id>.wav`（唤醒短语音永久缓存实现 200ms 零延迟播报；普通对话缓存定期 LRU 清理），并通过 WebSocket `audio.play` 推送给前端播放与口型驱动；若开启萤石喇叭喊话，同步经 `PyAV` 转码推送至 `hik_camera.py`。
2. **低显存 / 纯 CPU 清晰备选：`jingjing_qwen`（Qwen3-TTS · clear）**
   - 可选对接 `jingjing-voice` 的 `speak.py qwen` 封装服务（需安装 SoX；若使用 `Qwen3-TTS-12Hz-0.6B-Base` 低内存模型，必须强制传入 `--dtype bfloat16` 避免概率张量 `inf/nan` 报错）。
3. **零显存自动降级与“白天 5090 / 晚间关机”快速熔断机制（`edge_tts` / 静音）**
   - 当 TTS 服务部署在晚上会关机的台式机（如 RTX 5090 主机）上时，必须对 `httpx.AsyncClient` 设置**极短连接超时（`connect=1.5s`，`read=20s`）**与 **60 秒熔断冷却**：一旦探测到 5090 已关机（`ConnectError` / `ConnectTimeout`），立即标记熔断 60 秒并无缝降级为 `Edge-TTS`（或在夜间勿扰时段仅输出文字不发声），绝不让每句话白等十几秒；白天 5090 开机后熔断到期自动恢复满血鲸鱼娘声线，零手动切换。

### 6.3 `VisionPipeline` & `ProactiveEngine`（`vision_pipeline.py`、`proactive_engine.py`）
- **L1 在位检测（每 15s，CPU）**：检测画面是否有人，维护状态机：
  - `user_present: bool`、`continuous_sit_minutes: float`、`away_minutes: float`、`is_infrared_night: bool`（检测 RGB 三通道差异均值判断是否为黑白红外夜视）。
  - **关键联动**：当 `away_minutes >= eco_away_timeout_min`（默认 3 分钟）时，经 `EventBus` 广播 `presence.update(status="away")`，通知所有网页端进入节能休眠；当人重新出现时广播 `presence.update(status="present")`，触发前端秒级唤醒。
- **L2 VLM 语义摘要（按需 + `llama-swap` 防误切模护栏）**：仅在久坐达到阈值（默认 60 分钟）、深夜（如 00:30 后仍在位）或离座超过 30 分钟刚回来时，将当前内存帧转 Base64 发给多模态模型生成一句话描述。
  - **关键防坑**：当 `llm.vision_model == "follow_active"`（默认推荐，适配 `serverhost` 的 `llama-swap` 互斥调度）时，视觉请求**必须直接复用当前 `llm.chat_model`**（如自带视觉的 `glm-5.3-flash` 或 `deepseek-v4.1-1214`），**严禁向 `llama-swap` 请求不同模型名导致卸载正在运行的大模型和 500K 前缀缓存**。
- **L3 主动关怀冷却与防打扰**：检查 `proactive_state` 中的 `dnd_until` 与同类事件 `cooldown`（默认 60 分钟），通过后调用 `AgentOrchestrator` 生成关怀语并按用户是否在线路由到网页或 IM。

### 6.4 客户端感知的 3D Idle AI（`backend/app/agent/idle_ai.py`）
- `WSManager` 维护每个 WebSocket 连接的 `eco_mode: "active" | "eco_sleep"`。
- `IdleAI` 循环（每 25~45 秒触发一次自主动作，如走到舷窗、坐圆桌、整理边柜）：
  - **关键节能逻辑**：每次触发前检查 `ws_manager.has_active_visual_clients()`；如果返回 `False`（所有网页端都处于关闭、切页、无操作或离座休眠态），**直接跳过所有状态计算与推送**，直到有任意客户端发来 `client.eco_state(mode="active")` 再恢复。
