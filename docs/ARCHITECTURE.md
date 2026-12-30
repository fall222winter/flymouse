# FlyMouse Architecture & Key Technical Decisions

本文档系统梳理 `FlyMouse` 从底层 Windows 感知/执行、隐身 WPF 渲染到双卡 GPU 四模型协同的全部关键技术与工程权衡。

---

## 1. 全双工语音与三态解耦状态机

传统语音 Agent 常把“听写转写”“意图理解”“视觉规划”揉进同一个对话模型，导致误触发多、延迟高、听写时乱动鼠标。本系统在 `titan/amphion_client.py` 与 `server/patches/` 中实现了严格解耦的**三态状态机**：

| 状态 | 触发入口 | 鼠标权限 | 核心执行通道 |
| :--- | :--- | :---: | :--- |
| **`IDLE`** | 默认态 / 任务结束 / 取消 | 释放 | `UtterancePipeline` 等待句尾 `utterance_id` 终态，交由 `IntentRouter` 路由 |
| **`VISUAL_AGENT`** | `new_task` / `redirect` / `append` | 按预演/实操受控 | 常驻 `hot_brain_worker.py` + `FocusBrain` + DXGI + UIA |
| **`DICTATION`** | `enter_dictation`（直入或视觉交接） | **严格锁定** | `dictation_engine.py` 直通 `SendInput(KEYEVENTF_UNICODE)`，零 VLM 介入 |

### 事件驱动 `utterance_id` 流水线（零墙钟竞态）
- 服务端 `delegation_asr.patch` + `batched_server.patch` 为每句 `user.text(final=True)` 分配单调递增 `utterance_id`，并由独立的 `Qwen3-ASR-0.6B` Unix Socket 服务（`server/scripts/delegation_asr_server.py`）异步回推 `user.text.refined` 或 `user.text.refine_skipped`。
- 客户端 `UtterancePipeline` 以 `utterance_id` 为幂等键严格执行 `OPEN -> FINALIZED -> TERMINAL -> ROUTED (exactly once)`，彻底消除基于静默计时器的竞态和重发。
- `IntentRouter`（`titan/intent_router.py`）独立占用 `llama-server` 的 `slot 1`，采用严格 JSON Schema 约束输出 `{intent, goal_type, complexity}`；调用返回后立即重采样 `running` 状态，防止异步路由窗口（600–1300 ms）内旧任务刚好结束造成丢指令或双任务重叠。

---

## 2. 双槽位 KV 复用与动态 System 1 / System 2 路由

在双 RTX 3090（`24 GB × 2`）共驻 4 个模型的显存预算下（见 `server/voice_session.py`）：
- **显存布局**：`GPU 2` 驻留静音 BF16 `AmphionLive-4B`（~13 GiB）+ Qwen4 分片；`GPU 3` 为 Qwen4 主卡与 `mmproj` 视觉编码 + `Qwen3-ASR-0.6B`（`--gpu-memory-fraction 0.22`）+ 可选指针伺服（`--tensor-split 7,4`、`--cache-type-k/v q4_0`、`--kv-unified`）。
- **双槽位零击穿**：`--parallel 2 --kv-unified` 为 `slot 0`（视觉规划）和 `slot 1`（语义路由）共享同一 KV 池，互不驱逐系统提示前缀。
- **动态思考预算（`decide_turn_thinking`）**：服务端固定开启 `--reasoning on --reasoning-budget -1 --no-reasoning-preserve`，逐轮由请求参数控制 `reasoning_budget_tokens`：
  - **System 1（`budget=0`）**：常规续步、简单标注、连续操作（实测首字 ~0.8 s，KV 缓存命中率 50%–65%）；
  - **System 2（`budget=96`）**：复杂首轮、语音热转向（`voice_steer`）、命令被拒恢复、放大查看（`inspect_zoom`）或动作重复拦截后（带 1 轮软冷却，防连续卡顿）。

---

## 3. 常驻热 Worker 与低延迟无缝 Steering

`titan/hot_brain_worker.py` 在整个语音会话期间常驻运行：
- 预热 `DXGIBackend`、`UiaProbeClient`、`WinEventForegroundMonitor`、`HudEventPublisher` 与可选的 `PersistentDexterPointer`（WebSocket 长连接），多任务复用同一 PID，告别每次冷启 Python + 抓帧 + 建连的 3–5 秒开销。
- 任务运行中支持两类 `< 2 ms` 内存级中继：
  - **热转向（`redirect`）**：通过 `self.interrupt("voice_steer")` 中止当前回合多余命令，保留 `Progress milestones` 与原多步上下文，立即按新意图重规划（若在首帧预抓取窗口内到达，直接提升替换 `text` 与 `_goal_spec` 防止被覆盖）；
  - **无缝追加（`append`）**：不打断当前执行，压入 `_appended_goals` 队列，待当前目标 `done` 后在同一进程内直接衔接。

---

## 4. Windows 原生低延迟感知栈

### 4.1 零第三方依赖纯 `ctypes` COM DXGI Desktop Duplication（`titan/dxgi_capture.py`）
- 直接加载 `dxgi.dll` + `d3d11.dll`，按 Windows SDK x64 COM vtable 偏移调用 `CreateDXGIFactory1` → `EnumAdapters1` → `EnumOutputs` → `DuplicateOutput` → `AcquireNextFrame` → `CopyResource` → `Map`，自动匹配混合核显/独显下的目标显示器。
- **首帧黑屏防护**：严格拦截 `LastPresentTime == 0 && AccumulatedFrames == 0` 的未呈现初始元数据帧（有缓存复用，无缓存短重试或 `mss` 播首帧）。
- **零拷贝静止复用 + 整数倍 `BOX` 下采样**：`DXGI_ERROR_WAIT_TIMEOUT` 与纯光标更新直接返回缓存 RGB 图（`< 0.1 ms`）；变化帧直接用 Pillow 按原生 `RowPitch` 读取 `BGRX -> RGB`，整数倍缩放（如 `2560×1600 -> 1280×800`）走 2×2 精确均值 `BOX`（耗时由 `mss + LANCZOS` 的 `68.9 ms` 降至 `25.6 ms`）。
- **异常自愈**：遇 `DXGI_ERROR_ACCESS_LOST` / 锁屏 / UAC / 分辨率变化自动释放 COM 指针重建，失败则进入 2 s 冷却无感降级 `MSSBackend`（也可设 `TITAN_CAPTURE_BACKEND=mss` 强制切换）。

### 4.2 事件驱动 UIA 与 `SetWinEventHook`（`titan/hud/UiaProbe.cs` + `titan/uia_elements.py`）
- 独立 64 位 C# 进程 `UiaProbe.exe` 以 `Per-Monitor-V2` 扫描前台窗口，输出精简 36 控件表（标题截断 28 字符，过滤 `< 8 px` 装饰节点，较 60 控件表缩减 41% token），支持强杀后自动拉起自愈。
- `WindowsElementStore` 取消墙钟 TTL，以 `(foreground_hwnd, window_rect_sig, frame_change_seq, fg_seq)` 为事件键，并挂载 Win32 `SetWinEventHook(EVENT_SYSTEM_FOREGROUND=3)`：同状态 `0 ms` 复用，切窗 `0 ms` 立即失效缓存。

---

## 5. Windows 11 执行可靠性与安全防坑

1. **UIPI 管理员提权窗口识别与拦截（`titan/titan_freefall_frontend.py`）**：
   - 非管理员进程向提权（Administrator）窗口发 `SendInput` 会被 Windows UIPI 静默丢弃。`enum_visible_windows()` 经 `OpenProcessToken` + `GetTokenInformation(TokenElevation)` 检测提权进程，在 `Open Windows` 中标记 **`[ADMIN/不可控]`**；`focus_window_by_keyword()` 切窗前直接拒绝并提示改用 `press win+r` 启动普通窗口，若初始前台已是提权窗则直接注入 `WARNING`。
2. **`IMM32` 中文组字守卫 + 并发安全听写（`titan/dictation_engine.py`）**：
   - 通过 `ImmGetContext` / `ImmGetCompositionStringW(GCS_COMPSTR)` 检测拼音选词态，暂缓语音注入/回溯退格防打乱选词，并在 `on_final` 忽略时清空 `_cur_raw` 防下句串字；全状态机加 `threading.RLock()` 防 `SetWinEventHook` 线程与听写主线并发竞态。
3. **光标围栏与人手接管**：
   - 点击前校验 Win32 `GetClipCursor` + `MonitorFromPoint`；取消启动急停盲区，物理鼠标位移 `>= 60 px` 随时零延迟急停（`< 60 px` 过滤桌面微抖）。
4. **LLM 容错与防循环**：
   - `unstick_command_lines()` 兼容引号粘连、数字紧贴动词、`keep/left/right` 选项词紧贴动词及幂等同行去重；归一化 `inspect X=Y=W=H` / `[x,y,w,h]` 与 `line ... "label"`；将 `circle / box / inspect / 单次热键` 纳入重复拦截（解决 HUD 对截屏隐身导致的重复画圈）。

---

## 6. 原生 WPF 隐身 HUD 与物理动效（`titan/hud/FreefallHUD.cs`）

- **零依赖构建与四窗隐身**：纯 `.NET Framework 4.8` 单文件编译，胶囊、全屏穿透画布、通知条、自生长问答卡片全部设置 `WDA_EXCLUDEFROMCAPTURE (0x11)`，叠加 `1500 ms` 周期回读自检与 `SHQueryUserNotificationState` 全屏 D3D 避让。
- **焦点无缝归还**：`CapsuleWindow` 在 `WndProc` 监听 `WM_ACTIVATE` 的 `lParam` 记录激活前外部前台窗，过滤 `DWMWA_CLOAKED` / 最小化 / 无标题窗，提交收起时立即 `WS_EX_NOACTIVATE` + `SetForegroundWindow` 交还焦点。
- **闭式解析欠阻尼弹簧 + 0 ms 同步飞鼠**：
  - 气泡形变采用闭式解析解（$c = 13.67516802,\ \omega_d = 12.42974587,\ t_{\text{settle}} = 0.505\text{ s}$），速度连续重定向、零欧拉积分漂移；
  - 飞鼠采用临界阻尼指数缓动 $p(t)=\frac{1-(1+7t)e^{-7t}}{1-8e^{-7}}$ 驱动单侧微弧二次贝塞尔（彻底消除 S 形波浪），实操模式下先发 `sync=True` 锁定 `GetCursorPos()` 实现 0 ms 贴身跟随。
- **6 频段自适应底噪声波（`BlossomAudioMeter`）**：纯 stdlib 512 点 Hann 窗迭代基 2 FFT、`[90, 250, 500, 1000, 2000, 4000, 8000] Hz` 6 频段能量、三段底噪（`120 / 350 / 5000 ms`）、峰距 `> 2` bins + 频谱平坦度 `< 0.30` 抗风扇/单频门控、`55 / 220 ms` 非对称包络、`3000 ms` 0–24 dB AGC 与 $y = x / (1 + x)$ 软饱和。

---

## 7. 按需 SSH 租约与安全边界

- 所有远端推理端口（`17861 / 17862 / 17863`）严格绑定 `127.0.0.1`，仅经 SSH 端口转发暴露给当前客户端；
- 64 字节一次性会话密钥通过 SSH `stdin` 下发，绝不出现在命令行或日志中；
- 服务端持排他文件锁与心跳租约，空闲超时、客户端断开或检测到 GPU 被其他计算任务占用时自动清场释放全部显存与 `/dev/shm` 临时文件。
