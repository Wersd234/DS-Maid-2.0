# DeepSeek 鲸鱼娘 · 3D/Live2D AI 女仆管家 —— 工程实现总览（Local AI 编码交付包）

> [!NOTE]
> 为了让你的**本地 AI 编程模型**能够高质量、低幻觉、不爆上下文地一步步写出完整代码，我已将整套工程规格拆分为 **6 份职责单一的模块化 Markdown 文档** 放在工作区 `./docs/` 下，配合已生成的可机读角色人设卡，直接复制到你的项目仓库根目录即可开工。
>
> **技术栈锁定**：**后台语言统一使用 Python（Python 3.12 + FastAPI + asyncio）**；前端使用 React 18 + TypeScript + Three.js (`@pixiv/three-vrm`) / PixiJS v7 (`pixi-live2d-display`)；部署统一使用 **Docker Compose**。

---

## 1. 工程交付文档包清单

| 序号 | 文件路径 | 核心内容 | 给本地 AI 的定位 |
| :--- | :--- | :--- | :--- |
| **00** | [00_AGENTS_GUIDE.md](./docs/00_AGENTS_GUIDE.md) | 技术栈硬约束（后台锁定 Python 3.12）、10 条工程红线（安全护栏、萤石禁 ONVIF、零落盘、显存释放、真 0fps 节能）与前后端代码规范 | 每次开工的“系统纪律” |
| **01** | [01_REPO_AND_DOCKER.md](./docs/01_REPO_AND_DOCKER.md) | 完整 Monorepo 目录树、Python/NPM 依赖基线、`Dockerfile`、`nginx.conf`、`docker-compose.yml`、`.env.example` | 仓库脚手架与 Docker 部署基准 |
| **02** | [02_BACKEND_SPEC.md](./docs/02_BACKEND_SPEC.md) | Python 3.12 + FastAPI 后端架构、SQLite 6 张表完整 DDL、Fernet 凭据加密脱敏、人设卡热加载、`StreamTagBuffer`、OpenAI Tool 循环 + L1/L2/L3 审批、Harness/Nextcloud/Discord/MCP 插件、萤石 RTSP + 海康 8000 端口 SDK | Python 后端精确实现规范 |
| **03** | [03_API_AND_WS_CONTRACT.md](./docs/03_API_AND_WS_CONTRACT.md) | 全部 REST API 请求/响应 JSON 样例与 WebSocket 双向 19 个标准事件帧协议 | 前后端零歧义接口契约 |
| **04** | [04_FRONTEND_3D_L2D_ECO.md](./docs/04_FRONTEND_3D_L2D_ECO.md) | `IAvatarRenderer` 统一双引擎接口、Three.js 程序化航海小屋 + VRM 1.0、零冲突 Live2D 动态背景、`EcoController` 四重节能状态机、6 标签总控设置中心 | 前端精确实现规范 |
| **05** | [05_IMPLEMENTATION_TASKS.md](./docs/05_IMPLEMENTATION_TASKS.md) | **T01 ~ T16 原子开发任务单**（每项含前置依赖、必读文件、精确改动路径与验收命令） | 逐条派发给本地 AI 的施工单 |
| **SDK** | [CAMERA_SDK_GUIDE.md](./CAMERA_SDK_GUIDE.md) | 萤石 `CS-C6CN-3B2WFR` 实测硬件参数、海康 8000 端口结构体与 PTZ/喊话调用速查表（已脱敏为 `.env` 占位符并补全 Docker/Win64 适配） | 摄像头音视频/云台/喊话唯一权威规范 |
| **Card** | [deepseek_maid.yaml](./data/character_cards/deepseek_maid.yaml) | 可由后端直接热加载的 YAML 角色人设卡（含分端风格、情绪映射、完整版权署名、零延迟唤醒词） | 默认角色配置资产 |

---

## 2. 专为本地 AI 设计的“防幻觉 & 防爆上下文”机制

本地模型在写中大型全栈项目时，最容易出现三个问题：**接口字段前后不一致、把功能揉进一个巨型文件、忽略安全/性能边界**。这套文档专门做了针对性防护：

1. **按需按任务投喂**：[05_IMPLEMENTATION_TASKS.md](./docs/05_IMPLEMENTATION_TASKS.md) 将整个项目拆成 **16 个小而稳的原子任务（T01~T16）**，每个任务明确写出“只需读哪 1~2 份文档”，哪怕本地模型上下文只有 32K 也能精准执行不遗忘。
2. **硬契约先行**：[03_API_AND_WS_CONTRACT.md](./docs/03_API_AND_WS_CONTRACT.md) 锁定了前后端每一个字段名和事件 `type`，避免后端写 `ecoMode`、前端读 `eco_mode` 这类低级联调 Bug。
3. **关键易错点显式锁死**：
   - 锁定 `pixi.js` 使用 `v7`（避免本地 AI 默认装 `v8` 导致 `pixi-live2d-display` 崩溃）；
   - 显式给出 `StreamTagBuffer` 防止流式输出截断 `[mood:happy]` 导致朗读出错；
   - 显式要求 `VrmRoomRenderer` 与 `Live2dRenderer` 切换时调用 `dispose()` + `forceContextLoss()` 防显存泄漏；
   - 显式要求节能模式停掉 `requestAnimationFrame` 并上报 `client.eco_state`，后端 `IdleAI` 同步停止推送；
   - 显式禁止向 LLM 暴露任意 Shell 执行，凭据强制 Fernet 加密脱敏，摄像头帧零落盘。

---

## 3. 如何使用这套文档驱动你的本地 AI（3 步上手）

### 第 1 步：把交付文件放进你的本地项目目录
把以下目录与文件拷入你新建的 `deepseek-maid/` 目录中，并将你准备好的 `.vrm` 模型放进指定位置：

```text
deepseek-maid/
├── docs/                              # 复制 ./docs/ 整个目录
└── data/
    ├── character_cards/
    │   └── deepseek_maid.yaml         # 复制 ./data/character_cards/deepseek_maid.yaml
    └── assets/
        ├── vrm/
        │   └── deepseek_maid.vrm      # 放入你已经准备好的 VRM 1.0 模型
        └── live2d/
            └── room_concept.png       # 放入你的航海小屋概念图（用作 Live2D 背景与节能壁纸）
```

### 第 2 步：按 T01 -> T16 顺序，每次只派发 1 个任务
直接复制 [05_IMPLEMENTATION_TASKS.md](./docs/05_IMPLEMENTATION_TASKS.md) 顶部的标准提示词模板发给你的本地 AI，例如第一条：

> 请先阅读 `docs/00_AGENTS_GUIDE.md` 和 `docs/05_IMPLEMENTATION_TASKS.md` 中的任务【T01】，并只阅读该任务“必读文档”列出的规格文件。请严格按照接口契约与工程红线完成所有目标文件，不要跳过类型校验或擅自改动协议字段名。完成后请执行该任务的“验收命令”，向我汇报改动文件清单与验证结果。

### 第 3 步：每跑完 1 个任务立即验收 + Git Commit
- **做完 T01~T07（Phase 1）**：你就能通过 `docker compose up --build` 打开 `http://localhost:8080`，看到你的 **VRM 鲸鱼娘站在航海小屋里**，能对话、能查服务器内存/温度、且切页或点节能按钮立刻停渲到 0 FPS。
- **做完 T08~T11（Phase 2）**：解锁完整 6 标签网页总控台、Live2D 一键切换、Nextcloud 日历/网盘和 Discord Bot 远程互动。
- **做完 T12~T16（Phase 3~4）**：接入萤石摄像头局域网 RTSP 唤醒说话、口型同步、离座自动节能和主动关怀系统。
