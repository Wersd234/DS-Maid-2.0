# 04 · 前端架构：3D VRM / Live2D 双引擎、智能节能与总控台 UI 规格

> 对应目录：`frontend/src/`。所有状态事件必须严格匹配 `docs/03_API_AND_WS_CONTRACT.md`。

---

## 1. 统一渲染器抽象接口（`src/engine/IAvatarRenderer.ts`）

为了做到 **3D VRM 与 Live2D 一键无缝切换** 且 **切换时零显存泄漏**，两种引擎必须严格实现同一接口：

```ts
export type RenderMode = 'vrm' | 'live2d' | 'minimal';
export type MoodType = 'normal' | 'happy' | 'thinking' | 'worried' | 'pout' | 'sleepy';
export type ActionType = 'none' | 'bow' | 'wave' | 'note' | 'remind' | 'sit';
export type IdleTarget = 'window' | 'table' | 'cabinet' | 'bed' | null;

export interface AvatarBindingConfig {
  mood_map: Record<MoodType, { vrm_blendshape: string; live2d_expression: string }>;
  action_map: Record<ActionType, { vrm_animation: string; live2d_motion_group: string }>;
}

export interface IAvatarRenderer {
  readonly mode: 'vrm' | 'live2d';

  /** 初始化渲染画布并加载模型与房间/背景 */
  mount(container: HTMLElement, options: {
    modelUrl: string | null;
    roomOrBgUrl: string | null;
    targetFps: number;
    avatarBinding: AvatarBindingConfig;
  }): Promise<void>;

  /** 动态热更新目标帧率（例如 30fps / 60fps） */
  setTargetFps(fps: number): void;

  /** 应用来自后端的统一语义状态 */
  applyState(state: {
    mood?: MoodType;
    action?: ActionType;
    speaking?: boolean;
    idleTarget?: IdleTarget;
  }): void;

  /** 实时输入 0.0~1.0 的音频振幅以驱动口型同步 */
  setLipSyncLevel(level: number): void;

  /** 【节能核心】真正停止 requestAnimationFrame 循环与物理更新，并返回最后一帧截图 DataURL */
  pauseForEco(): string | null;

  /** 【节能核心】恢复渲染循环 */
  resumeFromEco(): void;

  /** 响应容器尺寸变化 */
  resize(width: number, height: number): void;

  /** 【硬要求】彻底释放 WebGL Context、Geometry、Texture、Material 及事件监听 */
  dispose(): void;
}
```

### `StageCanvas.tsx` 切换生命周期硬约束
当 `renderMode` 从 `'vrm'` 变为 `'live2d'`（或变为 `'minimal'` 纯对话模式）时：
1. 调用当前 `rendererRef.current?.dispose()` 并置 `null`；清空容器 DOM 子节点。
2. 若新模式为 `'minimal'`，不加载任何 WebGL 引擎，仅展示静态航海风背景图与对话 UI。
3. 若新模式为 `'vrm'` 或 `'live2d'`，通过 **Dynamic Import**（`await import('../engine/vrm/VrmRoomRenderer')` 或 `Live2dRenderer`）按需加载对应模块并 `mount()`。
4. 整个过程不重置 `useChatStore` 和 WebSocket 连接，聊天记录与当前语音播放零中断。

---

## 2. 3D VRM 小屋引擎规格（`src/engine/vrm/`）

### 2.1 `VrmRoomRenderer.ts`
- **加载器**：使用 `GLTFLoader` 注册 `VRMLoaderPlugin`（`@pixiv/three-vrm`）加载用户放在 `./data/assets/vrm/` 的 VRM 1.0 模型（如 `/assets-static/vrm/deepseek_maid.vrm`）。
- **相机与视角**：采用与概念图一致的**等距微缩倾斜视角**（低 FOV `PerspectiveCamera` 如 `fov=32`，配合有限范围的 `OrbitControls`——允许用户轻微旋转/缩放查看小屋，限制仰角不穿地板）。
- **帧率限速（Frame Throttling）**：在 `requestAnimationFrame` 中通过 `delta >= 1000 / targetFps` 控制实际渲染频率（默认 `30fps` 平衡画质与功耗），并将限速后的 `dt`（上限夹紧到 `0.05s`，防止切回页面时物理炸飞）传给 `vrm.update(dt)`。
- **彻底销毁 `dispose()`**：遍历 `scene.traverse` 释放全部 `geometry.dispose()`、`material.dispose()`、所有 `Texture.dispose()`，调用 `VRMUtils.deepDispose(vrm.scene)`，最后 `renderer.dispose()` + `renderer.forceContextLoss()` + 移除 Canvas DOM。

### 2.2 `RoomSceneBuilder.ts`（零外部模型即可开箱的精细化程序化航海小屋 + 可选 `.glb` 升级）

> **现状说明**：用户当前已备好 VRM 1.0 鲸鱼娘模型，**暂无外部 3D 房间 `.glb` 模型**。因此程序化构建的航海风微缩小屋是 **3D 模式的一等公民（默认主场景）**，必须做到高还原、温馨耐看、零穿模，绝不可敷衍成灰白方块；同时保留未来放进 `.glb` 自动热替换的扩展口。

#### A. 比例、坐标系与色板标准（1 unit = 1 meter，严密匹配 VRM 1.0 真人比例 ~1.55m）
- **底座与地板**：`4.2m × 4.2m` 等距切角厚底板（上表面 `y = 0`），厚度 `0.18m`；地板采用程序化 `CanvasTexture` 绘制温暖橡木拼接木板（`#b97a4b` / `#9c6238`）。
- **L 型等距剖面双墙**（位于左后 `x = -2.1` 与右后 `z = -2.1`，高 `2.8m`，厚 `0.14m`，外侧边缘包乳白切面边框 `#efe8df`）：
  - 下半墙裙（`y: 0 ~ 0.95m`）：乳白色竖条纹护墙板（`#f2e9dc`）+ 暖木腰线压条（`#8c5a36`）。
  - 上半主墙（`y: 0.95 ~ 2.8m`）：深海靛蓝（`#1a2f5a`）+ 复古暖金描边装饰框（`#d4af6a`）。
- **圆形罗盘星芒地毯**（置于中心偏前 `x = 0.2, y = 0.006, z = 0.3`，半径 `1.22m`）：程序化 `CanvasTexture` 绘制深蓝绒面（`#162a52`）+ 金色指南针星芒与星点花纹（`#d4af6a`）。

#### B. 7 件概念图标志性家具与精确坐标（防遮挡、防穿模）
| 家具物件 | 推荐世界坐标 `(x, y, z)` | 造型与材质要点 | 交互彩蛋（Raycast） |
| :--- | :--- | :--- | :--- |
| **1. 圆形黄铜舷窗** | `(-2.02, 1.75, -0.35)`（左墙） | `TorusGeometry` 黄铜环框（`#c89b4b`, `metalness: 0.7`）+ 8 颗螺栓铆钉 + 内部动态海面/星空圆盘 + 白天斜射半透明丁达尔光束锥（`AdditiveBlending`） | `porthole`：气泡播报当前时间/海面氛围 |
| **2. 鲸鱼星图挂画** | `(0.75, 1.85, -2.02)`（后墙） | 暖木边框 + 深蓝底金色线条绘制的星座鲸鱼 `CanvasTexture` + 双挂绳细节 | `constellation`：快捷打开服务器状态概览 |
| **3. 复古木边柜 + 书本 + 青花茶具** | `(0.75, 0, -1.68)`（后墙） | 胡桃木柜体（`#6b4226`，宽 `1.65m` 高 `0.78m` 深 `0.48m`）+ 金色门框与铜拉手；柜顶摆放 5 本蓝/米色精装书、白蕾丝垫布、青花瓷茶壶与展示瓷盘 | `bookshelf`：快捷打开「长期记忆库」面板 |
| **4. 波浪床头小床 + 鲸鱼抱枕** | `(-1.32, 0, 0.62)`（左前角） | 木质波浪形床头 + 乳白荷叶边床裙 + 深蓝金纹床尾被；枕头上放置 Q 版深蓝胖鲸鱼抱枕（球体+尾鳍+小水花） | `whale_plush`：点击弹跳晃动并触发吐槽彩蛋 |
| **5. 床头柜 + 暖光台灯** | `(-1.62, 0, -1.42)`（左后角） | 小木床头柜 + 褶皱奶油黄灯罩（`emissive: #ffcf70`）+ 绑定 `PointLight` | `bedside_lamp`：支持手动点击开/关台灯 |
| **6. 圆木茶桌 + 青花茶具 + 双软凳** | `(0.28, 0, 0.35)`（地毯中央） | 圆木桌（半径 `0.42m`, 高 `0.56m`）摆青花鲸鱼茶壶和双茶杯；两侧各放一只奶油色簇绒圆凳（座高 `0.38m`） | `tea_pot`：点击冒出轻量热气粒子 |
| **7. 人物活动留白区** | 中心 `(-0.22, 0, -0.22)` 附近 | 留出约 `1.4m × 1.4m` 无障碍动线区，保证鲸鱼娘正面朝镜头（约 `45°` 等距方向）时全身无遮挡、构图最佳 | — |

#### C. 5 个标准交互锚点（`ROOM_ANCHORS` 常量）与防穿模移动
```ts
export const ROOM_ANCHORS = {
  center:  { pos: [-0.22, 0, -0.22], lookAt: [1.8, 1.25, 1.8],  posture: 'stand' },
  window:  { pos: [-1.25, 0, -0.35], lookAt: [-2.1, 1.65, -0.35], posture: 'stand' },
  table:   { pos: [-0.28, 0,  0.35], lookAt: [0.28, 0.72, 0.35],  posture: 'sit'   }, // 靠近左圆凳
  cabinet: { pos: [ 0.75, 0, -1.02], lookAt: [0.75, 1.05, -1.68], posture: 'stand' },
  bed:     { pos: [-0.58, 0,  0.62], lookAt: [0.8, 1.0, 0.8],    posture: 'sit'   },
} as const;
```
- 角色在不同锚点间移动时，统一先平滑经过 `center` 枢纽点（两段式折线/贝塞尔过渡），即可在零复杂 NavMesh 开销下**100% 避免穿过茶桌、床铺或边柜**！
- **所有 `CanvasTexture`（木地板、星芒地毯、鲸鱼星图、舷窗海面/星空）必须在 `dispose()` 时显式回收**。

#### D. 未来外置 `.glb` 房间热替换接口
- 若用户在设置页选择了 `./data/assets/vrm/` 下的自定义 `.glb` 房间文件（`active_room_glb != null`），`RoomSceneBuilder` 自动切换为 `GLTFLoader` 加载该 `.glb`，并优先读取模型内名为 `anchor_center / anchor_window / anchor_table / anchor_cabinet / anchor_bed` 的 Empty 节点坐标（未命名则回退到 `ROOM_ANCHORS`）；加载失败时自动无缝回退到上述程序化航海小屋。

### 2.3 `DayNightLighting.ts`（昼夜氛围联动）
每分钟根据浏览器本地时间平滑更新场景光照（节能休眠时停止更新）：
- **清晨 / 白天（06:00–17:00）**：舷窗射入明亮天蓝海面主光 + 柔和环境光，台灯关闭。
- **黄昏（17:00–19:30）**：舷窗切为暖橘夕阳斜射光。
- **夜晚（19:30–06:00）**：窗外切换深蓝星空月光，**自动点亮床头台灯暖黄点光源（`PointLight`）**。

### 2.4 `VrmAnimator.ts`（活人感驱动）
- **自然眨眼**：每 `2.5s ~ 6s` 随机触发平滑 `blink` 曲线（150ms 闭眼 + 150ms 睁眼）。
- **鼠标轻微视线追踪**：监听鼠标在画布内的归一化坐标，平滑插值更新 `vrm.lookAt.target`（角度限制在自然范围内）。
- **情绪平滑混合**：接收 `mood`，按 `avatarBinding.mood_map` 映射到 VRM Expression（`happy/sad/angry/relaxed/neutral`），使用 300ms 线性插值过渡，避免表情突兀切换。
- **口型同步**：接收 `audioPlayer.ts` 通过 `Web Audio API AnalyserNode` 实时计算的归一化音量（`0~1`），动态驱动 `aa`（为主）及少量 `ih/ou` 嘴型权重；静音时归零。
- **动作与闲逛（Idle AI 执行）**：
  - 若挂载目录有对应 `.vrma` 动画文件，使用 `@pixiv/three-vrm-animation` 播放并支持 `crossFadeTo` 平滑过渡；
  - 若某动作暂无 `.vrma` 文件，提供**程序化微动作兜底**（如呼吸胸腔起伏、`bow` 轻弯腰鞠躬、`wave` 右手挥动、向 `idleTarget` 坐标平滑旋转移动），确保即使没有额外动作包也能生动活泼。

---

## 3. Live2D 渲染引擎与零冲突动态背景规格（`src/engine/live2d/`）

Live2D 模式在**业务与行为逻辑上与 3D 模式保持 100% 一致**（共享同一套后端 `IdleAI`、`mood`、`action`、`lipSyncLevel`、`idleTarget`、昼夜氛围、交互彩蛋与四重节能状态机），仅将“3D 建模房间”替换为**独立物理隔离的动态 2D 背景层**，从架构根源避免与 Live2D 模型发生渲染或交互冲突。

### 3.1 防冲突核心架构：DOM 双层物理隔离（严禁混入同一 Pixi Stage）

> **硬性工程约束**：**禁止**将复杂的动态背景滤镜（水面波纹 Shader、模糊 Filter、全屏粒子或 `<video>` 纹理）直接塞进与 `pixi-live2d-display` 相同的 `PIXI.Application` 舞台中！Cubism Core 内部大量依赖 WebGL 蒙版（Clipping Mask）与自定义着色状态，混放极易导致 Live2D 出现黑边、五官/发丝蒙版错乱、闪烁或高 GPU 占用。

必须采用严格的 **DOM 分层物理隔离架构**：

```text
StageCanvas (position: relative, overflow: hidden)
├── [Layer 1: z-index: 1]  DynamicBackgroundLayer（底层动态背景容器，pointer-events: none）
│   ├── 背景媒体层：静态昼夜图 (<img> + CSS 平滑机位/调色) 或 硬件解码循环视频 (<video autoplay loop muted playsinline>)
│   ├── 轻量动态氛围层 (<canvas> 2D Context，非 WebGL)：舷窗微光、丁达尔光束呼吸、台灯暖光脉冲、慢速星尘/可选雨滴
│   └── 景深暗角保护层（CSS Radial Gradient）：在人物活动区背后施加极柔和的景深暗角，确保背景不抢戏
├── [Layer 2: z-index: 5]  家具彩蛋热区层（可选，仅在舷窗/鲸鱼抱枕/台灯区域响应点击，位于人物下方）
└── [Layer 3: z-index: 10] Live2D 透明画布（PIXI.Application, backgroundAlpha: 0, antialias: true）
    └── 仅承载 DeepSeek 鲸鱼娘 Live2D 模型（.model3.json），拥有最高视觉层级与点击交互优先权
```

**五重防冲突保障**：
1. **WebGL 状态零污染**：底层背景只使用原生 DOM/CSS、硬件解码 `<video>` 和轻量 **2D Canvas**，不创建第二个 WebGL 上下文，绝不干扰上层 Live2D 的 WebGL 蒙版与混合模式。
2. **构图与视差防穿帮**：
   - 背景图默认放大 `scale(1.06)` 留出安全出血边，鼠标视差偏移严格限幅在 **±8px**（慢速阻尼过渡），边缘绝不露白；
   - Live2D 模型固定位于前景安全区（默认水平居中或微偏中下），人物不随背景剧烈位移，避免出现“人物飘在家具上穿模”的违和感。
3. **交互事件零打架**：底层动态背景默认 `pointer-events: none`；点击到 Live2D 人物区域（HitArea）永远优先触发摸头/互动/对话；只有点中未被人物遮挡的背景家具热区（如鲸鱼抱枕、台灯）才触发环境彩蛋气泡。
4. **视觉重心不抢戏**：动态背景的动效严格采用**低频、柔和、低对比度**原则（缓慢呼吸光效与微弱海面反光），绝不叠加高饱和高频闪烁特效。
5. **节能模式全层同步冻结**：进入 `eco_sleep` 时，底层 `<video>` 调用 `pause()`、2D 特效 Canvas 停止 `requestAnimationFrame`、CSS 动画切换 `animation-play-state: paused`，同时上层 Live2D 调用 `app.ticker.stop()`，全链路归零至 **0 FPS**。

### 3.2 动态背景双素材模式（`DynamicBackgroundLayer.tsx` + `bgEffectsCanvas.ts`）

支持用户在设置页按手头素材自由选择，开箱即用：
1. **模式 A：`image_fx`（静态概念图 + 轻量 2D 动态合成，默认启用）**
   - 直接复用航海小屋概念图（`live2d_bg_day`），可选配置夜景图（`live2d_bg_night`）；若只提供单张日景图，夜晚时段自动通过 CSS 滤镜（微降亮度 + 深蓝夜色调 + 台灯暖光径向光晕）平滑过渡到夜景。
   - `bgEffectsCanvas.ts`（2D Context，限速 20fps，极低 CPU 占用）叠加克制动态氛围：白天呈现舷窗柔光束缓慢呼吸与微量浮尘；黄昏切换暖橘斜光；夜晚呈现窗外星点微闪与床头台灯温暖呼吸光晕。
2. **模式 B：`video`（无缝循环动态视频背景）**
   - 支持用户放入 AI 生成的无缝循环动态小屋视频（`.webm` / `.mp4`，区分 `live2d_bg_video_day` 与 `live2d_bg_video_night`）。
   - 使用双 `<video>` 交叉淡入（Opacity 1.5s transition）实现昼夜平滑切换，浏览器硬件解码，几乎不占用 JS 线程与 WebGL 算力；视频加载失败时自动无缝回退到 `image_fx` 模式。

### 3.3 与 3D 完全对齐的行为逻辑映射（`Live2dRenderer.ts`）

后端无需知道前端当前是 3D 还是 Live2D，所有语义事件在 Live2D 侧均有等价响应：

| 统一语义事件 | 3D 模式行为 | Live2D + 动态背景等价行为 |
| :--- | :--- | :--- |
| `mood` | VRM BlendShape 平滑混合 | `model.expression(mood_map[mood].live2d_expression)` |
| `action` | 播放 `.vrma` / 程序化动作 | `model.motion(action_map[action].live2d_motion_group)` |
| `lipSyncLevel` | 驱动 `aa/ih/ou` 嘴型权重 | 实时写入 Cubism 参数 `ParamMouthOpenY`（平滑滤波） |
| `idleTarget`（闲暇巡游） | 3D 角色走去舷窗/圆桌/边柜/床边 | **2D 虚拟场景机位调度**：背景平滑微移并轻度变焦（如 `window` 微微聚焦舷窗方向、`table` 居中茶桌构图、`bed` 调暗暖灯），同时 Live2D 角色平滑微移至前景对应侧位并触发对应待机动作 |
| 鼠标跟随 | `vrm.lookAt.target` 视线追踪 | 调用 `model.focus(x, y)` 眼球与头部柔和跟随 |
| 昼夜变化 | 3D 平行光 + 台灯点光源切换 | 动态背景日/黄昏/夜滤镜或日/夜视频交叉淡入 + 台灯暖光呼吸 |
| `pauseForEco()` | 停止 Three.js `rAF` 渲染循环 | 停止 Pixi `app.ticker` + 暂停底层 `<video>` 与 2D 特效 Canvas + 暂停 CSS 动效 |
| `dispose()` | 释放 Three.js 几何体/纹理/Context | `model.destroy()` + `app.destroy(true, { children: true, texture: true, baseTexture: true })` + 清空背景定时器与 `<video>` src |

### 3.4 VTube Studio（VTS）配布模型深度适配与合规要求

针对「神宫凉子 / 霓虹猫_NeonNeko」配布的《DeepSeek-chan（大肥鱼）》免费 Live2D 模型（面向 VTube Studio 制作），前端与后端加载逻辑必须满足以下专项适配：

1. **原文件夹结构零破坏原则**：
   - 解压后的模型文件夹必须原样放入 `./data/assets/live2d/<模型文件夹名>/`，**严禁重命名、移动或删除内部任何文件**（包括 `.model3.json`、`.moc3`、`textures/`、`.physics3.json`、`.exp3.json`、`.vtube.json`）。
   - 后端 `/api/assets/list` 递归扫描 `./data/assets/live2d/` 下的 `*.model3.json` 并返回其相对路径给前端加载；上传 `.zip` 时保留压缩包原始目录结构解压。
2. **Cubism 4/5 Core 与无 `.motion3.json` 兜底（关键防坑！）**：
   - 面向 VTube Studio 制作的模型通常具备完整物理（`.physics3.json`）与表情（`.exp3.json`），但**往往不自带 `.motion3.json` 动画文件**（因为 VTS 平时靠面部追踪参数驱动）。
   - 因此 `Live2dRenderer.ts` 必须实现 **Cubism Core 参数程序化直驱（Procedural Parameter Driver）**：
     - 始终由前端平滑曲线驱动基础活人感参数：`ParamBreath`（正弦呼吸）、`ParamEyeLOpen` / `ParamEyeROpen`（每 2.5~6s 自然随机眨眼）、`ParamEyeBallX` / `ParamEyeBallY`（鼠标轻微视线跟随）、`ParamAngleX/Y/Z` 与 `ParamBodyAngleX/Z`（缓慢微摆与说话时轻点头）。
     - 收到 `action: "bow"` 时，若模型无 `Greet` 动作组，则通过插值驱动 `ParamAngleY` / `ParamBodyAngleY` 做出柔和优雅的轻鞠躬；收到 `action: "remind"` 时轻摇头部并切换关切表情。
     - 自动读取 `.model3.json` 中的 `FileReferences.Expressions`（若存在 `.vtube.json` 亦可读取其中的热键表情列表），在总控设置页允许用户可视化将每个 `mood` 绑定到具体 `.exp3.json`，且支持调整缩放与 X/Y 站位偏移（符合使用须知允许的“软件内显示/追踪/表情/物理参数调整”）。
3. **合规与作者署名展示**：
   - 在总控设置中心新增底部「关于与模型署名」卡片，从当前人设卡的 `meta.credits` 自动读取并展示完整版权信息（Live2D 原画及拆分：神宫凉子；Live2D 建模：霓虹猫_NeonNeko；模型来源：神宫凉子免费配布模型；3D 原角色：上善无形；二创：ZipZipPipe），同时明确提示严禁二次分发模型文件。

---

## 4. 智能节能控制器规格（`src/engine/EcoController.ts`）

`EcoController` 是独立于渲染引擎的纯 TypeScript 状态机，监听 **4 类信号源**，统一输出 `ecoState: 'active' | 'eco_sleep'`：

```mermaid
stateDiagram-v2
    [*] --> Active
    Active --> EcoSleep: 切页/最小化超过 eco_hidden_delay_sec
    Active --> EcoSleep: 键鼠无操作超过 eco_idle_timeout_min (且当前未对话/未播音)
    Active --> EcoSleep: 收到后端 presence.update(away)
    Active --> EcoSleep: 用户点击顶部“立即节能”

    EcoSleep --> Active: 页面重新可见 + 用户操作
    EcoSleep --> Active: 收到后端 presence.update(present)
    EcoSleep --> Active: 收到后端 audio.play / chat.delta (唤醒词或主动发声)
    EcoSleep --> Active: 用户点击休眠遮罩任意处唤醒
```

**关键实现细节**：
1. 进入 `eco_sleep` 时：
   - 调用 `renderer.pauseForEco()` 拿到最后一帧静态截图（若页面当时处于后台拿不到截图则回退使用概念图静态壁纸）；
   - 显示优雅的半透明深蓝磨砂休眠层：“深海节能小憩中 · 渲染已暂停（GPU 0%）· 点击或喊一声「大肥鱼」唤醒”；
   - 通过 `wsClient.send('client.eco_state', { eco_mode: 'eco_sleep', reason })` 通知后端停止 Idle AI 状态计算。
2. 播放 TTS 语音或流式回答期间**锁定防休眠**，绝不在管家正说话时突然冻住画面。
3. 退出 `eco_sleep` 回到 `active` 时：隐藏静态遮罩 -> 调用 `renderer.resumeFromEco()` -> 发送 `client.eco_state(active)`。

---

## 5. 前端 UI 组件与总控设置中心规格（`src/components/`）

### 5.1 主画面布局（极简沉浸）
- **全屏画布（100vw × 100vh）**：承载 `StageCanvas`（3D 小屋 / Live2D / 节能静态层）。
- **顶部悬浮状态栏（`TopStatusBar.tsx`）**：
  - 左侧胶囊：LLM 连接灯、萤石音视频状态灯、服务器 CPU/GPU 温度微徽章（点击弹出详细硬件监控小卡片）。
  - 右侧快捷按钮：`3D / Live2D / 极简` 模式切换器、一键节能按钮、一键隐私暂停摄像头按钮、勿扰开关、⚙️ 总控设置入口。
- **角色浮动对话气泡（`SpeechBubble.tsx`）**：
  - 位于角色中上方安全区，深蓝磨砂玻璃 + 金色细边框；流式展示回复正文，上方附带正在执行的工具进度胶囊（如 `🔧 正在翻看 Nextcloud 日程...`）。
- **底部悬浮对话栏（`ChatInputBar.tsx`）**：
  - 快捷指令芯片条（`今日日程`、`服务器体检`、`勿扰 2 小时`）+ 输入框 + 发送键 + TTS 静音/打断键 + 展开完整历史抽屉按钮。
- **L3 危险工具审批弹窗（`ToolConfirmModal.tsx`）**：
  - 收到 `tool.confirm_request` 时弹出，展示操作摘要、参数详情与 120 秒倒计时，提供「批准执行」与「取消」按钮。

### 5.2 总控设置中心（`SettingsModal.tsx`，6 个标签页）
全部通过 `GET /api/settings` / `PUT /api/settings/{section}` 与 `/api/plugins` / `/api/persona` / `/api/memories` 读写：
1. **显示与节能（`DisplayEcoTab`）**：切换 `VRM / Live2D / 极简`、选择或上传 `.vrm`/`.glb`/Live2D 模型、调节 `30/60fps`、配置切页/无操作/萤石离座节能超时。
2. **角色人设卡（`PersonaTab`）**：选择人设卡、快捷修改称呼（如“主人”）、提供 YAML 源码编辑器 + 语法校验保存热重载。
3. **大模型（`LlmTab`）**：Base URL、API Key（脱敏显示，留空不覆盖）、对话模型、VLM 模型、Temperature +「测试连接」按钮。
4. **萤石与音视频（`MediaEzvizTab`）**：开关萤石 RTSP、填写 IP/端口/验证码/码流路径 +「测试拉流」；配置唤醒词列表、TTS 开关/引擎/音色试听、视觉采样间隔、久坐提醒与隐私勿扰时段。
5. **插件与 MCP（`PluginsMcpTab`）**：卡片列表管理 `Harness`、`Nextcloud`、`Discord` 与新增外部 `MCP Server`；每张卡片带开关、表单、工具风险级（L1/L2/L3）下拉覆盖、「测试连通」按钮，以及底部可展开的「最近工具调用日志表」。
6. **长期记忆（`MemoryTab`）**：记忆条目表格，支持搜索、新增、切换启用状态与删除。
