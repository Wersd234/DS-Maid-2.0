# 00 · 本地 AI 编码总纲与工程红线（AGENTS GUIDE）

> **致执行本工程的 AI 编码助手**：
> 本目录（`docs/`）是 **DeepSeek 鲸鱼娘 · 3D/Live2D AI 女仆管家** 项目的唯一权威工程规格（Single Source of Truth）。
> 请严格按照本文件红线与 `05_IMPLEMENTATION_TASKS.md` 中的任务顺序分步实现，**禁止擅自偏离接口契约、跳过类型校验或引入未约定的重型框架**。
>
> **【技术栈硬约束】**
> - **后台语言（`backend/`）**：**必须使用 Python（Python 3.12 + FastAPI + asyncio）**，严禁使用 Node.js、Go、Rust 或 Java 等其他语言编写后台服务、插件或媒体管线。
> - **前端语言（`frontend/`）**：使用 React 18 + TypeScript 5 + Vite + Three.js (`@pixiv/three-vrm`) / PixiJS v7 (`pixi-live2d-display`)。
> - **部署方式**：Docker + Docker Compose 容器化部署。

---

## 1. 文档阅读索引（按需加载，节约上下文）

在执行某个任务前，只需阅读本文件 + 该任务声明的对应规格文件：

| 文件 | 核心内容 | 何时必读 |
| :--- | :--- | :--- |
| `docs/00_AGENTS_GUIDE.md` | 全局架构纪律、技术栈硬约束、安全红线、编码标准 | **每次开工必读** |
| `docs/01_REPO_AND_DOCKER.md` | 目录树、依赖版本、Dockerfile、Nginx、Compose、`.env` | 初始化项目、修改依赖或部署配置时 |
| `docs/02_BACKEND_SPEC.md` | Python 后台架构、FastAPI、SQLite DDL、加密、人设卡、LLM/工具/MCP、萤石 RTSP | 开发后端任何模块时 |
| `docs/03_API_AND_WS_CONTRACT.md` | 全部 REST API 与 WebSocket 双向消息 JSON Schema | 前后端任何联调或新增接口时 |
| `docs/04_FRONTEND_3D_L2D_ECO.md` | React 状态、VRM 1.0 / Live2D 渲染接口、节能模式、总控设置中心 | 开发前端任何组件或渲染逻辑时 |
| `docs/05_IMPLEMENTATION_TASKS.md` | T01~T16 原子开发任务清单与逐项验收标准 | 规划和推进具体编码任务时 |
| `CAMERA_SDK_GUIDE.md` | 萤石 `CS-C6CN-3B2WFR` 实测硬件规范、海康 8000 端口 SDK 与 554 RTSP 避坑红线 | 开发任何摄像头音视频/云台/喊话功能时**必读** |
| `character_cards/deepseek_maid.yaml` | 默认角色人设卡配置 | 实现人设卡加载、标签解析、动作映射时 |

---

## 2. 不可违背的 10 条工程红线

1. **后台语言锁定 Python**：`backend/` 下所有服务、插件、Agent 编排、MCP 桥接与萤石音视频处理管线**必须统一使用 Python 3.12（FastAPI）实现**，不得擅自更换或混用其他后端语言。
2. **严格遵守接口契约**：前后端通信的字段名、事件类型（`type`）、HTTP 路由和错误格式必须与 `03_API_AND_WS_CONTRACT.md` **逐字一致**，禁止擅自改名或省略字段。
3. **绝对禁止无限制 Shell 执行**：服务器 Harness 插件只能通过 `psutil`、只读挂载的 `/host/proc` `/host/sys` `/host/rootfs`、`pynvml` 和只读 `docker-socket-proxy` 获取指标；**严禁向 LLM 暴露 `subprocess` / `os.system` / `eval` 等任意命令执行工具**。
4. **敏感凭据必须加密落盘**：Nextcloud 密码、Discord Bot Token、LLM API Key、萤石 RTSP 设备验证码写入 SQLite 前必须使用 `cryptography.fernet.Fernet` 加密；**REST API 返回设置给前端时必须脱敏（仅返回 `configured: true` 和掩码 `****1234`），且严禁打印到日志或提交至仓库**。
5. **摄像头画面零落盘原则**：萤石 RTSP 抽帧的图像数据只能作为内存字节（`bytes` / `numpy.ndarray`）流转给 L1 检测或本地 VLM，推理完成后立即释放，**严禁保存原始监控截图或视频到磁盘**。
6. **萤石摄像头硬规范（严禁 ONVIF/云 API）**：严格遵守 `CAMERA_SDK_GUIDE.md`——**严禁使用 `open.ys7.com` / `pyezviz` / ONVIF / HTTP ISAPI**；554 RTSP 上限为 15 FPS 且必须用后台线程持续丢帧覆盖最新 1 帧；8000 端口云台/语音推送必须通过异步队列封装海康 SDK（支持 Linux `.so` 或 Windows Bridge）。
7. **渲染引擎严格解耦、防冲突与显存释放**：后端只下发语义级状态（`mood` / `action` / `lip_sync` / `idle_target`），绝不耦合 Three.js 或 Live2D 细节；Live2D 动态背景必须与 Live2D 画布做 **DOM 双层物理隔离**（严禁将背景滤镜或视频混入同一个 PixiJS WebGL Stage 导致蒙版/渲染冲突）；前端在 3D / Live2D 切换时必须显式调用 `dispose()` 销毁旧 WebGL 上下文与纹理。
8. **节能模式必须真正归零渲染**：前端进入 `eco_sleep` 状态后必须真正停止 `requestAnimationFrame` 循环（而不是继续渲染透明遮罩），同时通知后端停止推送 Idle AI 动作帧。
9. **外置资产合规、不进镜像且保持原结构**：`.vrm`、`.glb`、`.vrma`、Live2D 模型包、海康 SDK 库、SQLite 数据库和本地 AI 权重全部通过 `./data` 目录挂载并在 `.gitignore` 严格忽略，**严禁将任何模型文件提交进 Git 仓库或打包进 Docker 镜像（遵守模型禁止二次分发协议）**；导入 Live2D 模型包时**必须完整保留原文件夹结构，严禁重命名或删除内部文件**；代码中不得硬编码绝对路径，且需在前端设置页清晰展示模型作者署名。
10. **单任务小步提交与自检**：每完成 `05_IMPLEMENTATION_TASKS.md` 中的一个任务，必须运行对应验收命令（`pytest` / `tsc --noEmit` / `vite build` / `docker compose build`）确保无报错后再进入下一个任务。

---

## 3. 代码风格与工程规范

### 3.1 后端（Python 3.12）
- 全面使用 **Type Hints** 与 **Pydantic v2**（`BaseModel`、`pydantic-settings`）。
- I/O 密集操作全部使用 `async / await`（`httpx.AsyncClient`、`aiosqlite`、FastAPI async endpoints）；CPU/阻塞调用（如 `psutil`、CalDAV 同步库、本地 STT/YOLO 推理）必须通过 `asyncio.to_thread(...)` 卸载到线程池，严禁阻塞 FastAPI 事件循环。
- 统一结构化日志（`logging` + 时间戳 + 模块名），错误捕获需带上下文并转化为前端可读的 JSON 错误结构 `{ "error": { "code": "...", "message": "..." } }`。

### 3.2 前端（React 18 + TypeScript 5）
- 开启 TypeScript `strict: true`，禁止随意使用 `any`（第三方无类型库需集中声明在 `src/types/`）。
- 3D（`three` + `@pixiv/three-vrm`）与 Live2D（`pixi.js` + `pixi-live2d-display`）必须通过 **Dynamic Import（`React.lazy` / `import()`）** 懒加载，保证首屏轻量且互不污染打包体积。
- UI 视觉统一遵循概念图主题：**深海靛蓝（`#0f1b33` / `#162747`）+ 复古暖金（`#d4af6a`）+ 乳白文字（`#f4efe6`）+ 磨砂玻璃浮层**。

### 3.3 优雅降级原则（Graceful Degradation）
- 若用户尚未配置 LLM API Key、Nextcloud、Discord 或萤石摄像头，系统**必须能正常启动并展示 3D/Live2D 界面与总控设置中心**，在对应卡片显示“未配置/未连接”，严禁因某个可选插件缺失配置而导致整个容器崩溃退出。
- 若 `./data/assets/vrm/` 下暂时未放入 `.vrm` 文件，3D 房间应正常渲染并显示引导提示弹窗，引导用户将 `.vrm` 文件放入挂载目录或在设置页上传。
