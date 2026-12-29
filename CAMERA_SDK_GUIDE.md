# EZVIZ CS-C6CN-3B2WFR 局域网开发指南（AI 助手必读规范）

本文档记录了当前项目使用的云台摄像头的**已验证硬件参数、局域网私有协议调用规范、Docker/跨平台对接策略与避坑清单**。在开发任何摄像头相关功能（RTSP 音视频采集、云台 PTZ 遥控、预置点、AI 视觉追踪、摄像头喇叭 TTS 喊话等）时，**必须严格遵守本指南**。

---

## 1. 严禁踩坑的硬性规则（DO NOT）

1. **严禁使用萤石云开放平台 HTTP API（`open.ys7.com` / `pyezviz`）**：该设备走云端存在严重跨国延迟（1~3 秒）和接口限流。本项目已打通**纯局域网直连（~40ms 延迟）**。
2. **严禁使用 ONVIF 或 HTTP/ISAPI**：实测端口 `80`、`8001`、`8899` 均关闭，设备不支持 ONVIF 和网页后台。
3. **不要试图突破 15 FPS**：该设备为 2018 年 H.264 老款硬件，固件物理上限为 **`1920x1080 @ 15.0 FPS`**，不要浪费时间调优帧率到 30/60 FPS。
4. **不要用 OpenCV + Tkinter/PIL 做实时遥控画面显示**：OpenCV FFmpeg 拉 RTSP + Python 逐帧转绘会引入 0.8~2 秒显示延迟。**仅面向人类观看的桌面预览，必须用海康 SDK 原生 `NET_DVR_RealPlay_V40` 绑定窗口 `HWND` 硬解直出**；仅在做 CV/AI 算法（YOLO/人脸追踪/音频采集等）需要像素或音轨数据时，才用后台丢帧线程拉 `554` RTSP 流。
5. **严禁提交明文密码或设备验证码到公网仓库**：摄像头 IP、账号、6 位设备验证码及本地 SDK 路径必须全部通过 `.env` 环境变量或本机加密数据库配置（本指南下方代码均已脱敏为占位符）。

---

## 2. 设备与运行环境实测信息

| 项目 | 已验证配置 |
| :--- | :--- |
| **设备型号** | 萤石 `CS-C6CN-3B2WFR`（2018/12 出厂，H.264 1080P 版） |
| **局域网 IP** | 通过 `.env` 配置 `EZVIZ_IP`（建议路由器按 MAC 绑定静态 IP） |
| **开放端口** | **`8000`**（海康私有二进制协议：PTZ 控制 / 预置点 / 预览 / 双向语音）、**`554`**（RTSP 音视频流）、`9010`（私有） |
| **登录凭据** | 账号：`admin`（`EZVIZ_USER`） / 密码：机身底部 6 位验证码（`EZVIZ_VERIFICATION_CODE`，加密存库）<br>*(注：若未来升级固件导致 `admin` 返回错误码 1，自动回退尝试账号 `EZ_LOCAL_USER` + 密码 `md5(验证码)[8:24]`)* |
| **起始通道号** | `1`（由 `NET_DVR_DEVICEINFO_V30` 偏移 `53` 字节读取） |
| **已验证 SDK** | 海康 `EN-HCNetSDKV6.1.11.40`（通过 `.env` 配置 `HIK_SDK_DIR`，挂载于 `./data/sdk/`，不打进镜像） |
| **实测性能** | Ping: `4~6ms`；8000 端口云台响应: **`~42ms`**；视频上限: **`1920x1080 @ 15 FPS`** |

---

## 3. Docker（Linux 容器）与 Windows 64-bit 跨平台加载规范

本项目后台默认以 **Python 3.12 + Docker Compose（Linux 容器）** 运行，针对海康 SDK 的平台差异提供两种官方兼容模式：

### 3.1 路径 A：Linux Docker 容器原生加载（推荐全容器化）
- 从海康官网下载对应的 **Linux 64-bit HCNetSDK**（包含 `libhcnetsdk.so` 及同级 `HCNetSDKCom/`），挂载到宿主机 `./data/sdk/linux64:/app/sdk:ro`（**绝不打入镜像**）。
- 使用 `ctypes.CDLL` 加载，且将 `/app/sdk` 与 `/app/sdk/HCNetSDKCom` 加入 `LD_LIBRARY_PATH`。
- **注意 64 位整数对齐**：在 Linux LP64 中 C 的 `long` 是 64 位，但海康头文件将 `LONG` 显式定义为 **32 位有符号整数**——因此跨平台代码必须统一使用 **`ctypes.c_int32`**（而非 `c_long`）来表示海康 `LONG`，用 `ctypes.c_uint32` 表示 `DWORD`，`ctypes.c_uint16` 表示 `WORD`，`ctypes.c_int32` 表示 `BOOL`！

### 3.2 路径 B：Windows 64-bit 宿主机加载 / 轻量 Bridge 模式
当直接运行在 Windows 64-bit 或仅手头有 Win64 `HCNetSDK.dll` 时，可在 Windows 宿主机运行极轻量的 `hik_camera` FastAPI Bridge（Docker 内 `maid-core` 通过 `http://host.docker.internal:8001` 调用 PTZ 与语音推送，而 `554` RTSP 音视频流仍由 Docker 内 `ezviz_stream.py` 直接拉取）。

Windows 64-bit 通过 Python `ctypes` 加载 `HCNetSDK.dll` 必须严格遵守以下 5 条规则：
1. **保存工作目录再切换**：先保存 `PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))`，再执行：
   ```python
   os.add_dll_directory(SDK_DIR)
   os.chdir(SDK_DIR)  # 必须切换，否则 SDK 找不到同级 HCNetSDKCom/ 与 SSL/PlayCtrl 依赖库
   sdk = ctypes.WinDLL(os.path.join(SDK_DIR, "HCNetSDK.dll"))
   ```
2. **显式声明所有 C 函数签名**：Windows 64 位（LLP64）中，`LONG` = `ctypes.c_int32`（同 `c_long`），`DWORD` = `ctypes.c_uint32`，`WORD` = `ctypes.c_uint16`，`BOOL` = `ctypes.c_int`，`HWND` = `ctypes.c_void_p`。必须为每个函数显式设置 `argtypes` 与 `restype`。
3. **防止回调函数被 GC 回收**：凡是传给 SDK 的 `ctypes.WINFUNCTYPE(...)` / `CFUNCTYPE(...)` 回调对象，**必须绑定到实例属性（如 `self._voice_cb`）长期持有引用**，否则会被垃圾回收导致闪退（Segfault）。
4. **文件路径编码**：Windows 下传给 SDK 的文件路径（如录像保存路径）使用 `.encode("gbk")`，且拼绝对路径避免写入 `SDK_DIR`。
5. **忽略无害日志**：SDK 初始化/退出时控制台打印的若干行 `skip 127.0.0.1 or 0.0.0.0` 为正常网卡扫描日志，非报错。

---

## 4. 核心功能调用速查表（均已实测验证）

### 4.1 登录与生命周期（含 `EZ_LOCAL_USER` 自动回退）
```python
import ctypes, hashlib

sdk.NET_DVR_Init()
sdk.NET_DVR_SetConnectTime(3000, 1)
dev_info = ctypes.create_string_buffer(256)

user_id = sdk.NET_DVR_Login_V30(
    ezviz_ip.encode(), 8000, b"admin", verify_code.encode(), dev_info
)
if user_id < 0 and sdk.NET_DVR_GetLastError() == 1:
    # 固件升级回退凭据
    fallback_pwd = hashlib.md5(verify_code.encode()).hexdigest()[8:24].encode()
    user_id = sdk.NET_DVR_Login_V30(
        ezviz_ip.encode(), 8000, b"EZ_LOCAL_USER", fallback_pwd, dev_info
    )

channel = dev_info.raw[53] or 1
# 退出时必须按序清理：
# 停止对讲 -> 停止录像 -> 停止预览 -> 停止云台 -> NET_DVR_Logout(user_id) -> NET_DVR_Cleanup()
```
- 报错排查：调用 `sdk.NET_DVR_GetLastError()` 获取海康错误码。

### 4.2 云台控制（PTZ，实测 ~42ms）与预置点
- **优先调用带速度接口**（速度 `1~7`），返回 `0` 时自动降级回普通接口：
  ```python
  # dwStop: 0=开始转动, 1=停止转动
  ok = sdk.NET_DVR_PTZControlWithSpeed_Other(user_id, channel, cmd, dwStop, speed)
  if not ok:
      sdk.NET_DVR_PTZControl_Other(user_id, channel, cmd, dwStop)
  ```
- **常用方向命令码**：
  - `21`：`TILT_UP`（上） / `22`：`TILT_DOWN`（下）
  - `23`：`PAN_LEFT`（左） / `24`：`PAN_RIGHT`（右）
  - `25`：`UP_LEFT`（左上） / `26`：`UP_RIGHT`（右上）
  - `27`：`DOWN_LEFT`（左下） / `28`：`DOWN_RIGHT`（右下）
- **预置点接口**（非常适合供 AI 管家调用：“去看看客厅 / 转回书桌”）：
  - `NET_DVR_PTZPreset_Other(user_id, channel, dwPTZPresetCmd, dwPresetIndex)`
  - 命令码：`8` = `SET_PRESET`（设置），`9` = `CLE_PRESET`（清除），`39` = `GOTO_PRESET`（转到预置点）
- **交互架构要求**：
  - 所有 PTZ 指令必须通过**独立后台工作线程 + `queue.Queue`** 异步发送，严禁阻塞 FastAPI 事件循环、UI 或视频线程。
  - 按住转动时必须有安全看门狗超时（如 AI 单次转动默认 500ms~1500ms 自动发 `STOP`），防止断网或异常导致云台一直转到限位。

### 4.3 极低延迟原生预览（面向桌面客户端 UI）
直接由海康 `HCNetSDK.dll` + `PlayCtrl.dll` 渲染到 Windows 窗口句柄（如 Tkinter `frame.winfo_id()`，调用前先 `root.update()` 确保 `HWND` 已创建）。

**已验证的 64 位 `NET_DVR_PREVIEWINFO` 结构体（总长 288 字节）**：
```python
class NET_DVR_PREVIEWINFO(ctypes.Structure):
    _fields_ = [
        ("lChannel", ctypes.c_int32),           # 1
        ("dwStreamType", ctypes.c_uint32),      # 0=主码流(1080P@15fps), 1=子码流
        ("dwLinkMode", ctypes.c_uint32),        # 1=UDP(延迟最低,失败则回退0=TCP)
        ("hPlayWnd", ctypes.c_void_p),          # 目标窗口 HWND
        ("bBlocked", ctypes.c_uint32),          # 0=非阻塞
        ("bPassbackRecord", ctypes.c_uint32),
        ("byPreviewMode", ctypes.c_ubyte),      # 0=正常预览
        ("byStreamID", ctypes.c_ubyte * 32),
        ("byProtoType", ctypes.c_ubyte),        # 0=海康私有协议
        ("byRes1", ctypes.c_ubyte * 2),
        ("dwDisplayBufNum", ctypes.c_uint32),   # 关键：设为 1 实现极限低延迟！
        ("byNPQMode", ctypes.c_ubyte),
        ("byRes", ctypes.c_ubyte * 215),
    ]
```
- 启动：`real_handle = sdk.NET_DVR_RealPlay_V40(user_id, ctypes.byref(info), None, None)`
- 延迟加固：启动约 500ms 后调用 `port = sdk.NET_DVR_GetRealPlayerIndex(real_handle)`，若 `port >= 0` 则调用 `PlayCtrl.dll` 的 `PlayM4_SetDisplayBuf(port, 1)`。
- 停止：`sdk.NET_DVR_StopRealPlay(real_handle)`。

### 4.4 AI 视觉与语音拉流（RTSP 554，可与 8000 端口并行）
- **主码流 (1080P @ 15 FPS 上限)**：`rtsp://admin:<EZVIZ_VERIFICATION_CODE>@<EZVIZ_IP>:554/h264/ch1/main/av_stream`
- **子码流 (低带宽，推荐常驻音频+L1在位检测)**：`rtsp://admin:<EZVIZ_VERIFICATION_CODE>@<EZVIZ_IP>:554/h264/ch1/sub/av_stream`
- **低延迟拉流参数**：
  - OpenCV 场景：`OPENCV_FFMPEG_CAPTURE_OPTIONS = "rtsp_transport;udp|fflags;nobuffer|flags;low_delay|max_delay;0|reorder_queue_size;0"`（若 UDP 丢包再自动回退 `tcp`）
  - PyAV 音视频单连接分流场景：`options={"rtsp_transport": "udp", "fflags": "nobuffer", "flags": "low_delay", "max_delay": "0", "stimeout": "5000000"}`（失败回退 `tcp`）
- **取帧硬性架构**：必须用**独立后台线程持续读流并只覆盖保留最新 1 帧**，AI 视觉线程按需取最新帧，严禁在推理循环里直接同步 `read()`（否则缓冲积压数秒延迟）。

### 4.5 音频收录、双向对讲与 TTS 推送到摄像头喇叭
1. **实时监听摄像头麦克风**（依赖已开启预览 `real_handle`）：
   - `sdk.NET_DVR_OpenSound(real_handle)` / `sdk.NET_DVR_Volume(real_handle, 0xFFFF)` / `sdk.NET_DVR_CloseSound()`
2. **双向语音对讲（电脑麦克风 -> 摄像头喇叭播放）**：
   - 开启对讲前必须先关闭预览声音（`NET_DVR_CloseSound`）防止音频冲突。
   - `voice_handle = sdk.NET_DVR_StartVoiceCom_V30(user_id, 1, 0, voice_cb, None)`
   - 回调签名：`WINFUNCTYPE(None, c_int32, c_void_p, c_uint32, c_ubyte, c_void_p)`（`audio_flag==0` 本地采集，`1` 摄像头收音）。
   - 停止：`sdk.NET_DVR_StopVoiceCom(voice_handle)`。
3. **Python 直接推送 TTS 语音到摄像头喇叭（女仆管家离桌/关音箱喊话模式）**：
   - 使用语音转发模式：`NET_DVR_StartVoiceCom_MR_V30` + `NET_DVR_VoiceComSendData`。
   - 推送前必须先调用 `NET_DVR_GetCurrentAudioCompress` 查询设备当前语音编码格式（通常为 G.711u / G.711a / G.722 / AAC），通过 `FFmpeg` / `PyAV` 将 TTS 音频转码为对应格式并按固定帧间隔（如每 20ms / 40ms 一包）流式发送。
   - 播报期间必须同步通知 `AudioPipeline` 激活回声门控，防止摄像头自己的麦克风录回 TTS 语音触发自激循环。

---

## 5. 与本项目模块的对应关系
- `backend/app/media/ezviz_stream.py`：封装 `554` 端口 `LowLatencyRTSPReader`（单流音视频解复用、后台覆盖最新帧、断流自动重连）。
- `backend/app/media/hik_camera.py`：封装 `8000` 端口 `HikCameraSDK`（支持 Linux `.so` 直连或 Windows Bridge 代理：异步 PTZ 队列、预置点、TTS 语音转发推喇叭）。
- `backend/app/tools/camera_plugin.py`：向 LLM 暴露 `camera_ptz_move`、`camera_goto_preset`（L2 工具）与可选 `camera_speak_tts` 输出能力。
