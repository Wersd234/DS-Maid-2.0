# DeepSeek 鲸鱼娘 · 3D/Live2D AI 女仆管家 —— 产品与技术设计文档 (v2)

> [!NOTE]
> 本文档基于你的初版构想（[Deepseek_女仆管家.md](./docs/00_AGENTS_GUIDE.md)）、3D 航海风小屋概念图及最新硬件/前端需求整理扩充。v2 版本重点补充了**萤石摄像头局域网 RTSP 音视频统一接入方案、网页端智能节能休眠机制、3D 与 Live2D 双模式无缝切换架构，以及独立的标准化角色人设卡文件体系**。
>
> 配套角色人设卡文件已单独生成：
> - 可视化人设说明文档：[Deepseek_女仆管家_角色人设卡.md](./docs/Deepseek_女仆管家_角色人设卡.md)
> - 程序可直接加载的 YAML 配置文件：[deepseek_maid.yaml](./data/character_cards/deepseek_maid.yaml)

---

## 1. 项目概览与核心定位

### 1.1 项目简介
本项目是一款**本地优先（Local-First）、隐私可控的虚拟女仆生活管家**。系统以本地部署的 OpenAI 兼容大语言模型（LLM）为核心大脑，以「上善无形」原角色、「ZipZipPipe」二创的 **DeepSeek 鲸鱼娘女仆** 为虚拟形象，驻留在一间海洋复古书房风格的微缩小屋中。

核心特性：
- **多端统一大脑**：网页小屋、萤石摄像头语音/视觉、Discord / QQ / 微信聊天共享同一份上下文、长期记忆、角色人设卡与工具能力。
- **萤石硬件底座**：直接利用现有萤石摄像头通过局域网 RTSP 协议同时获取语音与画面，无需额外添置桌面麦克风或 USB 摄像头，画面和音频全流程本地处理不上云。
- **3D / Live2D 双模式 + 智能节能**：网页端既能体验完整的 3D 微缩小屋互动，也能一键切换为低开销、二次元表现力极佳的 Live2D 模式；当无人观看或用户离座时自动冻结渲染与动作计算，实现近乎零占用的静默守护。
- **插件化可扩展**：所有业务能力均以 **Function Calling / MCP（Model Context Protocol）** 形态封装，通过网页总控台统一管理。

### 1.2 角色灵魂与人设卡解耦
角色人格、称呼、口癖、分场景语气、情绪标签及主动关怀台词均**不写死在代码中**，而是抽离为独立的**角色人设卡文件**（详见第 6 节及配套的 [deepseek_maid.yaml](./data/character_cards/deepseek_maid.yaml)）：
- 支持在网页总控台中可视化微调人设、导入/导出人设卡，甚至未来一键更换不同服装或性格版本。
- 严格区分**口语化气泡/语音风格**（简短自然、避免念出 Markdown 符号）与**IM 文字风格**（条理清晰、适合清单与卡片）。

> [!IMPORTANT]
> **二创与模型素材合规提示**：
> - **3D 角色形象**：原角色「上善无形」、二创「ZipZipPipe」。
> - **Live2D 模型**：名称 `DeepSeek-chan（大肥鱼）`；原画及拆分：**神宫凉子**（Bilibili：神宫凉子）；Live2D 建模：**霓虹猫_NeonNeko**；来源：神宫凉子免费配布模型。
> - **声音模型（TTS）**：`二创大肥鱼哦鲸鲸鲸鱼娘（deepseek娘）声音模型`；作者：**B站 `@萌音nya`**（https://space.bilibili.com/548945918）；原仓库：https://github.com/mynya/jingjing-voice（Breeze TTS 2 上游权重遵循 BreezeBlue Research and Non-Commercial License，仅限研究与非商用）。
> - **合规红线**：本系统定位为**个人非商用自娱 / 本地技术框架**。所有 3D（`.vrm`）、Live2D 模型包与 TTS 权重仅通过宿主机 `./data/` 外置挂载并被 `.gitignore` 严格忽略，**严禁将模型文件重新打包分发、上传公开仓库、打入公开 Docker 镜像或用于商业转售**；公开展示视频/直播或界面时须保留上述完整作者署名并标明合成语音；导入 Live2D 模型时完整保留原目录结构不重命名。

---

## 2. 系统整体架构

系统采用**单中枢（Agent Core）+ 多通道（Channels）+ 渲染无关形象协议（Avatar Protocol）+ 插件生态（Tools/MCP）**的分层架构：

```mermaid
flowchart TB
    subgraph Hardware["硬件感知接入层 (萤石摄像头)"]
        EZ["萤石摄像头\n(局域网 RTSP 音视频流)"]
        DEMUX["FFmpeg / PyAV 流分离器\n(低延迟 TCP + 断流重连)"]
        AUDIO_PIPE["音频管道\n(16kHz PCM -> 唤醒词 -> VAD -> STT)"]
        VIDEO_PIPE["视觉管道\n(子码流抽帧 -> 轻量在位检测 -> 按需 VLM)"]
    end

    subgraph Frontend["网页前端 (React + 双渲染引擎 + 节能控制)"]
        UI["极简 HUD 对话栏 & 总控设置中心"]
        ECO["智能节能控制器\n(Visibility / Idle / 离座休眠)"]
        ADAPTER["统一形象适配层 (Avatar Adapter)"]
        R3D["3D 小屋引擎\n(Three.js + VRM)"]
        RL2D["Live2D 引擎\n(PixiJS + Cubism SDK)"]
    end

    subgraph IM["IM 聊天通道"]
        IM_GW["Discord Bot / QQ (OneBot) / 企微"]
    end

    subgraph Core["Agent 核心中枢 (FastAPI + WebSocket)"]
        ROUTER["统一消息路由 & 会话管理"]
        CARD["角色人设卡加载器\n(deepseek_maid.yaml)"]
        LLM["OpenAI 兼容 LLM 调度层\n(Ollama / vLLM / llama.cpp)"]
        TTS["语音合成引擎\n(GPT-SoVITS / CosyVoice / Edge-TTS)"]
        MEM["记忆系统\n(短期对话 + SQLite 长期记忆)"]
        PROACTIVE["主动关怀调度器\n(在位状态 / 冷却策略 / 勿扰模式)"]
        AVATAR_STATE["渲染无关状态机\n(仅在有活跃观看端时推送)"]
        TOOLMGR["Function Calling / MCP 中心\n(权限分级 + 审批护栏)"]
    end

    subgraph Tools["可扩展插件"]
        NC["Nextcloud (CalDAV / WebDAV)"]
        DC["Discord 工具"]
        SYS["服务器 Harness (硬件/容器监控)"]
        MCP["通用外部 MCP Servers"]
    end

    EZ --> DEMUX
    DEMUX --> AUDIO_PIPE
    DEMUX --> VIDEO_PIPE
    AUDIO_PIPE -->|语音指令文本| ROUTER
    VIDEO_PIPE -->|在位状态 / 情景摘要| PROACTIVE

    UI <-->|REST / WebSocket| ROUTER
    ECO -->|client:sleep / wake| AVATAR_STATE
    AVATAR_STATE -->|统一语义指令| ADAPTER
    ADAPTER --> R3D
    ADAPTER --> RL2D
    PROACTIVE -.->|离座/归来事件| ECO

    IM_GW <--> ROUTER
    CARD --> LLM
    ROUTER <--> LLM
    ROUTER <--> MEM
    PROACTIVE --> ROUTER
    LLM --> TTS
    TTS -->|音频 + 口型振幅| UI
    LLM --> AVATAR_STATE
    LLM <--> TOOLMGR

    TOOLMGR <--> NC
    TOOLMGR <--> DC
    TOOLMGR <--> SYS
    TOOLMGR <--> MCP
```

---

## 3. 多模态交互与萤石硬件接入设计

### 3.1 萤石摄像头统一音视频输入底座（核心硬件方案）

既然你现有**萤石（EZVIZ）摄像头**作为主要语音和视频来源，最稳妥、隐私性最好且零云端费用的接入方式是**局域网本地 RTSP 拉流 + FFmpeg/PyAV 单连接音视频分流**：

1. **前置设备配置**
   - 在萤石云 App 或设备局域网管理中确认开启局域网实时视频流（RTSP），固定摄像头的局域网静态 IP（在路由器绑定 DHCP 静态分配），并获取机身底部/标签上的 **6 位设备验证码**。
   - 标准局域网拉流地址格式（依具体型号略有差异，设置中心支持自定义模板与连通测试）：
     - 主码流（高清，适合按需 VLM 识图）：`rtsp://admin:<设备验证码>@<摄像头IP>:554/h264/ch1/main/av_stream`
     - 子码流（低码率低 CPU 占用，推荐日常常驻）：`rtsp://admin:<设备验证码>@<摄像头IP>:554/h264/ch1/sub/av_stream`
2. **单流复用与低延迟解码**
   - 后端使用一个常驻的 `FFmpeg` / `PyAV` 工作协程拉取**子码流**（带低延迟参数 `-rtsp_transport tcp -fflags nobuffer -flags low_delay`），同时分离出两条内存管线，避免重复建连把摄像头撑爆：
     - **音频支路**：将摄像头内置麦克风音轨（常见为 G.711 A-law/u-law 或 AAC）实时重采样为 `16kHz / 单声道 / 16-bit PCM`，持续送入本地唤醒词检测与 VAD。
     - **视频支路**：平时丢弃绝大多数帧，仅按配置间隔（如每 10~30 秒）解码 1 帧关键帧放入内存，几乎不消耗 CPU。
3. **工程稳定性与实战细节**
   - **断流自动重连**：摄像头重启或 Wi-Fi 抖动时，采用指数退避（2s -> 5s -> 15s）自动重连，并在前端左上角状态胶囊显示摄像头连接状态。
   - **红外夜视适配**：萤石摄像头暗光下会自动切入黑白红外夜视模式。视觉管线检测到画面为灰度/低饱和度时，在给 VLM 的提示词中附加“当前为红外夜视画面，环境较暗”，防止模型误判物体颜色或环境。
   - **关于语音播放输出**：萤石局域网 RTSP 协议通常单向拉流最稳定，向摄像头自带小喇叭推流（双向对讲）不仅音质单薄、协议封闭，还极易产生强烈回声。因此推荐**“萤石负责听和看，电脑音箱/浏览器网页负责发声”**；如果未来确有需要，再针对具体型号扩展 ONVIF Backchannel 作为可选插件。

---

### 3.2 文字输入与多端同步

#### 3.2.1 网页前端对话
- 主屏保持纯净的虚拟形象空间，底部提供紧凑输入栏，回复以**浮动说话气泡**（流式打字机效果）+ **可选语音播报**呈现，侧边可展开完整历史对话抽屉。
- 模型调用工具期间，气泡展示实时状态（如“正在翻看 Nextcloud 日程…”），角色同步切换思考/记笔记动作。
- 支持一键快捷指令芯片（`今日日程`、`服务器体检`、`勿扰 2 小时`、`切换 Live2D/3D`、`立即节能`）。

#### 3.2.2 聊天软件（Discord / QQ / 微信）
所有 IM 通道接入统一会话路由，保证在外面用手机聊天和在家对着小屋聊天记忆无缝衔接：
- **Discord（优先落地）**：官方 Bot API 稳定，支持私聊、Embed 监控/日程卡片及危险操作的按钮二次确认。
- **QQ**：通过开源协议端（如 NapCat / Lagrange + OneBot v11 WebSocket）接入，支持文字与图片收发。
- **微信（避坑建议）**：

> [!WARNING]
> **个人微信接入风控说明**
> 非官方个人微信机器人协议目前风控极严，存在封号风险。建议优先使用**企业微信自建应用**（个人可免费注册，开启微信插件后可直接在个人微信里像好友一样双向收发消息），稳定合规且支持图文卡片；或以 Bark / Server酱作为单向推送兜底。

---

### 3.3 语音交互（基于萤石麦克风流）

```mermaid
sequenceDiagram
    participant U as 用户
    participant EZ as 萤石摄像头 (RTSP 音频流)
    participant WW as 唤醒词 + VAD (CPU)
    participant STT as 本地 STT (SenseVoice/Whisper)
    participant Core as LLM + 人设卡 + 工具中枢
    participant TTS as 语音合成 (TTS)
    participant Web as 网页端 / 本机音箱

    U->>EZ: 呼唤 "大肥鱼 / DS / DeepSeek"
    EZ->>WW: 16kHz PCM 持续低延迟音频流
    WW-->>Web: 唤醒前端(若处于节能模式则自动唤醒) + 播放短应答音
    U->>EZ: "明天上午十点提醒我开会"
    WW->>STT: VAD 切分有效人声片段
    STT->>Core: 识别文本
    Core->>Core: 按人设卡推理 + 调用 Nextcloud 日历工具
    Core->>TTS: 流式生成口语化回复（剥离标签与 Markdown）
    TTS-->>Web: 播放语音 + 驱动 3D/Live2D 口型同步
    Note over WW,TTS: 播报期间自动暂停唤醒监听或启用回声门控，杜绝自己唤醒自己
    Note over U,WW: 播报后保持 10 秒免唤醒连续追问窗口
```

**体验优化要点**：
- **多唤醒词与降噪**：支持 `"大肥鱼"` / `"DS"` / `"DeepSeek"`（推荐使用 `openWakeWord` 自定义训练）；由于萤石麦克风距离用户可能比桌面麦稍远（1~3 米），建议在进入唤醒词/STT 前串联轻量级降噪与自动增益控制（如 `WebRTC APM` / `RNNoise`），大幅提升远场识别率。
- **防回声自激**：当网页端或电脑音箱播放管家 TTS 语音时，向后端发送音频播报起止信号，在播报期间提高唤醒阈值或暂停采集，防止萤石麦克风把管家自己的声音录回去形成无限循环。
- **打断与连续对话**：回答结束后保留 8~15 秒免唤醒追问窗口；播报途中支持通过网页按钮或特定打断口令随时静音。

---

### 3.4 视觉感知、主动关怀与节能联动

采用**四级低功耗管道**，绝不让 VLM 24 小时狂转：

1. **L0 隐私与硬开关**：前端常驻一键暂停视觉感知按钮；抽帧图片**仅驻留内存、绝不写盘、不上传云端**；支持配置每日隐私勿扰时段。
2. **L1 轻量在位与姿态检测（纯 CPU，每 10~30 秒）**：利用 `MediaPipe` / `YOLO-nano` 分析萤石子码流单帧，输出结构化状态：
   - `user_present`（书桌/画面中是否有人）
   - `continuous_sit_minutes`（连续在位久坐时长）
   - `away_minutes`（离座时长）
   - `posture_flag`（是否长时间低头/趴桌）
   - **关键联动**：当 `away_minutes` 超过阈值（如 3 分钟），主动向网页端广播 `presence:away`，触发**网页端自动节能休眠**；人回来时立即广播 `presence:back`，唤醒画面并视情况温柔问候！
3. **L2 按需 VLM 语义理解（低频触发，每 10~15 分钟或状态突变）**：仅在久坐超标、深夜熬夜、长时间离座刚归来时，将当前帧交给本地轻量 VLM（如 `Qwen2.5-VL` / `MiniCPM-V`）生成一句话场景描述。
4. **L3 主动关怀引擎与防打扰冷却（Cooldown）**：
   - 结合场景描述、当前时间、Nextcloud 日历（是否正在开会）决定策略：不打扰 / 静默气泡或 IM 提醒 / 主动语音叮嘱。
   - 同类提醒强制冷却（默认 60 分钟）；支持口头临时静音（“我在忙，两小时别提醒我”）。

---

## 4. Function Calling 与插件体系设计

### 4.1 统一 Tool Registry + 原生兼容 MCP
所有能力抽象为标准工具插件，同时原生支持 **MCP（Model Context Protocol）** 客户端。未来接入新功能（天气、音乐、智能家居、RSS 等）只需在网页设置中心填入 MCP Server 配置即可热加载。

### 4.2 权限分级与安全护栏

| 风险等级 | 典型操作 | 默认执行策略 | 交互表现 |
| :--- | :--- | :--- | :--- |
| **L1 只读安全** | 查日程、查服务器温度/内存、搜网盘笔记 | 静默自动执行 | 角色切换“翻本子/查表”动作，直接回报 |
| **L2 可逆写入** | 新增日程、新增待办、追加日记 | 自动执行（可配确认） | 回复附带变更摘要与快速撤销入口 |
| **L3 外发/敏感** | 给他人发 Discord/微信消息、删日程、重启服务 | **强制二次确认**（可设联系人白名单） | Web 弹窗 / 语音确认 / IM 按钮确认 |

> [!CAUTION]
> **服务器 Harness 安全红线**：严禁暴露无限制的任意 Shell 执行工具。所有系统排查操作必须通过预定义只读探针或明确白名单接口暴露，防止本地小模型幻觉或外部聊天消息中的 Prompt Injection 造成误操作。

### 4.3 首批核心插件清单
1. **Nextcloud & Nextcloud Calendar 插件（CalDAV / WebDAV / OCS）**：
   - `calendar_list_events` / `calendar_create_event` / `calendar_update_or_delete_event`
   - `tasks_list_todos` / `tasks_manage_todo`
   - `files_search_note` / `files_append_daily_note`
   - 后台定时轮询日程，会前 15 分钟自动触发语音 + IM 提醒。
2. **Discord Bot 插件**：
   - `discord_send_message`（支持配置联系人昵称别名映射）
   - `discord_send_status_card`（发送漂亮的日报/监控 Embed 卡片）
   - `discord_read_recent_messages`（总结指定频道动态）
3. **服务器 Harness 插件**：
   - `system_get_overview`（CPU 使用率与温度、内存占用、磁盘剩余、Uptime）
   - `system_get_gpu_status`（GPU 型号、显存占用、温度、风扇转速）
   - `system_check_services`（白名单内 Docker 容器或系统服务健康度）
   - 支持阈值主动告警（如 GPU 温度 > 85°C 或内存 > 90% 时主动提醒）。

---

## 5. 网页前端：双模式形象引擎、节能模式与总控台

### 5.1 场景美学与空间规划
结合你的概念参考图，视觉主基调为**维多利亚复古航海风微缩小屋**（深蓝金边墙面 + 乳白墙裙 + 圆形黄铜舷窗 + 鲸鱼星图挂画 + 鲸鱼茶具与抱枕）：

![DeepSeek 鲸鱼娘 3D 航海风小屋概念图](./data/assets/live2d/room_concept.png)

- **3D 场景交互锚点**：圆桌双凳（及可选单人小沙发）供坐下喝茶、圆形舷窗同步现实昼夜/天气光影（入夜自动点亮床头台灯）、边柜书籍与茶具供日常巡检、点击鲸鱼抱枕触发微交互彩蛋。
- **Live2D 场景复用**：直接将这张概念图（及其生成的日/夜/雨天变体）作为 Live2D 模式的高清 2D 房间背景，并加入随鼠标微微移动的视差景深（Parallax），保证两种模式审美完全统一！

---

### 5.2 双模式形象引擎：3D <-> Live2D 一键无缝切换

为了让你在不同设备性能、开发阶段和个人心情之间自由切换，前端采用**渲染无关的统一形象适配层（Avatar Adapter）**：

```mermaid
flowchart LR
    CORE["后端状态机\n下发统一语义指令:\n{mood, action, lipSync, speaking}"] --> ADAPTER["前端 Avatar Adapter\n(模式路由 + 能力映射)"]

    ADAPTER -->|模式 A: 3D 小屋| VRM["Three.js + @pixiv/three-vrm\n- 完整 3D 房间巡游寻路\n- 坐下/溜达/看海/鞠躬\n- 物理骨骼 + 动态昼夜光照"]
    ADAPTER -->|模式 B: Live2D| L2D["PixiJS + pixi-live2d-display\n- 高清航海小屋 2D 背景\n- 二次元立绘极致还原\n- 超低显存/核显友好"]
```

**双模式核心设计规范**：
1. **统一语义指令协议**：后端只发送抽象语义（如 `mood: "happy"`、`action: "bow"`、`lip_sync: 0.72`），绝不写死某个引擎的骨骼名或参数名。
2. **动作与表情双端映射表**（配置在人设卡中，热更新生效）：

| 语义状态 / 动作 | 3D 模式（VRM）表现 | Live2D 模式（Cubism + 动态背景）表现 |
| :--- | :--- | :--- |
| `idle_wander`（日常闲暇 / `idleTarget`） | 在小屋网格内自主溜达、看舷窗、坐圆桌喝茶 | **与 3D 共享同一套 `IdleAI` 调度**：背景平滑微移聚焦对应区域（舷窗/茶桌/床边暖灯），角色同步轻移站位并播放自然呼吸/眨眼/整理发丝微动作 |
| `greet / bow`（问候/鞠躬） | 转向镜头行标准女仆鞠躬礼 | 触发 `Greet` 挥手/轻鞠躬动作组 + 微笑表情 |
| `sit`（坐下） | 走到圆桌凳/沙发锚点播放坐下过渡动画 | 切换坐姿差分立绘或微调茶桌景深构图 |
| `thinking / tool`（思考/查工具） | 托腮或低头翻看小本本 | 切换 `Thinking` 表情（眼神微抬 + 轻晃头） |
| `speaking`（说话） | 音频振幅驱动 `aa/ih/ou` 口型 + 情绪手势 | 音频振幅驱动 `ParamMouthOpenY` + 身体轻摆 |
| `remind / care`（提醒/关切） | 走到画面前叉腰轻提醒或挥手示意 | 触发 `Care / Pout` 关切表情 + 气泡高亮提示 |

3. **Live2D 零冲突动态背景设计**：
   - **DOM 双层物理隔离**：底层独立动态背景层（`z-index: 1`，`pointer-events: none`）+ 上层透明 Live2D 画布（`z-index: 10`，`backgroundAlpha: 0`）。绝不将背景视频或复杂滤镜混入 Live2D 的 WebGL 舞台，彻底杜绝 Cubism 蒙版（Clipping Mask）穿帮、发丝黑边与点击事件冲突。
   - **双素材动态模式**：
     - **概念图 + 轻量 2D 氛围合成（默认）**：直接复用航海小屋概念图（支持日/夜双图或单图自动昼夜调色），通过独立 2D Canvas 叠加克制的舷窗光束呼吸、海面微光、夜晚台灯暖光脉冲与慢速星尘，并辅以 ±8px 安全出血视差；
     - **无缝循环动态视频背景（可选）**：支持直接放入 `.webm/.mp4` 动态小屋循环视频（硬件解码，零 WebGL 竞争），并随昼夜平滑淡入切换。
   - **节能全层同步冻结**：进入节能休眠时，底层动态视频/2D 氛围动效与上层 Live2D 同步暂停到 **0 FPS**。
4. **安全切换与显存彻底释放**：
   - 点击顶部栏“3D / Live2D”切换按钮时，系统会**完全卸载并销毁旧渲染器实例**（调用 Three.js 的 `renderer.dispose()` / 清理 geometry 与 texture，或销毁 PixiJS App），避免同时驻留两个 WebGL 上下文导致显存泄漏。
   - 对话历史、当前会话状态、语音播放进度与人设记忆在切换瞬间**零中断保留**。

#### 5.2.1 已有 `.vrm` 鲸鱼娘模型接入规范（已就绪）
当前已完成从 `.pmx` 到标准 **VRM 1.0** 模型的准备，直接作为 3D 模式核心资产挂载使用：
- **外置资产不进代码/镜像**：模型文件放置于宿主机挂载目录 `./data/assets/vrm/`（例如 `deepseek_maid.vrm`），后端通过静态资源接口提供给前端加载，方便随时替换升级或新增服装版本。
- **前端加载与动作驱动**：使用 `@pixiv/three-vrm` 加载 VRM 1.0，自动绑定标准口型（`aa/ih/ou/ee/oh`）、自然眨眼（`blink`）、情绪表情（与 [deepseek_maid.yaml](./data/character_cards/deepseek_maid.yaml) 对应）、视线追踪（LookAt）以及 SpringBone 物理；日常动作（待机、溜达、坐下、鞠躬、挥手）通过外部 `.vrma` / Mixamo 重定向动画文件驱动，同样放于挂载目录热加载。
- **3D 小屋零建模开箱方案（无需手头有房间模型）**：
  - **第一阶段开箱即用**：系统内置由 Three.js **精细化程序化生成的维多利亚航海风微缩小屋**（精确按 VRM 真人身高比例定制 `4.2m × 4.2m` 场景，涵盖深蓝金边墙面、木地板、圆形星芒地毯、黄铜舷窗与昼夜海面/光束、鲸鱼星图挂画、复古边柜与茶具、波浪小床与可点击鲸鱼抱枕、可开关床头台灯、圆桌软凳以及 5 个防穿模交互锚点），体积几乎为 0 MB、加载极快且极其省电。
  - **未来随时升级高精度 `.glb`（可选）**：若日后想升级为写实/精细雕刻版 3D 小屋，只需将导出的 `room.glb` 放入 `./data/assets/vrm/` 并在设置页选中即可无缝替换；届时建议在 Blender 中保持地板平坦、按 `anchor_*` 命名 5 个交互空物体，或用图生 3D 工具（如 Tripo / Hunyuan3D）**分体生成单件家具（如茶壶、鲸鱼玩偶、扶手椅）再拼进程序化/简易房间**，比整张房间图一键转 3D 效果可控得多且绝不踩穿地板。

---

### 5.3 3D 自主行为状态机（Idle AI）
当处于 **3D 活跃观看状态** 且没有对话时，鲸鱼娘按时间与心情在房间内自由“生活”：

```mermaid
stateDiagram-v2
    [*] --> IdleWander: 活跃观看中
    IdleWander --> LookOutWindow: 走到舷窗看海
    IdleWander --> SitAtTable: 走到圆桌坐下喝茶
    IdleWander --> TidyCabinet: 走到边柜整理书本茶具
    IdleWander --> SleepyRest: 深夜时段打盹

    LookOutWindow --> IdleWander
    SitAtTable --> IdleWander
    TidyCabinet --> IdleWander

    IdleWander --> EcoSleep: 触发节能条件(无人观看/切页/离座)
    SitAtTable --> EcoSleep: 触发节能条件
    EcoSleep --> GreetUser: 重新观看 / 呼唤唤醒词 / 回到座位

    IdleWander --> GreetUser: 唤醒词 / 用户发消息
    GreetUser --> Listening: 专注倾听
    Listening --> ThinkingOrTool: 调用 LLM / Function Calling
    ThinkingOrTool --> Speaking: 流式气泡 + 语音口型同步
    Speaking --> IdleWander: 对话结束回到日常
```

---

### 5.4 网页端智能节能模式（Eco / Standby Mode）

针对“**没有人在看的时候，不需要跑 3D 动作和渲染**”的刚性需求，设计**前后端协同的四重节能机制**：

#### 1. 四种自动/手动触发条件（均可在设置中微调）
- **浏览器标签页不可见 / 窗口最小化**：监听原生 `Page Visibility API`（`document.visibilityState === 'hidden'`），切到其他标签页或最小化窗口 **5 秒后** 自动进入节能。
- **页面无交互超时（Idle Timeout）**：即使窗口留在屏幕上，若鼠标/键盘无操作超过设定时间（默认 5 分钟）且当前无对话进行，自动进入低功耗休眠。
- **萤石摄像头“人不在位”联动（核心亮点）**：即使你把网页常驻在副屏上，只要萤石 L1 检测发现你离开书桌超过设定时间（如 3 分钟），后端推送 `presence:away`，前端立刻自动冻结 3D/Live2D 渲染。
- **手动强制模式**：顶部状态栏支持一键在 `全特效 (60fps)` / `平衡 (30fps)` / `自动节能` / `纯文字极简模式（不加载任何模型）` 间切换。

#### 2. 进入节能模式后的实际降耗举措
- **前端渲染彻底暂停**：
  - 停止 `requestAnimationFrame` 主渲染循环（FPS 降至 **0**），停止 Three.js / Live2D 的每帧重绘、SpringBone 物理计算、阴影贴图刷新与粒子特效。
  - 画面保留休眠前的最后一帧静态截图（或优雅过渡为一张轻量低对比度“小憩中 · 节能休眠”静态遮罩），**浏览器 GPU 占用直接降为 0%**。
  - 停止前端自主寻路与闲逛计时器，不再触发任何 3D 动作过渡。
- **后端协同减负（Client-Aware Push）**：
  - 前端休眠时通过 WebSocket 发送 `{ type: "client_state", mode: "eco_sleep" }`。
  - 当后端检测到**当前没有任何处于活跃观看态的网页客户端**时，立即暂停角色 Idle AI 行为树计算，停止向前端推送动作/口型/光影状态帧；仅维持低开销的对话路由、IM 监听、定时日程和萤石基础感知。

#### 3. 秒级无感唤醒
以下任意事件发生时，前端立即发送 `client_state: active` 并瞬间恢复渲染（耗时 < 200ms）：
- 切回浏览器标签页或在页面上移动鼠标/点击；
- 对着萤石摄像头喊出唤醒词（“大肥鱼 / DS / DeepSeek”）；
- 萤石摄像头检测到你重新回到书桌前（此时角色还可以顺带触发一个可爱的“揉揉眼/欢迎回来”唤醒动作！）。

---

### 5.5 总控设置中心（Unified Control Panel）
延续“90% 留给治愈小屋，设置中心收拢全部复杂度”的原则，设置面板划分为 6 个清晰标签页：
1. **显示与节能**：一键切换 `3D 模式 / Live2D 模式 / 纯对话模式`；上传或切换本地 `.vrm` 与 Live2D 模型包；设置帧率上限（30/60fps）与自动节能超时（切页、无操作、离座联动开关）。
2. **角色人设卡**：可视化查看和编辑当前加载的 YAML 人设卡（名称、称呼、性格指令、主动关怀台词、表情动作映射），支持一键导入/导出人设卡文件与热重载。
3. **大模型配置**：OpenAI-compatible Base URL、API Key、主对话模型、VLM 视觉模型、温度参数与一键连通性测试。
4. **萤石摄像头与音视频**：配置萤石局域网 IP、RTSP 路径/码流（主/子码流）、设备验证码（加密存储）、一键测试拉流与实时画面预览；配置唤醒词列表、STT/TTS 引擎试听、防回声门控、视觉采样频率与隐私勿扰时段。
5. **插件与 Function Calling / MCP 中心**：卡片式管理 Nextcloud、Discord、QQ、企微、服务器 Harness 及外部 MCP Server；每张卡片含独立开关、账号凭据表单、权限分级（L1/L2/L3）、一键连通测试及工具调用调试日志。
6. **长期记忆库**：透明查看、编辑或删除管家记住的关于你的生活习惯与事实条目。

---

## 6. 标准化角色人设卡文件体系（Character Card Spec）

为了让鲸鱼娘的“灵魂”清晰可维护、可热更新且易于分享，系统定义了独立的 **YAML 格式角色人设卡规范**（后端启动或前端保存时自动校验加载）。

完整的开箱即用人设卡已为你准备好：
- 详细人设说明与对话样例：[Deepseek_女仆管家_角色人设卡.md](./docs/Deepseek_女仆管家_角色人设卡.md)
- 机器可直接加载的配置文件：[deepseek_maid.yaml](./data/character_cards/deepseek_maid.yaml)

人设卡包含 7 大核心模块：
1. **`meta`（元信息与署名）**：卡版本、角色名、原作者与二创来源署名、非商用声明。
2. **`identity`（基础身份与称呼）**：外貌意象、背景故事（航海小屋女仆）、对用户的默认称呼及允许的昵称列表。
3. **`personality`（性格维度与行为准则）**：核心性格标签、说话口癖、严禁出现的出戏行为（如拒绝输出冗长 Markdown 表格给语音朗读）。
4. **`channel_styles`（分端输出风格）**：分别约束 `web_voice`（极简口语+情绪标签）、`im_chat`（结构清晰+适度亲昵）和 `proactive_alert`（轻柔关切不啰嗦）的回复规范。
5. **`prompts`（系统提示词模板与 Few-Shot 示例）**：含动态变量占位符（如 `{{current_time}}`、`{{user_name}}`、`{{user_memory}}`、`{{vision_context}}`）以及高质量问答示范，显著提升本地中小模型的扮演稳定性。
6. **`triggers`（快捷情景台词库）**：唤醒应答短语（听到“大肥鱼”瞬间直接本地播放，0 延迟不用等 LLM！）、节能唤醒问候、久坐/熬夜提醒风格参考。
7. **`avatar_binding`（声线与 3D/Live2D 动作映射）**：绑定 TTS 音色参数，以及抽象情绪/动作标签分别映射到 VRM BlendShapes 和 Live2D Expressions/Motions 的对照表。

---

## 7. 推荐技术栈与算力规划

### 7.1 推荐技术栈

| 层级 | 推荐选型 | 说明 |
| :--- | :--- | :--- |
| **Web 前端** | `React` + `TypeScript` + `Vite` + `Tailwind CSS` + `Zustand` | 轻量高效，状态管理与设置抽屉开发极快 |
| **3D / Live2D 引擎** | `@react-three/fiber` + `@pixiv/three-vrm` **&** `pixi.js` + `pixi-live2d-display` | 均采用按需懒加载（Dynamic Import），切哪种加载哪种，彻底隔离资源 |
| **后端中枢** | `Python 3.12` + `FastAPI` + `WebSocket` + `APScheduler` | 统一承载 LLM、人设卡加载、工具调度与状态广播 |
| **萤石流媒体接入** | `FFmpeg` / `PyAV` + `WebRTC APM / RNNoise` | 局域网 RTSP 单连接解复用、远场降噪、低延迟抽帧 |
| **语音与视觉推理** | `openWakeWord` + `Silero VAD` + `SenseVoiceSmall` + `GPT-SoVITS / Edge-TTS` + `MediaPipe / YOLO-nano` | 高频轻量全放 CPU，核心模型按需占 GPU |
| **数据存储** | `SQLite`（配置/日志/定时任务）+ `sqlite-vec`（长期记忆）+ `YAML`（角色人设卡） | 单机易备份，敏感凭据（萤石验证码、Nextcloud 密码、Bot Token）使用本机密钥加密落盘 |

### 7.2 显存与性能分配建议
- **CPU 常驻层（0 显存）**：萤石 RTSP 解复用、`openWakeWord`、`Silero VAD`、`MediaPipe/YOLO-nano` 在位检测、`SenseVoiceSmall` 语音识别。
- **GPU 显存档位**：
  - **12GB 显存**：主 LLM 选用 7B~14B 工具调用能力强的量化模型；TTS 可选零显存的 `Edge-TTS` 或轻量化模型；VLM 走 Ollama 按需加载。
  - **24GB 显存**：主 LLM（14B~32B）+ 本地定制女仆声线 TTS + 轻量 VLM 可舒适共存。
- **网页端节能收益**：配合智能节能模式与 Live2D 模式，日常把网页挂在副屏时，前端渲染在无人观看或切走窗口后几乎 **0% GPU 占用**，完全不与本地 LLM 抢显存。

---

## 8. Docker 容器化部署设计

系统以 **Docker Compose 一键编排**为标准交付形态，遵循**“镜像轻量纯净、模型与个人数据全外置挂载、可选组件按 Profile 按需启停”**原则，确保单机迁移、升级和备份只需打包一个 `./data` 目录。

### 8.1 容器拓扑与服务拆分

```mermaid
flowchart TB
    USER["用户浏览器\n(PC / 副屏 / 平板)"] -->|"HTTP/WS :8080\n(或 HTTPS 反代)"| WEB["maid-web\n(Nginx + 静态前端)"]

    subgraph Compose["Docker Compose (maid-net)"]
        WEB -->|"/api & /ws 反代"| CORE["maid-core\n(FastAPI + FFmpeg + 插件/MCP\n+ 唤醒/VAD/STT/L1检测)"]
        CORE -.->|"可选 profile: local-tts"| TTS["maid-tts\n(GPT-SoVITS / CosyVoice)"]
        CORE -.->|"可选只读容器监控"| PROXY["docker-socket-proxy\n(只读暴露容器状态)"]
    end

    CORE <-->|"host.docker.internal\n或共享 Docker 网络"| LLM_HOST["宿主机 / 同机容器\nOllama / vLLM / Nextcloud"]
    EZVIZ["局域网萤石摄像头\n(RTSP :554)"] -->|"TCP 拉流"| CORE
    HOST["宿主机系统只读挂载\n/proc /sys + NVIDIA GPU"] -.->|"硬件体检"| CORE
    VOL["宿主机持久化目录 ./data\n(db / character_cards / vrm / live2d / cache)"] <--> CORE
```

| 容器服务 | 基础镜像 | 职责 | 启停策略 |
| :--- | :--- | :--- | :--- |
| **`maid-web`** | 多阶段 `node:22-alpine` -> `nginx:alpine` | 托管前端静态文件，统一反向代理 `/api`、`/ws`、`/assets`，只对外暴露单端口（如 `8080`），彻底杜绝 CORS 跨域 | 默认启动（< 50MB） |
| **`maid-core`** | `python:3.12-slim`（内置 `ffmpeg`） | 核心大脑、人设卡、工具与 MCP 调度、Discord/QQ/企微、Nextcloud、萤石 RTSP 音视频分流、CPU 语音/在位管线 | 默认启动 |
| **`maid-tts`** | PyTorch CUDA / CPU 镜像 | 独立运行 `GPT-SoVITS` 或 `CosyVoice` 定制女仆音色，与核心后端彻底解耦，避免核心镜像臃肿 | 可选（`--profile local-tts`） |
| **`docker-socket-proxy`** | `tecnativa/docker-socket-proxy` | 安全只读代理宿主机 `docker.sock`，仅放行 `CONTAINERS=1` 供 Harness 查服务健康，防止容器越权 | 可选（`--profile harness-docker`） |

### 8.2 宿主机挂载目录规范（热替换与备份）
所有模型、人设卡、数据库与下载缓存均挂载在宿主机 `./data/` 下，**绝不打入 Docker 镜像**：

```text
deepseek-maid/
├── docker-compose.yml
├── .env                          # 时区 TZ、端口、本机加密主密钥等基础变量
└── data/
    ├── db/                       # SQLite 数据库（加密凭据、对话记录、长期记忆）
    ├── character_cards/          # 角色人设卡（含 deepseek_maid.yaml，支持热重载）
    ├── assets/
    │   ├── vrm/                  # 放置你准备好的 .vrm 鲸鱼娘模型、.glb 小屋与 .vrma 动作
    │   └── live2d/               # 放置 Live2D 模型包与 2D 航海小屋背景图
    └── models_cache/             # 持久化缓存 SenseVoice / openWakeWord / YOLO 权重
```

### 8.3 `docker-compose.yml` 参考骨架

```yaml
services:
  maid-web:
    build: ./frontend
    container_name: deepseek-maid-web
    ports:
      - "${MAID_PORT:-8080}:80"
    depends_on:
      - maid-core
    restart: unless-stopped
    networks:
      - maid-net

  maid-core:
    build: ./backend
    container_name: deepseek-maid-core
    environment:
      - TZ=${TZ:-Asia/Shanghai}
      - HOST_PROC=/host/proc
      - HOST_SYS=/host/sys
      - HOST_ROOTFS=/host/rootfs
      - MAID_MASTER_KEY=${MAID_MASTER_KEY}
    extra_hosts:
      - "host.docker.internal:host-gateway"   # 方便直连宿主机 Ollama / vLLM / Nextcloud
    volumes:
      - ./data/db:/app/data/db
      - ./data/character_cards:/app/character_cards
      - ./data/assets:/app/assets:ro
      - ./data/models_cache:/app/models_cache
      # 宿主机只读硬件探针挂载（供服务器 Harness 监控真实温度/内存/磁盘）
      - /proc:/host/proc:ro
      - /sys:/host/sys:ro
      - /:/host/rootfs:ro
    # 如需在容器内直接读取 NVIDIA GPU 温度与显存，取消下方注释（需安装 nvidia-container-toolkit）
    # deploy:
    #   resources:
    #     reservations:
    #       devices:
    #         - driver: nvidia
    #           count: all
    #           capabilities: [gpu, utility]
    restart: unless-stopped
    networks:
      - maid-net

  docker-socket-proxy:
    image: tecnativa/docker-socket-proxy:latest
    profiles: ["harness-docker"]
    environment:
      - CONTAINERS=1
      - POST=0                   # 严格只读，禁止通过代理执行任何写/删操作
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    restart: unless-stopped
    networks:
      - maid-net

networks:
  maid-net:
    driver: bridge
```

### 8.4 Docker 环境关键实战细节
1. **宿主机硬件监控不失真**：容器内直接调 `psutil` 默认拿到的是容器自身视图；通过只读挂载 `/proc`、`/sys` 和 `/` 到 `/host/*`，后端 Harness 即可准确读取宿主机真实 CPU 温度、总内存与根磁盘余量。
2. **萤石摄像头局域网连通**：默认 `bridge` 网络即可主动向外访问局域网内的萤石静态 IP（`rtsp://<ip>:554`），无需开放高危的 `network_mode: host`。
3. **统一时区同步**：务必通过 `.env` 注入正确 `TZ`，确保 Nextcloud 日程提醒、深夜熬夜判断与 3D 舷窗昼夜光影与本地时间一致。
4. **跨设备局域网访问与音频播放**：若在平板/另一台电脑打开家庭服务器上的网页，建议在宿主机前端加一层轻量 HTTPS 反代（如 Caddy / Tailscale Serve），防止浏览器在非 `localhost` HTTP 下限制音频自动播放或麦克风权限。

---

## 9. 分阶段落地路线图（MVP 到完全体）

> [!TIP]
> 既然你的 **VRM 1.0 鲸鱼娘模型已经就绪**，Phase 1 可以直接让 3D 鲸鱼娘在 Docker 化的网页小屋里登场说话，同时预留统一 `Avatar Adapter` 接口供 Phase 2 无缝接入 Live2D 切换！

```mermaid
flowchart LR
    P1["Phase 1: Docker 核心骨架 + 3D VRM MVP\n(1~2 周)\nDocker Compose 一键编排\n挂载 VRM 1.0 + 基础小屋 + 节能模式\nFastAPI + LLM + 人设卡 + Harness"]
    P2["Phase 2: 实用管家 + Live2D 双模式\n(2 周)\nNextcloud 日历/网盘 + Discord Bot\n网页总控设置中心上线\n接入 Live2D 与 3D 一键无缝切换"]
    P3["Phase 3: 萤石摄像头语音闭环\n(2 周)\n容器内萤石 RTSP 音视频分流\n唤醒词 + STT/TTS + 防回声门控\n3D/Live2D 口型同步与自主巡游"]
    P4["Phase 4: 视觉关怀与完整生态\n(持续迭代)\n萤石在位检测联动网页自动节能\nL2 VLM 主动关怀与冷却引擎\n长期记忆 + 企微/QQ + 通用 MCP"]

    P1 --> P2 --> P3 --> P4
```

