# 03 · 前后端 REST API 与 WebSocket 通信契约

> **强约束文档**：后端 FastAPI（Pydantic）与前端 TypeScript（`src/types/`）的所有字段名称、路径、类型与事件名必须与本文档**完全一致**。

---

## 1. 通用约定

- **Base URL**：前端始终请求相对路径 `/api/...`、`/ws`、`/assets-static/...`（由 Nginx 或 Vite dev proxy 转发至 `maid-core:8000`）。
- **时间格式**：统一使用带时区的 ISO 8601 字符串（如 `2026-12-28T20:30:00+08:00`）。
- **统一错误响应格式**（HTTP `4xx` / `5xx`）：
  ```json
  {
    "error": {
      "code": "LLM_UNREACHABLE",
      "message": "无法连接到本地 LLM 服务，请检查 Base URL 配置。",
      "detail": "Connection refused"
    }
  }
  ```

---

## 2. REST API 接口清单

### 2.1 健康检查与实时概览

#### `GET /api/health`
用于 Docker `HEALTHCHECK` 与前端左上角状态胶囊初始化。
```json
{
  "status": "ok",
  "version": "0.1.0",
  "components": {
    "llm": { "configured": true, "connected": true, "model": "qwen2.5:14b" },
    "ezviz": { "enabled": false, "connected": false },
    "audio_wake": { "enabled": false, "state": "idle" },
    "vision": { "enabled": false, "user_present": null },
    "discord": { "enabled": false, "connected": false },
    "nextcloud": { "enabled": false, "connected": false }
  },
  "active_visual_clients": 1,
  "dnd_until": null
}
```

#### `GET /api/system/metrics`
返回最近一次 Harness 采样的宿主机硬件概览（供状态徽章弹窗使用）。
```json
{
  "cpu_percent": 18.4,
  "cpu_temp_c": 48.5,
  "memory_used_gb": 14.2,
  "memory_total_gb": 32.0,
  "memory_percent": 44.3,
  "disk_free_gb": 215.6,
  "gpu": {
    "available": true,
    "name": "NVIDIA GeForce RTX 4090",
    "temp_c": 41,
    "vram_used_mb": 9820,
    "vram_total_mb": 24576,
    "utilization_pct": 12
  },
  "sampled_at": "2026-12-28T20:30:00+08:00"
}
```

---

### 2.2 对话与工具审批接口

#### `GET /api/chat/history?session_id=main&limit=50&before_id=`
分页拉取统一主线历史消息（包含网页、语音、Discord 等通道的对话）。
```json
{
  "items": [
    {
      "id": "uuid-1",
      "session_id": "main",
      "channel": "web_voice",
      "role": "assistant",
      "content": "[mood:happy][action:bow]欢迎回来，主人！",
      "clean_text": "欢迎回来，主人！",
      "mood": "happy",
      "action": "bow",
      "tool_name": null,
      "created_at": "2026-12-28T20:25:00+08:00"
    }
  ],
  "has_more": false
}
```

#### `POST /api/chat/send`
兜底 HTTP 发消息接口（常规网页实时流式优先走 WebSocket `chat.send`，此接口便于测试或快捷脚本调用）。
- Request:
  ```json
  {
    "text": "帮我看下服务器温度",
    "channel": "web_voice",
    "session_id": "main",
    "enable_tts": true
  }
  ```
- Response: `{ "message_id": "uuid-2", "status": "accepted" }`

#### `POST /api/tools/confirm/{audit_id}`
用户对挂起的 `L3` 风险工具执行批准或拒绝。
- Request: `{ "approved": true }`
- Response: `{ "audit_id": "uuid-audit", "status": "approved" }`

#### `GET /api/tools/logs?limit=50`
供总控设置中心「插件与工具调用日志」页面展示最近工具调用记录。

#### `POST /api/proactive/dnd`
快捷设置或取消临时勿扰模式。
- Request: `{ "minutes": 120 }`（传 `0` 表示立即解除勿扰）
- Response: `{ "dnd_until": "2026-12-28T22:30:00+08:00" }`

---

### 2.3 总控设置中心接口（所有敏感字段响应自动脱敏）

#### `GET /api/settings`
一次性返回 6 大模块当前配置：
```json
{
  "llm": {
    "base_url": "http://host.docker.internal:11434/v1",
    "api_key": { "configured": true, "masked": "****lama" },
    "chat_model": "qwen2.5:14b",
    "vision_model": "qwen2.5vl:7b",
    "temperature": 0.7,
    "max_context_messages": 20
  },
  "display_eco": {
    "render_mode": "vrm",
    "active_vrm_file": "deepseek_maid.vrm",
    "active_room_glb": null,
    "active_live2d_model": null,
    "live2d_bg_type": "image_fx",
    "live2d_bg_day": "room_concept.png",
    "live2d_bg_night": null,
    "live2d_bg_video_day": null,
    "live2d_bg_video_night": null,
    "live2d_bg_fx_enabled": true,
    "live2d_bg_parallax": true,
    "target_fps": 30,
    "eco_auto_enabled": true,
    "eco_hidden_delay_sec": 5,
    "eco_idle_timeout_min": 5,
    "eco_away_timeout_min": 3
  },
  "persona": {
    "active_card_file": "deepseek_maid.yaml",
    "user_title": "主人"
  },
  "ezviz": {
    "enabled": false,
    "ip": "192.168.1.100",
    "port": 554,
    "username": "admin",
    "verification_code": { "configured": false, "masked": "" },
    "stream_path": "/h264/ch1/sub/av_stream"
  },
  "audio": {
    "wake_words": ["大肥鱼", "DS", "DeepSeek"],
    "wake_sensitivity": 0.6,
    "stt_provider": "sensevoice",
    "tts_enabled": true,
    "tts_provider": "jingjing_breeze",
    "tts_base_url": "http://host.docker.internal:8772/v1/audio/speech",
    "jingjing_default_ref": "xie",
    "jingjing_cfg_scale": 2.0,
    "tts_fallback_edge": true,
    "tts_voice_id": "zh-CN-XiaoxiaoNeural",
    "echo_gate_ms": 500
  },
  "vision": {
    "enabled": false,
    "sample_interval_sec": 15,
    "sit_remind_minutes": 60,
    "cooldown_minutes": 60,
    "privacy_quiet_start": "23:30",
    "privacy_quiet_end": "07:30"
  }
}
```

#### `PUT /api/settings/{section}`
局部更新某个分组配置（`section` 为 `llm | display_eco | persona | ezviz | audio | vision`），更新后触发对应模块热重载（如修改萤石配置立即重启 RTSP 拉流任务）。

#### `POST /api/settings/test/{target}`
一键连通性测试，`target` 支持：`llm`、`ezviz`、`tts`、`nextcloud`、`discord`、`harness`。
- Response:
  ```json
  {
    "ok": true,
    "latency_ms": 142,
    "summary": "连接成功，检测到模型 qwen2.5:14b"
  }
  ```

---

### 2.4 插件与 MCP 管理接口

#### `GET /api/plugins`
列出所有内置插件（`harness`、`nextcloud`、`discord`）及已注册外部 MCP Server，含工具清单与每个工具的当前风险级别。

#### `PUT /api/plugins/{plugin_id}`
更新插件开关（`enabled`）、配置表单（敏感项自动加密）与工具风险级别覆盖（`risk_overrides`），保存后热刷新 `ToolRegistry`。

#### `POST /api/plugins/mcp` / `DELETE /api/plugins/mcp/{plugin_id}`
新增或移除一个外部 MCP Server 配置（支持 `transport: "sse" | "streamable_http" | "stdio"`）。

---

### 2.5 角色人设卡接口

- `GET /api/persona/cards`：列出 `/app/character_cards/` 下所有 `.yaml` 人设卡元信息。
- `GET /api/persona/cards/{filename}`：返回解析后的 JSON 结构与原始 YAML 文本。
- `PUT /api/persona/cards/{filename}`：校验 YAML Schema 合法性后写盘并热重载 `PersonaManager`；同时向所有前端广播最新的 `avatar_binding` 映射表。

---

### 2.6 外置模型资产接口（VRM / Live2D / 房间）

- `GET /api/assets/list`：扫描 `/app/assets/vrm/`、`/app/assets/live2d/`，返回可直接用于 `/assets-static/...` 加载的文件路径列表。
- `POST /api/assets/upload?category=vrm|live2d|room`：支持在网页设置页上传 `.vrm`、`.glb`、`.vrma`、背景图或 Live2D `.zip` 压缩包（后端安全校验后缀与路径穿越防御 `Path.resolve()`）。

---

### 2.7 长期记忆管理接口

- `GET /api/memories`：返回所有记忆条目。
- `POST /api/memories`：手动新增一条记忆 `{ category, content, importance }`。
- `PUT /api/memories/{id}` / `DELETE /api/memories/{id}`：编辑、启用/禁用或删除某条记忆。

---

## 3. WebSocket 双向实时通信协议（`GET /ws`）

所有帧均为 JSON 对象，顶层必须包含 `type`、`ts`（ISO8601）和 `payload`：

```json
{
  "type": "<event_type>",
  "ts": "2026-12-28T20:30:00+08:00",
  "payload": {}
}
```

### 3.1 客户端 -> 服务端（Client-to-Server Events）

| `type` | 说明 | `payload` 结构 |
| :--- | :--- | :--- |
| `client.hello` | 连接建立后立即上报当前模式 | `{ "client_id": "uuid", "render_mode": "vrm", "eco_mode": "active" }` |
| `client.eco_state` | **核心节能同步**：进入/退出休眠时通知后端 | `{ "eco_mode": "eco_sleep" \| "active", "reason": "tab_hidden" \| "idle_timeout" \| "user_away" \| "manual" }` |
| `chat.send` | 网页文字框发送消息 | `{ "text": "...", "channel": "web_voice", "enable_tts": true }` |
| `audio.playback_state` | 网页开始/结束播放 TTS 时上报（用于萤石防回声门控） | `{ "playing": true \| false, "message_id": "uuid" }` |
| `audio.interrupt` | 用户点击打断管家语音播报 | `{}` |
| `tool.confirm_reply` | 用户在确认弹窗点击批准/拒绝 | `{ "audit_id": "uuid", "approved": true \| false }` |
| `ping` | 保活心跳（每 30 秒） | `{}` |

### 3.2 服务端 -> 客户端（Server-to-Client Events）

| `type` | 说明 | `payload` 结构 |
| :--- | :--- | :--- |
| `pong` | 心跳响应 | `{}` |
| `chat.user_echo` | 语音识别或 IM 收到新用户消息时同步回显到网页 | `{ "message_id": "uuid", "channel": "web_voice", "text": "..." }` |
| `chat.delta` | 助手回复流式增量文本（已剥离 `[mood][action]` 标签） | `{ "message_id": "uuid", "delta": "明天下午两点半" }` |
| `chat.done` | 助手回复完成 | `{ "message_id": "uuid", "clean_text": "...", "mood": "happy", "action": "note" }` |
| `avatar.state` | **渲染无关的形象状态指令**（同时驱动 3D VRM 与 Live2D） | `{ "mood": "happy", "action": "bow", "speaking": false, "idle_target": "window" \| "table" \| "cabinet" \| "bed" \| null }` |
| `audio.play` | 推送合成好的 TTS 音频 URL 或预缓存唤醒短语音 | `{ "message_id": "uuid", "audio_url": "/assets-static/audio_cache/xxx.mp3", "text": "...", "is_instant_wake": false }` |
| `tool.status` | 气泡上方工具执行提示胶囊 | `{ "audit_id": "uuid", "tool_name": "calendar_list_events", "display_label": "正在翻看 Nextcloud 日程...", "status": "running" \| "succeeded" \| "failed" }` |
| `tool.confirm_request` | 弹出 L3 二次确认对话框 | `{ "audit_id": "uuid", "tool_name": "discord_send_message", "plugin_id": "discord", "summary": "向老王发送消息：今晚八点开黑吗", "arguments": {}, "expires_in_sec": 120 }` |
| `presence.update` | 萤石在位检测状态变化（触发前端离座节能/回归唤醒） | `{ "status": "present" \| "away", "away_minutes": 3.2, "continuous_sit_minutes": 0 }` |
| `system.metrics` | 每 60 秒推送一次轻量化硬件摘要（左上角徽章） | `{ "cpu_percent": 18.4, "memory_percent": 44.3, "gpu_temp_c": 41, "alert": null }` |
| `persona.reloaded` | 人设卡热更新后同步最新映射表 | `{ "card_id": "...", "avatar_binding": {} }` |
| `error` | 服务端运行期异常提示（前端弹轻 Toast） | `{ "code": "LLM_ERROR", "message": "..." }` |
