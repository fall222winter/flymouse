"""Titan 中文工作台：按需连接，一份 SSH 租约可服务多项桌面任务。"""
import argparse
import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import queue
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
import tempfile
import tomllib
import urllib.request

TITAN_DIR = Path(__file__).resolve().parent
ROOT = TITAN_DIR.parent if TITAN_DIR.name.lower() == "titan" else TITAN_DIR
CFG = TITAN_DIR / "freefall_titan.toml"
_BUNDLED_PY = ROOT / "app" / "brain" / "python" / "python.exe"
_VENV_PY = ROOT / ".venv" / "Scripts" / "python.exe"
PY = _BUNDLED_PY if _BUNDLED_PY.is_file() else (_VENV_PY if _VENV_PY.is_file() else Path(sys.executable))
CLIENT = ROOT / "app" / "bin" / "freefall-windows.exe"
ALIAS = "qwen4-35b-a3b"
SPEC = "openai-compatible:" + ALIAS
RP = 17861
DEXTER_RP = 17862
REMOTE = os.environ.get("FF_REMOTE_SESSION_SCRIPT", "/opt/freefall/bridge/titan_qwen4_session.sh")


LAUNCH = TITAN_DIR / "titan_launch.toml"
DEFAULTS = dict(ctx_size=8192, reasoning="off", reasoning_budget=-1, image_max_tokens=1536, front_steps=10)
FIELDS = {
    "ctx_size": "上下文 token（0=模型默认，或 1024–1048576）",
    "reasoning": "思考模式（off/on/auto）",
    "reasoning_budget": "思考预算（-1=不另设限，0–8192 token）",
    "image_max_tokens": "单图视觉上限（1–4096 token）",
}
LIMITS = {"ctx_size": (1024,1048576), "reasoning_budget": (-1,8192),
          "image_max_tokens": (1,4096), "front_steps": (1,200)}

def validate_profile(raw):
    if not isinstance(raw, dict) or raw.keys() - DEFAULTS.keys():
        raise ValueError("启动配置含未知字段，请对照菜单 9 或初始配置。")
    result = DEFAULTS | raw
    if result["reasoning"] not in ("off","on","auto"):
        raise ValueError("reasoning 只支持 off / on / auto")
    for k,(lo,hi) in LIMITS.items():
        v=result[k]
        if type(v) is not int or not (lo <= v <= hi or (k == "ctx_size" and v == 0)):
            raise ValueError(f"{k} 必须为 {lo}–{hi} 的整数" + ("（或 0）" if k=="ctx_size" else ""))
    return result

def load_profile(path):
    if path is None or not path.exists(): return DEFAULTS.copy()
    # Windows text editors may produce a UTF-8 BOM, which is not part of TOML.
    try: return validate_profile(tomllib.loads(path.read_text(encoding="utf-8-sig")))
    except (ValueError, OSError) as exc: raise ValueError(f"无法使用启动配置 {path}：{exc}") from exc

def save_profile(path, raw):
    v = validate_profile(raw)
    if path is None: return
    data = "# Freefall → Titan；无密钥。四个模型参数在下次模型启动时生效。\n"
    data += "".join(f"{k} = {json.dumps(v[k])}\n" for k in DEFAULTS)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", newline="\n", dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try: f.write(data)
        except BaseException: f.close(); tmp.unlink(missing_ok=True); raise
    try: os.replace(tmp,path)
    finally: tmp.unlink(missing_ok=True)

def profile_header(v):
    v=validate_profile(v)
    return "PROFILE {ctx_size} {reasoning} {reasoning_budget} {image_max_tokens}\n".format(**v)

def describe(v):
    print(("[当前设置] 前台/预演最多 {front_steps} 步；上下文 {ctx_size}；思考 {reasoning}；"
           "思考预算 {reasoning_budget}；每图最多 {image_max_tokens} token。").format(**v))

def url(port):
    return f"http://127.0.0.1:{port}/v1"


def dexter_url(port):
    return f"ws://127.0.0.1:{port}/ws"


def dexter_enabled(cfg):
    return bool(cfg is not None and getattr(cfg, "pointer", "").strip().lower() == "dexter")


def scoped_environment(port, key, dexter_port=None):
    # No common project env file; ignore any inherited provider override.
    for k in list(os.environ):
        u = k.upper()
        if u.startswith("FREEFALL_") or u.endswith(("_API_KEY", "_PROXY")) or u in {"ALL_PROXY", "HTTPS_PROXY", "HTTP_PROXY"}:
            del os.environ[k]
    updates = dict(
        FREEFALL_OPENAI_COMPATIBLE_BASE_URL=url(port), OPENAI_COMPATIBLE_API_KEY=key,
        NO_PROXY="127.0.0.1,localhost,::1", PYTHONIOENCODING="utf-8")
    if dexter_port is not None:
        updates.update(FREEFALL_POINTER="dexter", FREEFALL_DEXTER_URL=dexter_url(dexter_port))
    os.environ.update(updates)


def config():
    from freefall.config import load_config
    cfg = load_config(str(CFG))
    if cfg.provider != SPEC or cfg.decider != "local":
        raise RuntimeError("Titan config does not match the pinned provider and decider")
    return cfg


def check(port):
    with socket.socket() as s:
        # Windows default permits SO_REUSEADDR. Explicit exclusivity while probing; ssh checks again at bind.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            s.bind(("127.0.0.1", port))
        except OSError as exc:
            raise RuntimeError(f"本机端口 {port} 已被占用（busy）；未复用该端口，未连接 Titan") from exc
        return s.getsockname()[1]


class RefuseRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("Refused unexpected HTTP redirect from local model endpoint")


def models(port, key):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), RefuseRedirect())
    req = urllib.request.Request(url(port) + "/models", headers={"Authorization": "Bearer " + key})
    with opener.open(req, timeout=6) as response:
        obj = json.loads(response.read(1024 * 1024))
    if ALIAS not in {x.get("id") for x in obj.get("data", []) if isinstance(x, dict)}:
        raise RuntimeError("Endpoint did not advertise the requested model; no image sent")


async def vision(cfg):
    from PIL import Image
    from freefall.types import Frame, Message
    from freefall.commands import parse_line
    from freefall.providers import get_provider
    p = get_provider(SPEC, cfg)
    colors = {"RED":(235, 15, 12), "BLUE":(12, 20, 230), "GREEN":(20, 220, 26), "YELLOW":(235, 225, 10)}
    left, right = secrets.SystemRandom().sample(list(colors), 2)
    img = Image.new("RGB", (512, 256), colors[left])
    img.paste(colors[right], (256, 0, 512, 256))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=94)
    frame = Frame(buf.getvalue(), 512, 256, 0.0)
    msg = [Message("user", "This synthetic test image has two solid panels. Name their colors, LEFT then RIGHT. Use the Freefall command syntax: done followed by a quoted summary containing ONLY the two English colors, chosen from RED BLUE GREEN YELLOW, separated by one space. No other text.")]
    async with asyncio.timeout(65):
        result = "".join([s async for s in p.stream(msg, images=[frame], max_tokens=256)]).strip()
    parsed = parse_line(result) if len(result.splitlines()) == 1 else None
    words = re.findall(r"[A-Z]+", parsed.args.get("text", "").upper()) if getattr(parsed, "verb", None) == "done" else []
    if words != [left, right]:
        raise RuntimeError(f"Visual verification failed (expected {left} {right}, model returned {result[:120]!r}); no desktop was captured")
    print(f"[视觉自测] VISION_OK: {left} {right} | 真实流式回包，动作解析通过；仅发送合成图。", flush=True)


def verify_dexter(dexter_port):
    from freefall.point.dexter import probe as dexter_probe
    status = asyncio.run(dexter_probe(dexter_url(dexter_port), timeout=8.0))
    print(f"[Dexter] 指针握手通过: {status}", flush=True)
    return status


async def dexter_vision_check(cfg):
    from PIL import Image, ImageDraw
    from freefall.capture.ring import FrameRing
    from freefall.commands import parse_line
    from freefall.point import get_pointer
    from freefall.types import DisplayGeometry, Frame
    ptr = get_pointer(cfg.pointer, cfg)
    if ptr is None:
        return
    W, H = 1280, 800
    img = Image.new("RGB", (W, H), (24, 26, 32))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((400, 396, 496, 436), radius=8, fill=(38, 120, 230))
    d.text((428, 410), "Reply", fill=(255, 255, 255))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=80)
    ring = FrameRing(size=4)
    ring.push(Frame(buf.getvalue(), W, H, 0.0, display=DisplayGeometry(1, 0.0, 0.0, 2560.0, 1600.0, 1.0, True)))
    captured = []
    async def fake_dispatch(line):
        captured.append(line)
        return True
    res = await ptr.point('Click the "Reply" button', frames=ring, dispatch=fake_dispatch, stop_after_press=True)
    click_cmd = next((c for ln in captured if (c := parse_line(ln, width=W, height=H)) and getattr(c, "verb", None) in ("click", "double")), None)
    if res.status not in ("pressed", "done") or click_cmd is None:
        raise RuntimeError(f"Dexter 合成图精点自测失败: {res.summary()} | lines={captured}")
    px, py = click_cmd.args["x"], click_cmd.args["y"]
    if not (385 <= px <= 510 and 380 <= py <= 450):
        raise RuntimeError(f"Dexter 落点偏移过大: ({px}, {py}) 不在 Reply 按钮 [400..496, 396..436] 内")
    print(f"[Dexter 自测] DEXTER_OK: click ({px}, {py}) 命中 Reply 按钮 | {res.summary()}；仅发送合成图。", flush=True)


def kill_local(proc):
    if proc is not None and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(4)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(4)


@contextlib.contextmanager
def session(port, key, profile=None, dexter_port=None):
    header = profile_header(DEFAULTS if profile is None else profile)
    check(port)
    if dexter_port is not None:
        check(dexter_port)
    ssh = Path(os.environ["SystemRoot"]) / "System32" / "OpenSSH" / "ssh.exe"
    if not ssh.is_file():
        raise RuntimeError("Windows OpenSSH client not installed in System32/OpenSSH")
    remote_cmd = f"bash {REMOTE} {RP} --heartbeat" + (f" --dexter {DEXTER_RP}" if dexter_port is not None else "")
    args = [str(ssh), "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
            "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=8", "-o", "ServerAliveInterval=10",
            "-o", "ServerAliveCountMax=3", "-L", f"127.0.0.1:{port}:127.0.0.1:{RP}"]
    if dexter_port is not None:
        args += ["-L", f"127.0.0.1:{dexter_port}:127.0.0.1:{DEXTER_RP}"]
    args += ["titan", remote_cmd]
    out = queue.Queue()
    stop = threading.Event()
    proc = subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, bufsize=0,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    def read_output():
        for b in proc.stdout:
            line = b.decode("utf-8", "replace").rstrip()[:2048].replace(key, "[private]")
            if line:
                labels = {"QWEN4_LOADING":"加载模型", "QWEN4_READY":"模型就绪", "DEXTER_READY":"Dexter指针就绪", "QWEN4_IDLE_JITTER_OK":"已平滑忽略Xorg抖动", "QWEN4_STOPPED_OWN_CHILD":"已释放本次模型", "QWEN4_STOP":"连接结束或未启动"}
                title = labels.get(line.split(" ",1)[0], "连接诊断")
                reasons = {"DISPLAY_ACTIVE":"目标卡报告显示活动，按实验组优先规则让卡；请待空闲再试",
                           "DISPLAY_UNKNOWN":"目标卡显示活动不可判定；为保护实验组任务，不启动或让卡",
                           "BAD_PROFILE":"启动参数被服务器拒绝；检查菜单 9 和两端版本",
                           "INVALID_MODEL_PROFILE":"模型启动参数组合不合法；请在菜单 9 检查", "BUSY":"显卡正在使用，不抢占", "OTHER_COMPUTE":"发现其他计算任务，主动让卡",
                           "OTHER_GPU_CONTEXT":"发现其他显卡使用者，主动让卡", "SESSION_ALREADY_IN_USE":"另一份工作台正在用卡",
                           "HOT":"显卡过热", "CLIENT_CLOSED":"本机已断开", "HEARTBEAT_TIMEOUT":"心跳超时，释放模型",
                           "SESSION_TIME_LIMIT":"已达到 30 分钟租约上限", "STARTUP_TIMEOUT":"模型加载超时",
                           "DEXTER_EXIT":"Dexter 指针进程异常退出", "MISSING_DEXTER_ASSET":"缺少 Dexter 模型或环境资产",
                           "Address already in use":"端口已被占用"}
                if line.startswith("QWEN4_STOP "):
                    title = next((v for k,v in reasons.items() if k in line), title)
                tag = " / ".join([title, line])
                print("[Titan] " + tag, flush=True)
                out.put(line)
        out.put(None)
    def heartbeat():
        while not stop.wait(5):
            try:
                proc.stdin.write(b"HEARTBEAT\n")
            except (OSError, ValueError):
                return
    h = None
    try:
        threading.Thread(target=read_output, daemon=True).start()
        proc.stdin.write((header + "KEY " + key + "\n").encode("ascii"))
        h = threading.Thread(target=heartbeat, daemon=True)
        h.start()
        last_stop = ""
        deadline = time.monotonic() + 365
        while time.monotonic() < deadline:
            try:
                item = out.get(timeout=min(1.0, max(.01, deadline - time.monotonic())))
            except queue.Empty:
                # 读取线程会将最后的 QWEN4_STOP 排在 EOF 前；不要因进程先退出就漏掉原因。
                continue
            if item is None:
                raise RuntimeError(f"Titan 连接结束（exit {proc.wait(timeout=6)}；{last_stop or '见上方诊断'}）；未发送桌面。")
            if item.startswith("QWEN4_STOP "): last_stop = item
            if item == f"QWEN4_READY {RP}":
                if proc.poll() is not None:
                    raise RuntimeError("SSH closed before endpoint validation")
                models(port, key)
                if dexter_port is not None:
                    verify_dexter(dexter_port)
                yield proc
                return
        raise RuntimeError("等待 Titan 安全会话超时，请稍后重试")
    finally:
        stop.set()
        if h:
            h.join(1)
        if proc.stdin:
            proc.stdin.close()  # remote guard sees EOF and releases its own child
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            kill_local(proc)
        if proc.stdout:
            proc.stdout.close()


def child_while_lease(cmd, lease, dependency=None, env=None):
    if lease.poll() is not None or (dependency is not None and dependency.poll() is not None):
        raise RuntimeError("当前会话已断开，未启动本机任务")
    proc = subprocess.Popen(cmd, cwd=ROOT, env=env)
    try:
        while proc.poll() is None:
            if lease.poll() is not None or (dependency is not None and dependency.poll() is not None):
                raise RuntimeError("模型会话已结束；本机任务已停，不会切换其他模型")
            time.sleep(.2)
        return proc.returncode
    finally:
        kill_local(proc)


def native_background_args(endpoint, task, app):
    app = app.strip()
    if not app or len(app) > 200 or any(ord(ch) < 32 for ch in app):
        raise ValueError("后台模式必须提供一个目标应用，例如 notepad")
    return [str(CLIENT), "--brain", endpoint, "--mode", "background", "--private", app, "--text", task]


def execute(mode, task, lease, turns=10, app=""):
    cli = [str(PY), "-I", "-B", "-u", "-X", "utf8", str(TITAN_DIR / "titan_freefall_runner.py")]
    if mode != "background":
        if sys.stdin.isatty():
            print("[准备] 3 秒后读取前台画面，请切换到目标应用。", flush=True)
            time.sleep(3)
        # 用户已从菜单/命令行明确选择前台：省去重复输入 live，不解除动作安全规则。
        return child_while_lease(cli + ["run", "--config", str(CFG), "--provider", SPEC,
                                        "--decider", "local", "--text", task,
                                        "--max-turns", str(turns)] + (["--live", "--yes-live"] if mode == "live" else ["--dry-run"]), lease)
    port = check(0)
    endpoint = f"ws://127.0.0.1:{port}/v1/session"
    native_args = native_background_args(endpoint, task, app)
    env = dict(os.environ, FREEFALL_OWNER_TOKEN=secrets.token_hex(32), FREEFALL_OWNER_BRAIN=endpoint)
    brain = subprocess.Popen(cli + ["serve", "--config", str(CFG), "--provider", SPEC, "--decider", "local",
                                    "--only-named-hosted", "--host", "127.0.0.1", "--port", str(port)],
                             env=env, cwd=ROOT, creationflags=subprocess.CREATE_NO_WINDOW)
    try:
        for _ in range(80):
            if lease.poll() is not None or brain.poll() is not None:
                raise RuntimeError("后台控件服务未启动；请确认连接仍有效")
            try:
                with socket.create_connection(("127.0.0.1", port), .15):
                    break
            except OSError:
                time.sleep(.15)
        else:
            raise RuntimeError("等待本机后台控件服务超时")
        return child_while_lease(native_args, lease, brain, env=env)
    finally:
        kill_local(brain)


# —— 常驻中文工作台：把 GPU 租约与单个桌面任务的生命周期分开 ——
class Workspace:
    def __init__(self, port, idle_seconds=90, profile=None, dexter_port=None):
        self.profile = profile
        self.port = port
        self.dexter_port = dexter_port
        self.idle_seconds = idle_seconds
        self.ctx = self.lease = self.timer = None
        self.epoch = 0
        self.lock = threading.RLock()

    def cancel_timer(self):
        self.epoch += 1
        if self.timer:
            self.timer.cancel()
            self.timer = None

    def close(self):
        with self.lock:
            self.cancel_timer()
            ctx, self.ctx, self.lease = self.ctx, None, None
            if ctx:
                ctx.__exit__(None, None, None)

    def get(self):
        with self.lock:
            self.cancel_timer()
            if self.lease is not None and self.lease.poll() is None:
                return self.lease
            self.close()
            key = secrets.token_hex(32)
            scoped_environment(self.port, key, dexter_port=self.dexter_port)
            if self.dexter_port is not None:
                ctx = session(self.port, key, self.profile, dexter_port=self.dexter_port)
            else:
                ctx = session(self.port, key) if self.profile is None else session(self.port, key, self.profile)
            lease = ctx.__enter__()
            self.ctx, self.lease = ctx, lease
            return lease

    def idle(self):
        with self.lock:
            self.cancel_timer()
            if self.ctx is None:
                return
            expected = self.epoch
            def expire():
                with self.lock:
                    if self.ctx and expected == self.epoch:
                        print("\n[空闲] 已超过 90 秒，释放本次 GPU；菜单继续可用。", flush=True)
                        self.close()
            self.timer = threading.Timer(self.idle_seconds, expire)
            self.timer.daemon = True
            self.timer.start()


def doctor(cfg, port):
    from PIL import Image
    from freefall.providers import get_provider
    for f in [PY, CFG, TITAN_DIR / "titan_freefall_runner.py"]:
        if not f.is_file():
            raise RuntimeError(f"缺少文件：{f.name}")
    provider = get_provider(SPEC, cfg)
    if provider.base_url != url(port) or not provider.supports_images:
        raise RuntimeError("视觉模型接口与本机配置不匹配")
    ptr_note = ""
    if dexter_enabled(cfg):
        from freefall.point import pointer_url
        ptr_note = f"；已启用 Dexter-1 0.8B 指针通道 ({pointer_url(cfg.pointer, cfg)})"
    print(f"[离线体检] OFFLINE_OK：模型适配器、安全配置、本机程序均就绪{ptr_note}。未连服务器、未截图。")


NAMES = {"live":"前台实操", "preview":"只看预演", "background":"后台控件"}
MENU = """
  1 前台实操          2 只看预演          3 后台控件
  4 合成图视觉自测    5 本机离线体检      6 设置前台任务步数
  7 释放 GPU          8 查看帮助          9 模型启动参数
  0 退出
  直接输入任务即可执行；纯数字任务可用 /做 空格加任务内容。
"""


def local_browser_task(mode, task):
    # Only direct, recognized commands typed by the owner. Never parse model/page text here.
    if mode != "live":
        return False
    text = re.sub(r"[\s，,。]+", "", task).casefold()
    if text in {"/github", "用chrome打开https://github.com/","用chrome打开https://github.com"}:
        url = "https://github.com/"
    elif re.fullmatch(r"(?:请|帮我)?打开chrome(?:进入|进去|并打开|并进入|打开|去)github(?:主页|首页)?", text):
        url = "https://github.com/"
    elif text in {"打开chrome","帮我打开chrome","请打开chrome"}:
        url = None
    else:
        return False
    candidates = [
        Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
        for name in ("ProgramW6432", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")
        if (base := os.environ.get(name))
    ]
    exe = next((p for p in candidates if p.is_absolute() and p.is_file()), None)
    if exe is None:
        raise RuntimeError("未找到本机 Chrome，未启动 Titan，也未采集桌面")
    subprocess.Popen([str(exe)] + ([url] if url else []), shell=False)
    print("[本机] 已向 Chrome 发出打开请求；没连接 Titan、没截图。", flush=True)
    return True


def workspace_menu(port, cfg, initial="", profile=None, settings_path=None, dexter_port=None):
    values = validate_profile(profile or {})
    ws = Workspace(port, profile=profile, dexter_port=dexter_port)
    mode, turns, target = "preview", values["front_steps"], ""
    retry = None  # 仅保存启动阶段拒绝、还未执行过的本机任务；不落盘。
    print("\nFreefall · Titan 工作台\n默认预演，不移动鼠标。前台/预演会发送屏幕，后台会发送应用上下文；请先收起不希望发给实验组 Titan 的内容。")
    print(MENU)
    describe(values)
    if dexter_port is not None:
        print(f"[指针通道] Dexter-1 0.8B 已启用（本机转发 127.0.0.1:{dexter_port} -> Titan GPU 3:{DEXTER_RP}）")
    if settings_path: print(f"[设置文件] {settings_path}")
    try:
        while True:
            try:
                if initial:
                    value, initial = "/做 " + initial, ""
                else:
                    value = input(f"[{NAMES[mode]}] 输入任务或菜单编号 > ").strip()
            except (EOFError, KeyboardInterrupt):
                print("\n[退出] 正在释放本次连接。")
                break
            if not value:
                continue
            if value in ("0", "/退出"):
                break
            if value in ("8","?","/帮助"):
                print(MENU)
                describe(values)
                print("选择模式后可连续输入独立任务，6 设置 1–200 步；9 修改模型参数。前台双击 Esc 可急停。")
                print("普通点击与输入无需确认；原生规则要求确认的敏感动作默认跳过，不代输 y/n。后台控件可用性取决于应用。")
                print("模型按需连接，90 秒无任务自动释放；有人用卡不会争抢。关闭窗口或按 7 可释放，退出不影响他人。")
                continue
            if value in ("1","2","3"):
                if value == "3":
                    try:
                        name = input(f"后台只操作一个应用。输入进程名（如 notepad），回车{'沿用 '+target if target else '取消'} > ").strip() or target
                    except (EOFError, KeyboardInterrupt):
                        break
                    if not name:
                        print("[模式] 未指定目标，保持原模式。")
                        continue
                    try:
                        native_background_args("", "", name)
                    except ValueError as exc:
                        print(f"[提示] {exc}")
                        continue
                    target = name
                    print(f"[后台目标] {target}，控件支持因应用而异。")
                mode = {"1":"live","2":"preview","3":"background"}[value]
                print(f"[模式] {NAMES[mode]}。直接输入下一项任务；不用重复选择。")
                continue
            if value == "9":
                describe(values)
                print("依次设置，回车沿用；全部通过才保存。改模型参数会释放本工作台的旧租约，下次任务重新加载。")
                print("较大上下文（尤其 1M）未保证装得下，不会主动降档；显卡忙不抢占。")
                new = values.copy()
                try:
                    for k,label in FIELDS.items():
                        ans = input(f"{label} [当前 {values[k]}] > ").strip()
                        if ans: new[k] = ans if k == "reasoning" else int(ans)
                    new = validate_profile(new)
                    if new != values:
                        save_profile(settings_path, new)
                        ws.close()
                        values = new
                        ws.profile = new
                        print("[设置] 已更新；下次连接将使用新参数。")
                    else: print("[设置] 参数未变。")
                except (EOFError, KeyboardInterrupt): print("[设置] 已取消。"); break
                except (ValueError, OSError) as exc: print(f"[设置未更改] {exc}")
                continue
            if value == "6":
                try: n = input(f"前台实操/预演最多执行几步（1–200；当前 {turns}；回车不改）> ").strip()
                except (EOFError, KeyboardInterrupt): break
                if n:
                    try:
                        new = validate_profile(values | {"front_steps": int(n)})
                        save_profile(settings_path, new)
                        values, turns = new, new["front_steps"]
                    except (ValueError, OSError) as exc: print(f"[设置未更改] {exc}")
                print(f"[设置] 当前最多 {turns} 步。")
                continue
            try:
                if value == "7":
                    ws.close()
                    print("[连接] 本次租约已释放；下次任务需要时重新连接。")
                    continue
                if value == "5":
                    doctor(cfg, port)
                    continue
                if value == "4":
                    lease = ws.get()
                    c = config()
                    asyncio.run(vision(c))
                    if dexter_port is not None and dexter_enabled(c):
                        asyncio.run(dexter_vision_check(c))
                else:
                    if value == "/重试":
                        if retry is None:
                            print("[重试] 没有可重试的未执行任务。")
                            continue
                        task_mode, task_target, task = retry
                        print(f"[重试] 仍用原模式：{NAMES[task_mode]}{(' / '+task_target) if task_target else ''}。")
                    else:
                        task_mode, task_target, task = mode, target, value.removeprefix("/做 ").strip()
                    if not task: continue
                    if local_browser_task(task_mode, task):
                        retry = None
                        continue
                    retry = (task_mode, task_target, task)
                    try: lease = ws.get()
                    except Exception:
                        print("[未执行] 尚未启动桌面操作。卡空闲后可输入 /重试，不会自动重试。")
                        raise
                    retry = None  # 从此处起可能已产生副作用，绝不自动或半自动重放。
                    rc = execute(task_mode, task, lease, turns, app=task_target)
                    if sys.stdin.isatty():
                        from freefall.safety.terminal import discard_typeahead
                        discard_typeahead()
                    print(f"[任务] 本次执行返回 {rc}；可继续输入下一项。")
            except (Exception, KeyboardInterrupt) as exc:
                print(f"[任务未完成] {exc or '用户中断'}。工作台仍可用。", flush=True)
                ws.close()
            finally:
                ws.idle()
    finally:
        ws.close()
    return 0

def main():
    args = argparse.ArgumentParser()
    args.add_argument("--mode", choices=["menu","dry-run","settings","probe","preview","live","background"], required=True)
    args.add_argument("--port", type=int, default=17861)
    args.add_argument("--task", default="")
    args.add_argument("--app", default="", help="后台模式的目标应用进程名，如 notepad")
    args.add_argument("--ctx-size", type=int)
    args.add_argument("--reasoning", choices=["off","on","auto"])
    args.add_argument("--reasoning-budget", type=int)
    args.add_argument("--image-max-tokens", type=int)
    args.add_argument("--front-steps", type=int)
    args.add_argument("--no-dexter", action="store_true", help="本次会话禁用 Dexter-1 0.8B 指针通道")
    a = args.parse_args()
    values = validate_profile(load_profile(LAUNCH) | {k:getattr(a,k) for k in DEFAULTS if getattr(a,k) is not None})
    if a.mode == "settings":
        print(f"[设置文件] {LAUNCH}")
        describe(values)
        return 0
    if not 1024 <= a.port <= 65535:
        raise ValueError("Invalid local port")
    key = secrets.token_hex(32)
    scoped_environment(a.port, key)
    cfg = config()
    dexter_port = None
    if dexter_enabled(cfg) and not a.no_dexter:
        dexter_port = a.port + 1
        if not 1024 <= dexter_port <= 65535:
            raise ValueError("Invalid local dexter port")
        scoped_environment(a.port, key, dexter_port=dexter_port)
        cfg = config()
    if a.mode == "menu":
        return workspace_menu(a.port, cfg, a.task.strip(), values, LAUNCH, dexter_port=dexter_port)
    if a.mode == "dry-run":
        doctor(cfg, a.port)
        return 0
    task = a.task.strip()
    if a.mode not in ("probe",):
        print("[隐私] 所选桌面内容将发给实验组 Titan。请收起隐私窗口；前台模式可双击 Esc 急停。")
        if not task:
            task = input("请输入任务（直接回车取消，本次不连接）：").strip()
        if not task:
            return 0
    if local_browser_task(a.mode, task):
        return 0
    if a.mode == "background":
        native_background_args("", task, a.app)  # validate before opening SSH or capturing anything
    describe(values)
    with session(a.port, key, values, dexter_port=dexter_port) as lease:
        if a.mode == "probe":
            asyncio.run(vision(cfg))
            if dexter_port is not None:
                asyncio.run(dexter_vision_check(cfg))
            return 0
        return execute(a.mode, task, lease, values["front_steps"], app=a.app)

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("[中断] 只关闭本次会话。", file=sys.stderr)
        sys.exit(130)
    except Exception as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        sys.exit(2)
