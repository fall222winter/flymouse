<div align="center">

<img src="assets/banner.svg" alt="FlyMouse — Speak. Watch it fly. Hands off the desk." width="880" />

<h3>张嘴就干活，鼠标自己飞——把 Windows 桌面直接改造成全双工 AI 驾驶舱。</h3>

`MIT License` · `Windows 10 / 11 x64` · `Pure-ctypes DXGI` · `Native WPF HUD (WDA 0x11)` · `0ms Event UIA` · `19 Suites / 116 Tests Passing`

</div>

---

**FlyMouse** 是一套面向实战的 **Windows 全双工语音 + 视觉桌面操控与流式听写引擎**（基于开源 [Freefall](https://github.com/walidboulanouar/freefall) MIT 核心深度重构与系统级扩展）。

它不是又一个套壳截图脚本，而是直接把 **Windows 底层原生接口（DXGI Desktop Duplication / UIAutomation / `SetWinEventHook` / `WDA_EXCLUDEFROMCAPTURE` / `IMM32` / UIPI / `GetClipCursor`）** 和 **双卡 GPU 四模型全双工流水线** 打通到极致：

- **能看**：零第三方依赖纯 `ctypes` COM DXGI 抓帧，静止画面 `< 0.1 ms` 零拷贝复用，变化帧 `25.6 ms` 直出；
- **能听**：`16 kHz` 静音全双工监听，抗风扇/单频嗡鸣 6 频段自适应底噪声波，说话同时异步二遍中文精听纠偏；
- **能飞**：临界阻尼单侧二次贝塞尔飞鼠 + 实操 `0 ms` 锁真鼠标 + 可选 30 Hz 视觉伺服精点，中途改口 `< 2 ms` 内存热转向；
- **能隐身**：Windows 自带 `.NET 4.8 csc.exe` 3 秒直编原生 WPF 四窗浮层，全窗强制 `WDA_EXCLUDEFROMCAPTURE (0x11)`，截屏 **`0` 像素泄漏**；
- **能狂飙听写**：一键/语音直入流式听写态，锁死鼠标边说边打，句尾原地有限退格精修，切窗 `< 1 ms` 物理熔断，绝不串窗乱打。

---

## 硬核实测指标

| 模块 | 关键实现 | 实测表现 |
| :--- | :--- | :--- |
| **DXGI 屏幕捕获** | 纯 `ctypes` COM `d3d11.dll + dxgi.dll` + 整数 2× `BOX` 下采样 | 静止复用 **`< 0.1 ms`**，2560×1600 变化帧 **`25.6 ms`**（较 `mss + LANCZOS` 提速 **2.7×**） |
| **原生隐身 HUD** | 单文件 `.NET 4.8 WPF`（4 独立窗 + 1500 ms 自检守护） | `WDA_EXCLUDEFROMCAPTURE = 0x11`，`mss` 截屏泄漏 **`0 px`**，编译仅需 ~3 s 零外部 SDK |
| **声波底噪门控** | 纯 Python stdlib 512 点 Hann FFT + 6 频段平坦度门控 + AGC | 80 ms 音频块均耗 **`1.89 ms`**，风扇/嗡鸣压至 `≤ 0.05`，10/10 真实语音全检出 |
| **事件驱动 UIA** | 独立 C# `UiaProbe.exe` + `SetWinEventHook(EVENT_SYSTEM_FOREGROUND)` | 精简 36 控件表（省 **41%** token），同态 **`0 ms`** 缓存复用，切窗 **`0 ms`** 失效 & `< 1 ms` 熔断 |
| **常驻热 Worker** | 单 PID 复用 DXGI / UIA / Hook / HUD / 指针长连接 | 启动 `~650 ms`，热转向/追加 **`< 2 ms`**，连续多任务零冷启 |
| **双卡四模型同驻** | 双 RTX 3090（`24 GB × 2`）+ `--parallel 2 --kv-unified` | 4 模型并发稳驻，System 1 (`budget=0`) ⇄ System 2 (`budget=96`) 切换 KV **零击穿** |
| **自动化验证** | 单元 + 多任务 E2E 压测 + 红队注入 + 混沌模糊测试（Fuzz） | **19 套 `116 / 116` 全绿**，零僵尸进程、零崩溃日志 |

---

## 全链路架构

```mermaid
flowchart LR
    subgraph WIN["Windows 本机驾驶舱 (零重依赖 · 原生系统 API)"]
        MIC["16 kHz 麦克风<br/>BlossomAudioMeter 6频段门控"]
        HUD["FreefallHUD.exe (WPF)<br/>4窗 WDA=0x11 · 闭式弹簧气泡 · 16种标注"]
        CLI["amphion_client.py<br/>三态机 IDLE ⇄ VISUAL ⇄ DICTATION<br/>事件驱动 UtterancePipeline"]
        DICT["dictation_engine.py<br/>SendInput Unicode · IMM32守卫 · Hook熔断"]
        HOT["hot_brain_worker.py<br/>FocusBrain · DXGI · UiaProbe · UIPI/围栏"]
        MIC --> CLI
        CLI <--> HUD
        CLI --> DICT
        CLI <--> HOT
        HOT --> HUD
    end

    subgraph GPU["Linux GPU 后端 (按需 SSH -L 独占租约 · 礼让清场)"]
        V["AmphionLive-4B (:17863)<br/>静音全双工实时转写"]
        ASR["Qwen3-ASR-0.6B (Unix Sock)<br/>句尾异步中文精听纠偏"]
        LLM["llama-server Qwen4-35B-A3B (:17861)<br/>Slot 0 动态 S1/S2 规划 | Slot 1 语义路由"]
        PTR["可选 30 Hz 指针伺服 (:17862)<br/>MessagePack WS 精点通道"]
        V <--> ASR
    end

    CLI <== "SSH -L :17863 (64B Bearer)" ==> V
    CLI <== "SSH -L :17861 (Slot 1 JSON Schema)" ==> LLM
    HOT <== "SSH -L :17861 (Slot 0 Vision)" ==> LLM
    HOT -. "SSH -L :17862 (可关闭)" .-> PTR
```

想看每一层的数学参数、COM vtable 细节与工程权衡，直接读 **[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)**；自定义 30 Hz 点选后端协议见 **[`docs/DEXTER_PROTOCOL.md`](docs/DEXTER_PROTOCOL.md)**。

---

## 为什么这套工程在真实 Windows 上稳得住

很多桌面 Agent 演示能跑、实机必崩，往往死在 Windows 边角料上。FlyMouse 把最痛的坑全部在内核层焊死了：

1. **UIPI 提权窗口反黑洞**：非管理员 `SendInput` 打进管理员 PowerShell/任务管理器会被 Windows 静默吞掉。FlyMouse 通过 `OpenProcessToken` + `TokenElevation` 自动给提权窗标上 `[ADMIN/不可控]`，切窗前直接拦截告警，彻底杜绝傻等 20 轮假完成。
2. **闭环安全与物理急停**：点击前走 `GetClipCursor` + `MonitorFromPoint` 围栏核验；全程无急停盲区，双 `Esc` 或物理晃鼠 `≥ 60 px` 立刻交还控制权；听写态锁定 `(hwnd, pid, tid)` + 密码框检测 + `IMM32` 中文拼音组字守卫。
3. **焦点不抢占**：胶囊提交/收起瞬间通过 `WM_ACTIVATE` 的 `lParam` 精准定位激活前的外部前台窗（过滤 `DWMWA_CLOAKED` 隐形 UWP 窗与最小化窗），立刻挂 `WS_EX_NOACTIVATE` 并 `SetForegroundWindow` 归还焦点，绝不让第一轮 UIA 扫空。
4. **防模型抽风**：内置引号/数字/选项词三层粘连拆行、`inspect X=Y=W=H` / `line ... "label"` 容错、针对隐身标注的 `circle / box / inspect` 重复拦截、以及 `NaN/Inf` 坐标消毒与满队列急停命令抢占。
5. **按需 SSH 租约与显存礼让**：远端推理端口严格仅监听 `127.0.0.1`，64 位密钥走 `stdin` 不落命令行；客户端断开、超时或检测到 GPU 被其他任务使用时自动清场释放全部显存与 `/dev/shm`。

---

## 仓库结构

```text
flymouse/
├── assets/
│   └── banner.svg                 # 项目矢量头图
├── titan/                         # Windows 本机核心引擎
│   ├── amphion_client.py          # 全双工语音客户端、三态机、UtterancePipeline、SSH 租约
│   ├── titan_freefall_frontend.py # FocusBrain 扩展、动态 S1/S2、UIPI/围栏、拆行与 16 种画图映射
│   ├── hot_brain_worker.py        # 常驻热 Worker（共享 DXGI / UIA / Hook / 指针 / HUD）
│   ├── dxgi_capture.py            # 纯 ctypes COM DXGI Desktop Duplication 后端
│   ├── dictation_engine.py        # 流式听写引擎（SendInput + IMM32 + RLock + LCP 原地纠偏）
│   ├── hud_bridge.py              # 本地回环 HUD 总线 + BlossomAudioMeter 6 频段声波
│   ├── intent_router.py           # Slot 1 无状态 JSON Schema 语义路由器
│   ├── uia_elements.py            # 事件驱动 UIA 缓存 + SetWinEventHook 前台监控
│   ├── fast_tools.py              # 白名单本地快通道工具
│   ├── hotwords.py / hotwords.json# mtime 热重载中文/专业热词词典
│   ├── freefall_titan.toml.example# 便携配置模板（零密钥）
│   └── hud/
│       ├── FreefallHUD.cs         # 原生 .NET 4.8 WPF 4 窗隐身 HUD 源码
│       ├── UiaProbe.cs            # 原生 Windows UIAutomation 扫描器源码
│       ├── build_hud.ps1          # 一键编译 FreefallHUD.exe（零外部 SDK）
│       └── build_uia.ps1          # 一键编译 UiaProbe.exe
├── server/                        # Linux GPU 服务端编排与补丁（不含任何模型权重）
│   ├── voice_session.py           # 双卡多模型按需启动器与显存礼让守卫
│   ├── titan_qwen4_session.sh     # llama-server + GPU 空闲监控守卫
│   ├── desktop.txt                # 纯委派系统提示词
│   ├── scripts/
│   │   └── delegation_asr_server.py # Qwen3-ASR-0.6B Unix Socket 二遍精听服务
│   └── patches/
│       ├── batched_server.patch   # AmphionLive 解耦 on_refined 补丁
│       └── delegation_asr.patch   # AmphionLive utterance_id + 异步精听补丁
├── scripts/
│   ├── setup_windows.ps1          # Windows 一键装依赖 + 编译原生 HUD / UIA
│   └── fetch_release_assets.ps1   # 从 GitHub Release 拉取预编译包 / 私有伴随资产（含 SHA256 校验）
├── tests/                         # 19 套单元测试 / E2E 压测 / 混沌模糊测试（116 项用例）
├── docs/
│   ├── ARCHITECTURE.md            # 全链路技术设计与数学参数详解
│   └── DEXTER_PROTOCOL.md         # 可选 30 Hz 指针伺服 WebSocket 协议
├── requirements.txt
└── LICENSE (MIT)
```

---

## 依赖与模型获取（纯源码轻仓 `< 1.1 MB`）

本仓库**不包含任何模型权重、大型依赖包或私有二进制**，所有开源组件均可直接从上游拉取：

| 组件 | 推荐版本 / 模型 | 获取渠道 | 备注 |
| :--- | :--- | :--- | :--- |
| **Freefall 核心** | `freefall >= 0.3.2` (MIT) | [walidboulanouar/freefall](https://github.com/walidboulanouar/freefall/releases) | 桌面操控底层核心库 |
| **推理后端** | `llama.cpp` (`llama-server`, CUDA) | [ggml-org/llama.cpp](https://github.com/ggml-org/llama.cpp) | 需支持 `--kv-unified` 与 `--reasoning-budget` |
| **视觉规划 + 路由** | 任意 OpenAI 兼容多模态 VLM（实测 Qwen4-35B-A3B Q4_K_M + mmproj） | HuggingFace / ModelScope | 单进程双槽位：`slot 0` 视觉、`slot 1` 路由 |
| **全双工语音监听** | `AmphionLive-1.0-4B` (commit `d285bb1b`) | [AmphionTeam/AmphionLive](https://github.com/AmphionTeam/AmphionLive) / [HF](https://huggingface.co/AmphionLive/AmphionLive-1.0-4B) | 打上 `server/patches/*.patch` 开启 `utterance_id` 精听流 |
| **二遍中文精听** | `Qwen3-ASR-0.6B` | HuggingFace / ModelScope | 搭配 `server/scripts/delegation_asr_server.py` |
| **30 Hz 指针伺服（可选）** | 任意实现 `DEXTER_PROTOCOL.md` 的模型 | 可选（配置 `pointer = "off"` 即纯 VLM + UIA 运行） | 支持接入 UI-TARS / OS-Atlas 等开源点选模型 |

---

## 快速开始

### 1. Windows 客户端（3 分钟搞定）

```powershell
git clone https://github.com/fall222winter/flymouse
cd flymouse

# 创建 .venv、安装依赖，并调用 Windows 自带 .NET 4.8 csc.exe 编译 FreefallHUD.exe 与 UiaProbe.exe
.\scripts\setup_windows.ps1

# 生成本地配置（无独立指针服务时将 pointer 改为 "off"）
Copy-Item .\titan\freefall_titan.toml.example .\titan\freefall_titan.toml
```

### 2. Linux GPU 服务端

```bash
# 在 AmphionLive/model_serving/ 目录应用解耦精听补丁
patch -p0 < /path/to/flymouse/server/patches/batched_server.patch
patch -p0 < /path/to/flymouse/server/patches/delegation_asr.patch
cp /path/to/flymouse/server/scripts/delegation_asr_server.py scripts/

# 通过环境变量配置服务端根目录（不硬编码机器路径）
export FF_SERVER_ROOT=/opt/freefall
export FF_VOICE_DIR=/opt/freefall/voice
```

在 Windows 端配置好 SSH 主机别名（默认 `titan`，或通过 `FF_REMOTE_VOICE_SESSION` / `FF_REMOTE_SESSION_SCRIPT` 自定义）后直接启动：

```powershell
# 全双工静音监听 + 隐身 HUD（默认预览模式，胶囊内一键切换实操）
python -I -B -u -X utf8 .\titan\amphion_client.py preview --no-fast-tools
```

### 3. 本地离线 & 实机自检（无需 GPU）

```powershell
python -I -B -u -X utf8 .\tests\test_dxgi_capture.py
python -I -B -u -X utf8 .\tests\test_blossom_meter.py
python -I -B -u -X utf8 .\tests\test_step4_hud_platter.py
python -I -B -u -X utf8 .\tests\test_e2e_multi_scenario_stress.py
python -I -B -u -X utf8 .\tests\test_chaos_fuzz_and_edge_cases.py
```

---

## 大文件与私有伴随资产分发

- **预编译二进制 / 便携包（`≤ 2 GB`）**：推荐挂在 GitHub Releases Assets，通过 `scripts/fetch_release_assets.ps1` 一键拉取并自动校验 `SHA256SUMS`；
- **私有定制资产（个人光标贴图、私有热词/配置、私有后端）**：放在个人私有仓库 Release 中，换机时 `gh release download -R <user>/<private-repo>` 一键同步，主仓始终保持纯净可开源。

---

## License

[MIT License](LICENSE) — 基于开源 [Freefall](https://github.com/walidboulanouar/freefall)（MIT）扩展构建，不含任何闭源二进制、个人隐私日志或模型权重。
