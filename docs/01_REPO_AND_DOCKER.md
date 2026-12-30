# 01 · 代码仓库结构、依赖与 Docker 部署规范

---

## 1. 标准 Monorepo 目录树

请严格按以下目录结构创建项目，不要随意扁平化或更改顶层目录名称：

```text
deepseek-maid/
├── docker-compose.yml                # 标准编排文件（支持 local-tts / harness-docker profiles）
├── .env.example                      # 环境变量模板（提交仓库）
├── .gitignore                        # 忽略 .env, data/db/*, data/sdk/*, data/models_cache/*, data/assets/vrm/*.vrm, data/assets/live2d/* 等
├── CAMERA_SDK_GUIDE.md               # 萤石 CS-C6CN-3B2WFR 局域网私有协议与海康 SDK 必读规范
├── docs/                             # 本工程规格文档目录
├── data/                             # 运行时挂载根目录（宿主机持久化）
│   ├── db/                           # SQLite 数据库文件 (maid.db)
│   ├── character_cards/              # 人设卡 YAML 目录
│   │   └── deepseek_maid.yaml        # 默认深海鲸鱼娘女仆人设卡
│   ├── sdk/                          # 可选：挂载海康 Linux64 HCNetSDK (libhcnetsdk.so + HCNetSDKCom/)，不打进镜像
│   ├── assets/
│   │   ├── vrm/                      # 放置用户 VRM 1.0 模型、.glb 小屋与 .vrma 动作
│   │   ├── live2d/                   # 放置 Live2D 模型包 (.model3.json) 与 2D 背景图
│   │   └── audio_cache/              # 零延迟唤醒词预缓存音频
│   └── models_cache/                 # openWakeWord / Silero VAD / SenseVoice / YOLO 权重缓存
├── backend/
│   ├── Dockerfile
│   ├── pyproject.toml                # 依赖管理与 pytest/ruff 配置
│   ├── requirements.txt              # 锁定主要依赖版本
│   ├── app/
│   │   ├── main.py                   # FastAPI 入口、生命周期管理 (lifespan)、静态资产挂载
│   │   ├── config.py                 # pydantic-settings 环境变量配置
│   │   ├── core/
│   │   │   ├── database.py           # aiosqlite 连接池与自动迁移 (DDL 初始化)
│   │   │   ├── crypto.py             # Fernet 凭据加解密与脱敏掩码工具
│   │   │   ├── event_bus.py          # 进程内异步事件总线 (Presence / Tool / Avatar / Eco)
│   │   │   ├── ws_manager.py         # WebSocket 连接管理、client_state 活跃客户端统计
│   │   │   └── persona.py            # YAML 人设卡加载、校验、热重载、System Prompt 组装器
│   │   ├── api/
│   │   │   ├── routes_chat.py        # 对话历史、文字发送、工具确认审批 REST 接口
│   │   │   ├── routes_settings.py    # 模型/插件/萤石/节能/人设卡统一配置 REST 接口
│   │   │   ├── routes_assets.py      # VRM / Live2D / 背景图扫描列表与上传接口
│   │   │   ├── routes_memory.py      # 长期记忆 CRUD 接口
│   │   │   ├── routes_health.py      # 健康检查与系统状态接口
│   │   │   └── ws_endpoint.py        # /ws 双向实时通信端点
│   │   ├── agent/
│   │   │   ├── orchestrator.py       # 核心对话编排器（消息路由 -> LLM -> 工具循环 -> 标签解析）
│   │   │   ├── llm_client.py         # OpenAI 兼容异步客户端（流式输出 + Function Calling）
│   │   │   ├── memory_service.py     # 短期滑窗 + 长期记忆检索与提取
│   │   │   ├── tag_parser.py         # 解析 [mood:...][action:...] 并清洗 TTS 文本
│   │   │   ├── idle_ai.py            # 3D 房间自主行为状态机（无活跃客户端时自动休眠）
│   │   │   └── proactive_engine.py   # 主动关怀调度器（久坐/熬夜/日程提醒 + Cooldown + 勿扰）
│   │   ├── tools/
│   │   │   ├── registry.py           # 统一 ToolRegistry（含 L1/L2/L3 风险分级与审批挂起）
│   │   │   ├── mcp_bridge.py         # MCP (Model Context Protocol) 外部工具桥接器
│   │   │   ├── harness_plugin.py     # 服务器硬件体检插件（CPU/内存/磁盘/GPU/Docker 只读）
│   │   │   ├── nextcloud_plugin.py   # Nextcloud CalDAV 日历/待办 + WebDAV 笔记插件
│   │   │   ├── discord_plugin.py     # Discord Bot 双向通道 + 发消息/Embed/读频道工具
│   │   │   └── camera_plugin.py      # 摄像头 8000 端口云台 PTZ / 预置点 / 喇叭喊话工具
│   │   ├── media/
│   │   │   ├── ezviz_stream.py       # 萤石 554 RTSP UDP 低延迟拉流、后台覆写最新帧与音视频分流
│   │   │   ├── hik_camera.py         # 萤石 8000 端口海康 SDK 封装（支持 Linux .so / Windows Bridge）
│   │   │   ├── audio_pipeline.py     # 降噪 + openWakeWord 唤醒词 + Silero VAD + STT + 防回声门控
│   │   │   ├── tts_service.py        # TTS 抽象层（Edge-TTS / GPT-SoVITS / CosyVoice）+ 振幅包络提取
│   │   │   └── vision_pipeline.py    # L1 在位/久坐检测 (CPU) + L2 按需本地 VLM 场景摘要
│   │   └── schemas/                  # Pydantic 请求/响应/WS/工具数据模型
│   └── tests/                        # pytest 单元测试与接口契约测试
└── frontend/
    ├── Dockerfile                    # 多阶段构建：node:22-alpine -> nginx:alpine
    ├── nginx.conf                    # 静态托管 + /api /ws /assets 反向代理
    ├── package.json
    ├── tsconfig.json
    ├── vite.config.ts
    ├── tailwind.config.js
    └── src/
        ├── main.tsx
        ├── App.tsx
        ├── types/                    # 严格对应 03_API_AND_WS_CONTRACT.md 的 TS 类型定义
        ├── services/
        │   ├── apiClient.ts          # REST 请求封装
        │   ├── wsClient.ts           # WebSocket 自动重连、心跳与事件分发
        │   └── audioPlayer.ts        # TTS 音频播放 + Web Audio Analyser 实时口型振幅
        ├── store/
        │   ├── useAppStore.ts        # 全局状态（连接状态、显示模式、Eco 状态、系统指标）
        │   ├── useChatStore.ts       # 对话消息、流式气泡、待确认工具审批弹窗队列
        │   └── useSettingsStore.ts   # 设置项缓存与保存
        ├── engine/
        │   ├── IAvatarRenderer.ts    # 3D 与 Live2D 统一渲染器抽象接口
        │   ├── EcoController.ts      # 四重节能控制器（Visibility / Idle / Presence / Manual）
        │   ├── vrm/
        │   │   ├── VrmRoomRenderer.ts    # Three.js + @pixiv/three-vrm 3D 小屋渲染器
        │   │   ├── RoomSceneBuilder.ts   # 默认程序化航海小屋 + 可选 .glb 加载与锚点解析
        │   │   ├── VrmAnimator.ts        # 表情混合、眨眼、LookAt、口型同步、动画状态机
        │   │   └── DayNightLighting.ts   # 舷窗昼夜光影与台灯联动
        │   └── live2d/
        │       ├── Live2dRenderer.ts         # 透明画布 PixiJS + pixi-live2d-display 渲染器
        │       ├── DynamicBackgroundLayer.tsx # 独立底层动态背景（图片+特效 / 循环视频 + 视差，与 L2D 物理隔离）
        │       └── bgEffectsCanvas.ts        # 轻量 2D Canvas 动态氛围（昼夜光束/海面微光/台灯呼吸/星尘）
        └── components/
            ├── StageCanvas.tsx       # 双引擎切换容器（安全 dispose 旧引擎）
            ├── TopStatusBar.tsx      # 左上状态胶囊 + 右上快速切换（3D/Live2D/节能/隐私）
            ├── SpeechBubble.tsx      # 浮动对话气泡 + 工具执行进度胶囊
            ├── ChatInputBar.tsx      # 底部极简输入栏 + 快捷指令芯片 + 历史抽屉开关
            ├── ChatHistoryDrawer.tsx # 完整聊天记录侧边抽屉
            ├── ToolConfirmModal.tsx  # L3 危险工具二次确认弹窗
            └── settings/             # 6 标签页总控设置中心
                ├── SettingsModal.tsx
                ├── DisplayEcoTab.tsx
                ├── PersonaTab.tsx
                ├── LlmTab.tsx
                ├── MediaEzvizTab.tsx
                ├── PluginsMcpTab.tsx
                └── MemoryTab.tsx
```

---

## 2. 依赖版本基线

### 2.1 后端核心依赖（`backend/requirements.txt`）

```text
# Web & Async Core
fastapi>=0.115.0,<1.0.0
uvicorn[standard]>=0.32.0
pydantic>=2.9.0
pydantic-settings>=2.6.0
aiosqlite>=0.20.0
httpx>=0.27.0
python-multipart>=0.0.12
PyYAML>=6.0.2
cryptography>=43.0.0
APScheduler>=3.10.4

# LLM & MCP
openai>=1.55.0
mcp>=1.2.0

# Core Plugins
psutil>=6.1.0
caldav>=1.4.0
webdav4>=0.10.0
discord.py>=2.4.0

# Media / TTS / Audio-Video (Phase 3 & 4 可按需启用，但镜像预装基础包)
edge-tts>=6.1.12
av>=13.0.0
numpy>=1.26.0,<2.0.0
Pillow>=10.4.0
# 可选重量级本地推理依赖放在 requirements-media.txt，避免 Phase 1 构建过慢：
# openwakeword, onnxruntime, funasr / faster-whisper, ultralytics / mediapipe, pynvml
```

> **重要工程建议**：将重型推理依赖拆成 `requirements.txt`（核心轻量，秒级构建）和 `requirements-media.txt`（Phase 3/4 启用本地语音视觉模型时通过构建参数 `INSTALL_MEDIA_ML=true` 安装），大幅加快开发期 Docker 构建速度。

### 2.2 前端核心依赖（`frontend/package.json` 关键包）

```json
{
  "dependencies": {
    "react": "^18.3.1",
    "react-dom": "^18.3.1",
    "zustand": "^5.0.0",
    "lucide-react": "^0.460.0",
    "three": "^0.170.0",
    "@pixiv/three-vrm": "^3.2.0",
    "@pixiv/three-vrm-animation": "^3.2.0",
    "pixi.js": "^7.4.2",
    "pixi-live2d-display": "^0.4.0"
  },
  "devDependencies": {
    "@types/react": "^18.3.12",
    "@types/react-dom": "^18.3.1",
    "@types/three": "^0.170.0",
    "typescript": "^5.6.3",
    "vite": "^6.0.0",
    "@vitejs/plugin-react": "^4.3.3",
    "tailwindcss": "^3.4.15",
    "autoprefixer": "^10.4.20",
    "postcss": "^8.4.49"
  }
}
```

> **注意**：
> 1. `pixi-live2d-display` 与 `pixi.js` v7 兼容性最稳定，**请勿擅自升级 `pixi.js` 到 v8**，否则会导致 Live2D 插件运行时报错。
> 2. 针对 VTube Studio（Cubism 4/5 `.moc3`）配布的 Live2D 模型，必须在 `frontend/index.html` 中优先加载新版 **Live2D Cubism Core**（`live2dcubismcore.min.js`，建议下载官方 SDK Core 放于 `frontend/public/libs/` 或按需加载）并使用 `pixi-live2d-display/cubism4` 子路径导入。
> 3. `.gitignore` 必须包含 `data/assets/vrm/*.vrm`、`data/assets/live2d/*`（可保留 `.gitkeep`），严禁将第三方配布模型提交至仓库或打入公开镜像。

---

## 3. Docker 与 Nginx 配置文件完整规范

### 3.1 `.env.example`

```dotenv
# 基础部署配置
MAID_PORT=8080
TZ=Asia/Shanghai

# 32-byte url-safe base64 Fernet key，留空则首次启动自动生成并保存到 ./data/db/.master.key
MAID_MASTER_KEY=

# 默认初始 LLM 连接（serverhost llama-swap 入口，可在网页总控设置中心随时切换）
DEFAULT_LLM_BASE_URL=http://192.168.0.58:1234/v1
DEFAULT_LLM_API_KEY=local-token
DEFAULT_LLM_MODEL=glm-5.3-flash

# jingjing-voice (Breeze TTS 2) 语音服务地址（可填 5090 台式机局域网 IP 或未来 1060 节点；关机时 1.5s 自动降级）
JINGJING_TTS_BASE_URL=http://192.168.0.100:8772/v1/audio/speech
JINGJING_TTS_CONNECT_TIMEOUT_SEC=1.5
JINGJING_TTS_DEFAULT_REF=xie
JINGJING_TTS_CFG_SCALE=2.0

# 萤石摄像头 CS-C6CN-3B2WFR 局域网配置（严禁提交真实验证码）
EZVIZ_IP=192.168.0.184
EZVIZ_USER=admin
EZVIZ_VERIFICATION_CODE=YOUR_6_CHAR_CODE
HIK_BRIDGE_URL=http://host.docker.internal:8001

# 容器构建选项（Phase 3/4 开启本地 ML 视觉语音依赖时设为 true）
INSTALL_MEDIA_ML=false

# 可选：启用 docker-socket-proxy 监控其他容器时的代理地址
DOCKER_PROXY_URL=http://docker-socket-proxy:2375
```

### 3.2 `backend/Dockerfile`

```dockerfile
FROM python:3.12-slim

ARG INSTALL_MEDIA_ML=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

# 安装 FFmpeg 及基础多媒体/编译依赖
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    libgl1 \
    libglib2.0-0 \
    curl \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt requirements-media.txt* ./
RUN pip install --upgrade pip && pip install -r requirements.txt && \
    if [ "$INSTALL_MEDIA_ML" = "true" ] && [ -f requirements-media.txt ]; then \
      pip install -r requirements-media.txt; \
    fi

COPY app ./app

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD curl -f http://localhost:8000/api/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
```

### 3.3 `frontend/Dockerfile`

```dockerfile
# Stage 1: Build
FROM node:22-alpine AS builder
WORKDIR /app
COPY package*.json ./
RUN npm ci
COPY . .
RUN npm run build

# Stage 2: Serve via Nginx
FROM nginx:1.27-alpine
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=builder /app/dist /usr/share/nginx/html
EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
```

### 3.4 `frontend/nginx.conf`

```nginx
server {
    listen 80;
    server_name _;
    client_max_body_size 200M;  # 支持在设置页上传 VRM / Live2D 模型包

    root /usr/share/nginx/html;
    index index.html;

    # 前端 SPA 路由
    location / {
        try_files $uri $uri/ /index.html;
    }

    # REST API 反代
    location /api/ {
        proxy_pass http://maid-core:8000/api/;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_read_timeout 120s;
    }

    # 外置资产静态访问（VRM / Live2D / 音频缓存）
    location /assets-static/ {
        proxy_pass http://maid-core:8000/assets-static/;
        proxy_set_header Host $host;
        add_header Cache-Control "public, max-age=3600";
    }

    # WebSocket 实时长连接反代
    location /ws {
        proxy_pass http://maid-core:8000/ws;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_read_timeout 3600s;
    }
}
```

### 3.5 `docker-compose.yml`

```yaml
services:
  maid-web:
    build:
      context: ./frontend
    container_name: deepseek-maid-web
    ports:
      - "${MAID_PORT:-8080}:80"
    depends_on:
      maid-core:
        condition: service_healthy
    restart: unless-stopped
    networks:
      - maid-net

  maid-core:
    build:
      context: ./backend
      args:
        INSTALL_MEDIA_ML: ${INSTALL_MEDIA_ML:-false}
    container_name: deepseek-maid-core
    env_file:
      - .env
    environment:
      - TZ=${TZ:-Asia/Shanghai}
      - DATA_DIR=/app/data
      - CHARACTER_CARDS_DIR=/app/character_cards
      - ASSETS_DIR=/app/assets
      - MODELS_CACHE_DIR=/app/models_cache
      - HOST_PROC=/host/proc
      - HOST_SYS=/host/sys
      - HOST_ROOTFS=/host/rootfs
    extra_hosts:
      - "host.docker.internal:host-gateway"
    volumes:
      - ./data/db:/app/data/db
      - ./data/character_cards:/app/character_cards
      - ./data/assets:/app/assets
      - ./data/models_cache:/app/models_cache
      # Linux 宿主机只读硬件探针（Windows Docker Desktop 下可保留，代码自动回退容器视图）
      - /proc:/host/proc:ro
      - /sys:/host/sys:ro
    restart: unless-stopped
    networks:
      - maid-net

  docker-socket-proxy:
    image: tecnativa/docker-socket-proxy:latest
    container_name: deepseek-maid-docker-proxy
    profiles: ["harness-docker"]
    environment:
      - CONTAINERS=1
      - INFO=1
      - POST=0
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    restart: unless-stopped
    networks:
      - maid-net

networks:
  maid-net:
    driver: bridge
```
