# 05 · 本地 AI 原子化开发任务单（Task Backlog: T01 ~ T16）

> **使用方式**：将本目录 `docs/` 与 `character_cards/deepseek_maid.yaml` 放入你的项目仓库根目录后，按下方编号 **每次只发 1 个任务** 给你的本地 AI 编程模型，避免上下文过载导致遗漏或跑偏。

### 给本地 AI 的标准开工提示词模板

```text
请先阅读 docs/00_AGENTS_GUIDE.md 和 docs/05_IMPLEMENTATION_TASKS.md 中的任务【T0X】，
并只阅读该任务“必读文档”列出的规格文件。
注意：后台代码（backend/）必须严格使用 Python 3.12 + FastAPI 实现，前端使用 React + TypeScript。
请严格按照接口契约与工程红线完成所有目标文件，不要跳过类型校验或擅自改动协议字段名。
完成后请执行该任务的“验收命令”，向我汇报改动文件清单与验证结果。
```

---

## Phase 1：Docker 核心骨架 + 3D VRM 小屋 + 节能 MVP（T01 ~ T07）

### `T01` · 初始化仓库骨架、Docker 编排与健康检查
- **前置依赖**：无
- **必读文档**：`00_AGENTS_GUIDE.md`、`01_REPO_AND_DOCKER.md`
- **目标文件**：
  - `.env.example`、`.gitignore`、`docker-compose.yml`
  - `backend/Dockerfile`、`backend/requirements.txt`、`backend/pyproject.toml`
  - `backend/app/config.py`、`backend/app/main.py`、`backend/app/api/routes_health.py`
  - `frontend/Dockerfile`、`frontend/nginx.conf`、`frontend/package.json`、`frontend/vite.config.ts`、`frontend/tsconfig.json`
  - 确保 `./data/character_cards/` 含 `deepseek_maid.yaml` 且 `./data/assets/vrm/` 目录存在
- **验收标准**：
  - `docker compose build` 成功构建 `maid-core` 与 `maid-web`。
  - `docker compose up -d` 启动后，`curl http://localhost:8080/api/health` 返回 HTTP 200 及规范 JSON。

---

### `T02` · 后端基础设施：SQLite DDL、Fernet 凭据加密与人设卡热加载
- **前置依赖**：`T01`
- **必读文档**：`02_BACKEND_SPEC.md`（1~3 节）、`character_cards/deepseek_maid.yaml`
- **目标文件**：
  - `backend/app/core/database.py`
  - `backend/app/core/crypto.py`
  - `backend/app/core/event_bus.py`
  - `backend/app/core/persona.py`
  - `backend/app/agent/tag_parser.py`
  - `backend/tests/test_core_infra.py`
- **验收标准**：
  - `pytest backend/tests/test_core_infra.py` 全部通过：覆盖表创建、加密/脱敏/空值不覆盖原密文、YAML 人设卡加载、`StreamTagBuffer` 跨分片解析 `[mood:happy][action:bow]` 及 `sanitize_for_tts`。

---

### `T03` · 后端核心对话：OpenAI LLM 客户端、ToolRegistry、服务器 Harness 与 WebSocket
- **前置依赖**：`T02`
- **必读文档**：`02_BACKEND_SPEC.md`（4、5.1、5.2、6.4 节）、`03_API_AND_WS_CONTRACT.md`
- **目标文件**：
  - `backend/app/core/ws_manager.py`
  - `backend/app/agent/llm_client.py`
  - `backend/app/agent/orchestrator.py`
  - `backend/app/agent/idle_ai.py`
  - `backend/app/tools/registry.py`
  - `backend/app/tools/harness_plugin.py`
  - `backend/app/api/routes_chat.py`、`backend/app/api/ws_endpoint.py`
  - `backend/tests/test_orchestrator_harness.py`
- **实现要点**：
  - `harness_plugin` 实现 `system_get_overview`、`system_get_gpu_status`、`system_check_services`（全部 L1 只读，严禁任意命令执行）。
  - `idle_ai` 在 `ws_manager.has_active_visual_clients() == False` 时完全跳过状态推送。
- **验收标准**：
  - `pytest` 通过（含 Mock LLM Tool Calling 与 `eco_sleep` 停止推送单测）。
  - 通过 WebSocket 发送 `chat.send("看下服务器内存")`，能收到 `avatar.state` -> `tool.status` -> `chat.delta` -> `chat.done`。

---

### `T04` · 后端配置、资产列表/上传与长期记忆 REST API
- **前置依赖**：`T03`
- **必读文档**：`02_BACKEND_SPEC.md`（1~2 节）、`03_API_AND_WS_CONTRACT.md`（2.3~2.7 节）
- **目标文件**：
  - `backend/app/api/routes_settings.py`
  - `backend/app/api/routes_assets.py`
  - `backend/app/api/routes_memory.py`
  - `backend/app/agent/memory_service.py`
  - `backend/tests/test_settings_assets_api.py`
- **验收标准**：
  - `GET/PUT /api/settings/{section}` 正确脱敏与加密落盘；`/api/settings/test/llm` 与 `/api/settings/test/harness` 可正常返回连通性结果；`/api/assets/upload` 拦截路径穿越（`../`）。

---

### `T05` · 前端基础框架、Zustand Store、WS 客户端与航海风 HUD
- **前置依赖**：`T03`、`T04`
- **必读文档**：`03_API_AND_WS_CONTRACT.md`、`04_FRONTEND_3D_L2D_ECO.md`（1、5.1 节）
- **目标文件**：
  - `frontend/src/types/protocol.ts`
  - `frontend/src/services/apiClient.ts`、`frontend/src/services/wsClient.ts`、`frontend/src/services/audioPlayer.ts`
  - `frontend/src/store/useAppStore.ts`、`useChatStore.ts`、`useSettingsStore.ts`
  - `frontend/src/components/TopStatusBar.tsx`、`SpeechBubble.tsx`、`ChatInputBar.tsx`、`ChatHistoryDrawer.tsx`、`ToolConfirmModal.tsx`
- **验收标准**：
  - `npm run build`（含 `tsc --noEmit`）零错误；页面打开后能收发流式聊天消息、显示工具进度胶囊和左上角硬件状态。

---

### `T06` · 前端 3D VRM 1.0 小屋引擎与活人感动画驱动
- **前置依赖**：`T05`
- **必读文档**：`04_FRONTEND_3D_L2D_ECO.md`（1、2 节）
- **目标文件**：
  - `frontend/src/engine/IAvatarRenderer.ts`
  - `frontend/src/engine/vrm/RoomSceneBuilder.ts`
  - `frontend/src/engine/vrm/DayNightLighting.ts`
  - `frontend/src/engine/vrm/VrmAnimator.ts`
  - `frontend/src/engine/vrm/VrmRoomRenderer.ts`
  - `frontend/src/components/StageCanvas.tsx`
- **实现要点**：
  - 加载 `./data/assets/vrm/` 中的 `.vrm`（若暂无文件则展示友好上传引导，场景不崩溃）。
  - **无需外置房间 `.glb`**：严格按 `04_FRONTEND_3D_L2D_ECO.md` 2.2 节坐标、色板与 `CanvasTexture` 规格，使用 Three.js 程序化构建完整维多利亚航海微缩小屋（7 件标志性家具 + 5 个 `ROOM_ANCHORS` 防穿模两段移动 + 鲸鱼抱枕/台灯/星图画/茶壶 Raycast 点击彩蛋），并保留外置 `.glb` 可选热替换。
  - 集成昼夜光影（含夜晚自动点亮床头台灯）、随机眨眼、鼠标视线追踪、表情过渡、口型同步与 `dispose()` 彻底销毁（含回收所有 `CanvasTexture`）。
- **验收标准**：
  - 仅放入你的 `.vrm` 文件（不放任何 `.glb` 房间）后执行 `docker compose up --build`，浏览器打开 `http://localhost:8080` 可看到鲸鱼娘站在温馨精致的程序化航海小屋中，人物比例与家具协调不穿模，点击台灯可开关灯、点击鲸鱼抱枕有反应，随聊天切换表情无报错。

---

### `T07` · 前端四重智能节能控制器（EcoController）
- **前置依赖**：`T06`
- **必读文档**：`04_FRONTEND_3D_L2D_ECO.md`（4 节）、`03_API_AND_WS_CONTRACT.md`（3 节）
- **目标文件**：
  - `frontend/src/engine/EcoController.ts`
  - 接入 `StageCanvas.tsx`、`TopStatusBar.tsx`、`wsClient.ts`
- **验收标准**：
  - 点击“立即节能”、切换浏览器标签页 5 秒、或模拟收到 `presence.update(away)` 时，页面进入磨砂静态休眠层，浏览器 DevTools Performance 显示 `requestAnimationFrame` 彻底停止（0 FPS），后端日志收到 `client.eco_state(eco_sleep)`；点击或切回后 200ms 内平滑恢复。

---

## Phase 2：实用管家闭环 + Live2D 双模式 + 总控设置中心（T08 ~ T11）

### `T08` · 网页总控设置中心（6 标签完整实现）
- **前置依赖**：`T04`、`T07`
- **必读文档**：`03_API_AND_WS_CONTRACT.md`（2.3~2.7 节）、`04_FRONTEND_3D_L2D_ECO.md`（5.2 节）
- **目标文件**：`frontend/src/components/settings/` 下全部 7 个组件。
- **验收标准**：可在网页内完成 LLM 改配置、上传 VRM/背景图、编辑并热重载 `deepseek_maid.yaml`、查看/增删长期记忆与工具调用日志。

---

### `T09` · Live2D 渲染引擎、零冲突动态背景与 3D/Live2D/极简一键切换
- **前置依赖**：`T06`、`T08`
- **必读文档**：`04_FRONTEND_3D_L2D_ECO.md`（1、3 节）、`03_API_AND_WS_CONTRACT.md`（2.3 节）
- **目标文件**：
  - `frontend/src/engine/live2d/Live2dRenderer.ts`
  - `frontend/src/engine/live2d/DynamicBackgroundLayer.tsx`
  - `frontend/src/engine/live2d/bgEffectsCanvas.ts`
  - 更新 `StageCanvas.tsx` 与 `DisplayEcoTab.tsx`
- **实现要点**：
  - 严格采用 DOM 双层物理隔离（底层动态背景 `z-index: 1`，上层透明 PixiJS Live2D `z-index: 10`，`backgroundAlpha: 0`），严禁将背景滤镜/视频混入 Live2D WebGL Stage。
  - 支持 `image_fx`（静态概念图 + 昼夜调色 + 2D Canvas 微光/台灯呼吸/星尘）与 `video`（日/夜无缝循环 `.webm/.mp4` 硬件解码）两种动态背景模式。
  - **深度适配 VTube Studio（Cubism 4/5）配布模型**：加载最新版 `live2dcubismcore.min.js` + `pixi-live2d-display/cubism4`，完整保留模型原文件夹结构；实现 Cubism 参数程序化直驱（呼吸、眨眼、眼神跟随、轻鞠躬、口型 `ParamMouthOpenY`），确保即使模型没有 `.motion3.json` 也能活灵活现。
  - 完整对齐 3D 逻辑：响应相同的 `mood`、`action`、`lipSyncLevel`、`idleTarget`（2D 虚拟场景平滑微移机位）、昼夜光影与节能休眠；并在设置页展示完整作者署名。
- **验收标准**：
  - 将解压后的《DeepSeek-chan（大肥鱼）》Live2D 完整文件夹原样放入 `./data/assets/live2d/` 后可自动扫描并流畅渲染，人物边缘与蒙版无黑边/闪烁/遮挡冲突，无 `.motion3.json` 也能自然呼吸/眨眼/口型同步/轻鞠躬；
  - 进入 `eco_sleep` 时，底层 `<video>` / 2D 特效 Canvas / CSS 动画与上层 Live2D 同步暂停到 0 FPS；
  - 连续在 `3D VRM <-> Live2D <-> 极简模式` 间来回切换 10 次，WebGL 上下文数量始终不超过 1，内存无持续增长，聊天记录不丢失。

---

### `T10` · Nextcloud 插件（CalDAV 日历/待办 + WebDAV 笔记 + 会前提醒）
- **前置依赖**：`T03`、`T08`
- **必读文档**：`02_BACKEND_SPEC.md`（5.3 节）
- **目标文件**：`backend/app/tools/nextcloud_plugin.py`、`backend/tests/test_nextcloud_plugin.py`
- **验收标准**：在设置中心填入 Nextcloud URL、账号和应用密码，点击「测试连通」成功；对话可查询/新建日程，删除日程正确弹出 L3 二次确认弹窗。

---

### `T11` · Discord Bot 双向通道 + 出站工具 + 通用 MCP 桥接器
- **前置依赖**：`T03`、`T08`
- **必读文档**：`02_BACKEND_SPEC.md`（5.4、5.5 节）
- **目标文件**：`backend/app/tools/discord_plugin.py`、`backend/app/tools/mcp_bridge.py`、`backend/tests/test_discord_mcp.py`
- **验收标准**：白名单用户在 Discord 私聊可延续网页对话记忆并调用 Harness/Nextcloud 工具；非白名单用户被静默忽略；在网页发消息让管家给指定联系人发 Discord 消息时触发 L3 审批。

---

## Phase 3：萤石摄像头语音闭环与口型同步（T12 ~ T14）

### `T12` · 萤石 554 RTSP 音视频分流 + 8000 端口海康 SDK 云台工具
- **前置依赖**：`T04`、`T08`
- **必读文档**：`CAMERA_SDK_GUIDE.md`（**必读**）、`02_BACKEND_SPEC.md`（6.1、6.1.1 节）
- **目标文件**：
  - `backend/app/media/ezviz_stream.py`
  - `backend/app/media/hik_camera.py`
  - `backend/app/tools/camera_plugin.py`
  - `backend/tests/test_ezviz_stream.py`
- **实现要点**：
  - 严禁使用 ONVIF / ISAPI / `pyezviz`；554 RTSP 必须采用 UDP 低延迟（失败回退 TCP）+ 后台线程持续覆盖最新 1 帧（≤ 15 FPS），磁盘零图像写入。
  - 8000 端口封装异步 PTZ 队列（支持 `camera_ptz_move`、`camera_goto_preset`）与 `EZ_LOCAL_USER` 回退登录；支持 Linux `.so` 容器挂载或 Windows Bridge 代理，未挂载 SDK 时优雅降级仅启用 RTSP。
- **验收标准**：设置页填入萤石局域网 IP 和验证码点击「测试拉流」成功；可稳定提取 16kHz PCM 音频与最新帧，拔网线可退避重连；配置 SDK 后通过对话说“向左转一下”或“转到预置点 1”可 50ms 级响应云台。

---

### `T13` · 本地唤醒词 + VAD + STT + 防回声门控语音管线
- **前置依赖**：`T12`
- **必读文档**：`CAMERA_SDK_GUIDE.md`、`02_BACKEND_SPEC.md`（6.2 节）
- **目标文件**：`backend/app/media/audio_pipeline.py`、`backend/requirements-media.txt`
- **验收标准**：呼唤“大肥鱼/DS/DeepSeek”后 300ms 内推送零延迟预缓存应答音并唤醒休眠前端；完整说出一句话后自动转文字进入对话并在 10 秒内支持免唤醒追问；TTS 播报期间（含摄像头喇叭喊话）不触发自激回声。

---

### `T14` · `jingjing-voice`（Breeze TTS 2）语音合成对接、实时口型同步与摄像头喊话
- **前置依赖**：`T06`、`T13`
- **必读文档**：`CAMERA_SDK_GUIDE.md`（4.5 节）、`02_BACKEND_SPEC.md`（3.2、6.1.1、6.2.1 节）、`04_FRONTEND_3D_L2D_ECO.md`（2.4、3 节）、`data/character_cards/deepseek_maid.yaml`
- **目标文件**：`backend/app/media/tts_service.py`、完善 `frontend/src/services/audioPlayer.ts` 与 `backend/app/media/hik_camera.py`
- **实现要点**：
  - 首选接入 **`jingjing_breeze`**（`mynya/jingjing-voice` 的本地 OpenAI 兼容服务，默认 `http://host.docker.internal:8772/v1/audio/speech`），根据 `mood` 自动匹配 `style`（`tease/natural/happy/shy/cling/sad`）、参考母带（`ref_jing_xie_10s.wav` / `ref_jing_10s.wav`）与 `cfg_scale`（1.0~2.0，严禁超过 2.5 拉偏音色），并保留 `[笑]`/`[叹气]` 发声事件。
  - 同时支持切换 `jingjing_qwen`（Qwen3-TTS 清晰版，低内存自动用 `bfloat16`）与 **`edge_tts` 零显存保底**（当本地 8772 服务未启动或超时时无缝降级，绝不阻塞对话）。
- **验收标准**：本地启动 `jingjing-voice`（Breeze TTS 2 或 `Breeze-TTS-2.cpp` GGUF）后，对话自动生成鲸鱼娘慵懒屑感语音；关闭 8772 服务时自动优雅降级为 `Edge-TTS`；网页播放时通过 `AnalyserNode` 实时驱动 VRM 与 Live2D 嘴型开合，播放起止准确回报 `audio.playback_state`；若开启“摄像头喇叭喊话”并挂载海康 SDK，可将转码后的 TTS 音频推至摄像头发声。

---

## Phase 4：视觉主动关怀、离座自动节能与完整联调（T15 ~ T16）

### `T15` · L1 在位/久坐检测（CPU）+ 离座自动节能联动
- **前置依赖**：`T12`、`T07`
- **必读文档**：`02_BACKEND_SPEC.md`（6.3 节）
- **目标文件**：`backend/app/media/vision_pipeline.py`
- **验收标准**：离开书桌超过设定时间，后端广播 `presence.update(away)` 使副屏网页自动冻结至 0 FPS；回到座位后立刻唤醒并触发欢迎问候。

---

### `T16` · L2 本地 VLM 语义感知 + 主动关怀冷却/勿扰引擎
- **前置依赖**：`T15`、`T10`、`T11`
- **必读文档**：`02_BACKEND_SPEC.md`（6.3 节）
- **目标文件**：`backend/app/agent/proactive_engine.py`、`backend/tests/test_proactive_engine.py`
- **验收标准**：久坐超阈值或 GPU 过热触发关怀提醒；同类提醒在冷却期内不重复触发；说“两小时别管我”或点击勿扰按钮后严格静默；所有端到端 `docker compose up --build` 验证通过。
