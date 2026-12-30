"""Optional Windows AmphionLive entry. No microphone/screen access in probe mode."""
import argparse
import asyncio
import contextlib
import ctypes
from dataclasses import dataclass
import http.client
import json
import os
from pathlib import Path
import queue
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import wave

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
import fast_tools as ft
import dictation_engine as de
import freefall_titan_client as desk
import hotwords as hw
import hud_bridge as hb
import intent_router as ir
import uia_elements as uia_mod
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

REMOTE = os.environ.get("FF_REMOTE_VOICE_SESSION", "/opt/freefall/voice/voice_session.py")
PORT = 17863
START = dict(type="session.start", mode="delegation", memories=[], voice="",
             greeting=False, playback_feedback=False, prompt_language="zh")
SINGLE_INSTANCE_MUTEX_NAME = "Local\\FreefallSkydiveVoiceSingleInstance"


def show_windows_alert(title: str, message: str, *, icon: int = 0x40) -> None:
    """Show a native Windows MessageBoxW in windowless mode (suppressed when TITAN_NO_MSGBOX=1)."""
    if os.name != "nt" or os.environ.get("TITAN_NO_MSGBOX", "").strip() == "1":
        return
    try:
        ctypes.windll.user32.MessageBoxW(0, str(message), str(title), int(icon))
    except Exception:
        pass


class SingleInstanceGuard:
    """OS-enforced single-instance guard via Win32 named mutex (auto-released even on hard crash)."""

    def __init__(self, name: str = SINGLE_INSTANCE_MUTEX_NAME) -> None:
        self.name = name
        self._handle = None
        self.acquired = False

    def acquire(self) -> bool:
        if os.name != "nt":
            self.acquired = True
            return True
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        k32.CreateMutexW.restype = ctypes.c_void_p
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_bool
        h = k32.CreateMutexW(None, False, self.name)
        err = ctypes.get_last_error()
        if not h:
            self.acquired = False
            return False
        if err == 183:  # ERROR_ALREADY_EXISTS
            k32.CloseHandle(h)
            self._handle = None
            self.acquired = False
            return False
        self._handle = h
        self.acquired = True
        return True

    def release(self) -> None:
        if self._handle and os.name == "nt":
            try:
                k32 = ctypes.WinDLL("kernel32", use_last_error=True)
                k32.CloseHandle.argtypes = [ctypes.c_void_p]
                k32.CloseHandle.restype = ctypes.c_bool
                k32.CloseHandle(self._handle)
            except Exception:
                pass
        self._handle = None
        self.acquired = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


def _voice_active_sessions(key: str) -> int | None:
    conn = None
    try:
        conn = http.client.HTTPConnection("127.0.0.1", PORT, timeout=1.0)
        conn.request("GET", "/status", headers={"Authorization": "Bearer " + key})
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        if resp.status != 200:
            return None
        val = json.loads(body).get("active_sessions")
        return int(val) if val is not None else None
    except Exception:
        return None
    finally:
        if conn is not None:
            conn.close()


async def _wait_voice_slot_free(key: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await asyncio.to_thread(_voice_active_sessions, key) == 0:
            return
        await asyncio.sleep(0.12)


@contextlib.contextmanager
def lease(mode, profile, on_status=None):
    ports = [PORT, desk.RP, desk.DEXTER_RP] if mode == "joint" else [PORT]
    ssh = Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe"
    cmd = [str(ssh), "-T"]
    for option in ("StrictHostKeyChecking=yes", "UpdateHostKeys=no", "BatchMode=yes",
                   "ExitOnForwardFailure=yes", "ForwardAgent=no", "ForwardX11=no",
                   "ServerAliveInterval=10", "ServerAliveCountMax=3", "ConnectTimeout=8"):
        cmd.extend(["-o", option])
    for port in ports:
        desk.check(port)
        cmd.extend(["-L", f"127.0.0.1:{port}:127.0.0.1:{port}"])
    assert mode in ("check", "voice", "joint")
    cmd.extend(["titan", f"/usr/bin/python3 -I -u -B {REMOTE} {mode}"])
    key = secrets.token_hex(32)
    desk.scoped_environment(desk.RP, key, dexter_port=desk.DEXTER_RP)
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         creationflags=subprocess.CREATE_NO_WINDOW, bufsize=0)
    lines = queue.Queue()
    stop = threading.Event()
    ready_reached = threading.Event()
    def _emit_status(tag, text=""):
        if on_status is not None:
            with contextlib.suppress(Exception):
                on_status(tag, text)
    def reader():
        for b in p.stdout:
            line = b.decode("utf8", "replace").strip().replace(key, "***")
            print("[Titan]", line, flush=True)
            lines.put(line)
            if ready_reached.is_set() and line.startswith("STOP "):
                _emit_status("yielded", line)
        lines.put(None)
    def heartbeat():
        while not stop.wait(5):
            try:
                p.stdin.write(b"HEARTBEAT\n")
            except (OSError, ValueError):
                return
    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    try:
        _emit_status("connecting", "正在连接 Titan 双 3090…")
        p.stdin.write((desk.profile_header(profile)+"KEY "+key+"\n").encode("ascii"))
        threading.Thread(target=heartbeat, daemon=True).start()
        started = time.monotonic()
        while time.monotonic() - started < 1100:
            try:
                line = lines.get(timeout=15)
            except queue.Empty:
                elapsed = int(time.monotonic() - started)
                print(f"等待 Titan 加载和预热，已用 {elapsed} 秒。Ctrl+C 退出。")
                _emit_status("prewarming", f"预热四模型中 ({elapsed}s)…")
                continue
            if line is None or line.startswith("STOP "):
                _emit_status("error", line or "连接中断")
                raise RuntimeError("租约未就绪，无桌面操作。")
            if line.startswith("LOADING "):
                _emit_status("prewarming", "预热四模型 (AmphionLive + Qwen4)…")
            elif line == "DEXTER_PREWARMED":
                _emit_status("prewarming", "Dexter 已预热，等待语音就绪…")
            if line == ("CHECK_OK" if mode == "check" else "VOICE_READY"):
                if mode == "joint":
                    desk.models(desk.RP, key)
                    desk.verify_dexter(desk.DEXTER_RP)
                ready_reached.set()
                _emit_status("ready", "静音全双工就绪")
                yield key
                return
        _emit_status("error", "语音服务启动超时")
        raise TimeoutError("语音服务启动超时")
    finally:
        stop.set()
        p.stdin.close()
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            desk.kill_local(p)
        thread.join(2)
        p.stdout.close()


def delegated(event):
    if event.get("type") != "tool_call" or event.get("name") != "delegate":
        return None
    args = event.get("arguments")
    if not isinstance(args, dict):
        return None
    kind, text = args.get("kind", "task"), args.get("text", "")
    if not isinstance(text, str) or kind not in ("task", "interrupt", "cancel"):
        return None
    text = text.strip()
    if kind == "cancel" or text.lower() == "cancel":
        return ("cancel", "")
    if text.lower().startswith("interrupt:"):
        kind, text = "interrupt", text[10:].strip()
    if not text or len(text) > 2000 or any(ord(c) < 32 for c in text):
        return None
    return kind, text


async def send(ws, **frame):
    await ws.send(json.dumps(frame, ensure_ascii=False))


async def notify(ws, header, detail, origin=None):
    frame = dict(type="input.text", role="tool", text=header + "\n" + detail)
    if type(origin) is int and origin >= 0:
        frame["tool_call_frame"] = origin
    await send(ws, **frame)


async def notify_tool(ws, name, status, detail, origin=None):
    payload = json.dumps({"tool": name, "status": status, "detail": detail}, ensure_ascii=False)
    frame = dict(type="input.text", role="tool", text=payload)
    if type(origin) is int and origin >= 0:
        frame["tool_call_frame"] = origin
    await send(ws, **frame)


@contextlib.asynccontextmanager
async def connected(key, *, fast_tools=True):
    async with connect(f"ws://127.0.0.1:{PORT}/", proxy=None, compression=None,
                       additional_headers={"Authorization": "Bearer "+key},
                       open_timeout=10, close_timeout=2, max_size=4*1024*1024) as ws:
        start_msg = dict(START)
        if fast_tools:
            start_msg["session_tools"] = ft.SESSION_TOOLS
        await send(ws, **start_msg)
        response = json.loads(await asyncio.wait_for(ws.recv(), 50))
        if response.get("type") != "session.ready" or response.get("mode") != "delegation":
            raise RuntimeError("语音服务协议不匹配：" + str(response.get("type")))
        asr_tag = "实时字幕已启" if response.get("user_asr") else "无字幕"
        idle_tag = "空闲休眠已启" if response.get("idle_pause") else "常驻帧"
        ft_tag = f"快通道({len(ft.SESSION_TOOLS)}工具)" if fast_tools else "纯委派"
        print(f"AMPHION_READY · 静音全双工中文委派 · 16 kHz 输入 · {asr_tag} · {idle_tag} · {ft_tag}")
        try:
            yield ws
        finally:
            with contextlib.suppress(Exception):
                await send(ws, type="session.end")


async def synthetic_desktop(task):
    """Feed the actual delegated text to a one-turn Freefall brain with no OS input backend."""
    import io
    from PIL import Image, ImageDraw, ImageFont
    from freefall import brain
    from freefall.act.executor import Executor
    from freefall.act.quartz import DryRunBackend
    from freefall.brain.loop import BrainConfig
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock
    from freefall.commands import parse_line
    from freefall.providers import get_provider
    from freefall.safety import KillSwitch, SafetyGate
    from freefall.tasks import TaskStore
    from freefall.telemetry import Telemetry
    from freefall.types import DisplayGeometry, Frame
    import titan_freefall_frontend as frontend
    import titan_freefall_runner as runner
    frontend.install(runner.auto_allow)
    im = Image.new("RGB", (1280, 800), "#eef2f6")
    draw = ImageDraw.Draw(im)
    for x, title in [(100,"Calculator"),(500,"Notepad"),(900,"Paint")]:
        draw.rounded_rectangle((x,300,x+280,500),radius=18,fill="#24579b")
        draw.text((x+140,400),title,font=ImageFont.load_default(size=36),anchor="mm")
    image = io.BytesIO()
    im.save(image,format="JPEG",quality=80)
    clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=2)
    ring.push(Frame(image.getvalue(),1280,800,clock.now(),display=DisplayGeometry(1,0,0,2560,1600,1.,True)))
    tasks = TaskStore(":memory:",session="voice-probe")
    prev_dyn = os.environ.get("TITAN_DYNAMIC_THINK")
    os.environ["TITAN_DYNAMIC_THINK"] = "1"
    try:
        b = brain.Brain(provider=get_provider(desk.SPEC, desk.config()), decider=None, ring=ring,
                executor=Executor(DryRunBackend(),clock,ks,live=False),clock=clock,killswitch=ks,
                gate=SafetyGate(None,live=False,platform="windows",mode="off",confirmations=False),
                tasks=tasks,telemetry=Telemetry(ROOT/"runs",clock,enabled=False),
                config=BrainConfig(dry_run=True,coordinate_space="pixels",max_turns=1))
        result = await b.run(task + " 在这张模拟的应用选择器中，只输出一行 click X Y 单击对应应用按钮的中心。")
        for timing in result.timings:
            cmd = parse_line(timing.command,width=1280,height=800)
            if (getattr(cmd,"verb",None) in ("click","double") and timing.extra.get("verdict")=="allow"
                    and 500 <= cmd.args["x"] <= 780 and 300 <= cmd.args["y"] <= 500):
                print("FREEFALL_OK · 语音委派 → Qwen4 → 模拟记事本按钮命中")
                return
        raise RuntimeError(f"模拟桌面未命中目标，Freefall 状态 {result.status}")
    finally:
        if prev_dyn is None:
            os.environ.pop("TITAN_DYNAMIC_THINK", None)
        else:
            os.environ["TITAN_DYNAMIC_THINK"] = prev_dyn
        tasks.close()


async def dynamic_think_kv_check(cfg):
    """Verify System 1 (budget=0) and System 2 (budget=96) share the same cached system KV prefix."""
    import io
    from PIL import Image, ImageDraw
    from freefall.providers import get_provider
    from freefall.providers.base import Message
    from freefall.types import DisplayGeometry, Frame
    import titan_freefall_frontend as frontend
    import titan_freefall_runner as runner

    frontend.install(runner.auto_allow)
    prev_dyn = os.environ.get("TITAN_DYNAMIC_THINK")
    os.environ["TITAN_DYNAMIC_THINK"] = "1"
    try:
        prov = get_provider(desk.SPEC, cfg)
        sys_prompt = "You are Freefall, a Windows desktop agent. Reply with one command line ONLY.\n" + (
            "Rule: act directly on clear targets and never repeat failed actions.\n" * 60
        )
        def _frame(color):
            im = Image.new("RGB", (1280, 800), "#eef2f6")
            d = ImageDraw.Draw(im)
            d.rounded_rectangle((500, 300, 780, 500), radius=18, fill=color)
            buf = io.BytesIO()
            im.save(buf, format="JPEG", quality=80)
            return Frame(buf.getvalue(), 1280, 800, 0.1, display=DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True))

        async def _ask(route, color, user_text):
            prov._titan_turn_route = route
            chunks = []
            t0 = time.perf_counter()
            async for ch in prov.stream(
                [Message("system", sys_prompt), Message("user", user_text)],
                images=[_frame(color)],
                max_tokens=160,
            ):
                chunks.append(ch)
            ms = round((time.perf_counter() - t0) * 1000)
            pt = prov.timing
            return (
                "".join(chunks).strip(),
                ms,
                getattr(pt, "input_tokens", None),
                getattr(pt, "_titan_cached_tokens", None),
                getattr(pt, "_titan_reasoning_chars", 0),
            )

        _, ms1, in1, c1, r1 = await _ask(("fast", 0, "probe_cold"), "#24579b", "Click the blue box center: click X Y")
        txt2, ms2, in2, c2, r2 = await _ask(("fast", 0, "probe_s1"), "#2b6cb0", "Now click the box center: click X Y")
        txt3, ms3, in3, c3, r3 = await _ask(("think", 96, "probe_s2"), "#1e4e8c", "Previous click missed; rethink briefly and output click X Y")
        if r2 != 0:
            raise RuntimeError(f"System 1 未跳过思考: reason_chars={r2}")
        if not c2 or c2 < 500 or not c3 or c3 < 500:
            raise RuntimeError(f"静态前缀 KV 缓存未命中: c2={c2}, c3={c3}")
        if r3 <= 0 or not txt2 or not txt3:
            raise RuntimeError(f"System 2 未触发短思考或空输出: r3={r3}, txt2={txt2!r}, txt3={txt3!r}")
        print(
            f"[动态路由自测] DYNAMIC_THINK_OK | S1(warm): {ms2} ms cached={c2}/{in2} reason={r2} | "
            f"S2(96): {ms3} ms cached={c3}/{in3} reason={r3}ch (cold={ms1} ms, c1={c1}/{in1})",
            flush=True,
        )
    finally:
        if prev_dyn is None:
            os.environ.pop("TITAN_DYNAMIC_THINK", None)
        else:
            os.environ["TITAN_DYNAMIC_THINK"] = prev_dyn


def _load_wav16k(path):
    with wave.open(str(path), "rb") as f:
        assert (f.getframerate(), f.getnchannels(), f.getsampwidth()) == (16000, 1, 2)
        return bytes(16000) + f.readframes(f.getnframes())


async def _probe_turn(ws, wav_path, *, expect_fast=False, joint=False):
    audio = _load_wav16k(wav_path)
    async def feed():
        offset = 0
        while True:
            await ws.send(audio[offset:offset+2560].ljust(2560, b"\0"))
            offset += 2560
            await asyncio.sleep(.08)
    feeder = asyncio.create_task(feed())
    captions = []
    live_cap = ""
    try:
        async with asyncio.timeout(48):
            async for packet in ws:
                if isinstance(packet, bytes):
                    continue
                ev = json.loads(packet)
                kind = ev["type"]
                if kind == "error":
                    raise RuntimeError("语音服务报告错误: " + str(ev.get("message", "")))
                if kind == "user.text":
                    if ev.get("final"):
                        txt = (ev.get("text") or live_cap).strip()
                        live_cap = ""
                        if txt:
                            captions.append(txt)
                            print("合成测试字幕", txt, flush=True)
                    else:
                        live_cap += ev.get("delta") or ""
                elif kind == "reply.done":
                    txt = str(ev.get("text", "")).strip()
                    if txt:
                        print("合成测试短提示", txt[:120], flush=True)
                elif kind == "tool_call":
                    fast = ft.parse_fast_call(ev)
                    if fast is not None:
                        fname, fargs = fast
                        status, detail = ft.execute_fast_tool(fname, fargs, live=False)
                        print(f"合成测试快通道 {fname}({fargs}) -> {status}: {detail}", flush=True)
                        await notify_tool(ws, fname, status, detail, origin=ev.get("frame"))
                        cap_info = captions[-1] if captions else (live_cap.strip() or "未捕获字幕")
                        return ("fast", fname, fargs, cap_info, None)
                    call = delegated(ev)
                    if call:
                        src = ev.get("delegate_text_source") or "model"
                        print(f"合成测试委派 [{src}]", call, flush=True)
                        if call[0] != "task" or not any(w in call[1].lower() for w in ("记事本","notepad")):
                            raise RuntimeError("委派内容不匹配")
                        if joint:
                            await synthetic_desktop(call[1])
                        await notify(ws, "result done", "仅完成模拟预演，未打开真实应用。", origin=ev.get("frame"))
                        cap_info = captions[-1] if captions else (live_cap.strip() or "未捕获字幕")
                        return ("delegate", call[1], src, cap_info, ev.get("frame"))
            raise RuntimeError("没有收到有效的语音工具调用")
    finally:
        feeder.cancel()
        await asyncio.gather(feeder, return_exceptions=True)


async def probe(ws, joint, *, fast_tools=True):
    visual_wav = ROOT / "tests/amphion_visual_click.wav"
    res1 = await _probe_turn(ws, ROOT / "tests/amphion_open_notepad.wav", expect_fast=fast_tools, joint=joint)
    if res1[0] == "fast":
        _, fname, fargs, cap1, _ = res1
        print(f"FAST_TOOL_OK · 快通道命中 {fname}({fargs}) · 实时字幕={cap1}", flush=True)
        if visual_wav.is_file():
            res2 = await _probe_turn(ws, visual_wav, expect_fast=False, joint=joint)
            if res2[0] != "delegate":
                raise RuntimeError(f"视觉任务误走快通道：{res2[1]}")
            _, dtext, dsrc, cap2, _ = res2
            print(f"AMPHION_OK · 双轨验证通过 · 精听来源={dsrc} · 委派={dtext} · 实时字幕={cap2}", flush=True)
        else:
            if joint:
                await synthetic_desktop("请帮我在电脑上打开记事本。")
            print(f"AMPHION_OK · 静音全双工快通道通过 · 实时字幕={cap1}", flush=True)
    else:
        _, dtext, dsrc, cap1, _ = res1
        print(f"AMPHION_OK · 静音全双工委派正确 · 精听来源={dsrc} · 实时字幕={cap1}", flush=True)
    if joint:
        cfg = desk.config()
        await dynamic_think_kv_check(cfg)
        await desk.vision(cfg)
        await desk.dexter_vision_check(cfg)


HOT_PROTO_PREFIX = "\x1eHOTJSON "


class HotWorkerError(RuntimeError):
    """Raised when the persistent hot FocusBrain worker fails and caller should fall back to cold launch."""


class HotBrainClient:
    """Manages one persistent hot_brain_worker.py process with in-memory stop/steer & automatic fallback."""

    def __init__(self, *, hud=None, worker_script: Path | None = None, ack_timeout: float = 2.0) -> None:
        self.hud = hud
        self.worker_script = worker_script or (HERE / "hot_brain_worker.py")
        self.ack_timeout = float(ack_timeout)
        self.proc: asyncio.subprocess.Process | None = None
        self._pump_task: asyncio.Task | None = None
        self._start_lock = asyncio.Lock()
        self._ready = asyncio.Event()
        self._closed = False
        self.ready_meta: dict = {}
        self.active_job_id: str | None = None
        self._ack_fut: asyncio.Future | None = None
        self._done_fut: asyncio.Future | None = None
        self._seq = 0

    def is_alive(self) -> bool:
        return self.proc is not None and self.proc.returncode is None

    def is_ready(self) -> bool:
        return not self._closed and self.is_alive() and self._ready.is_set()

    def has_active_job(self) -> bool:
        return bool(self.active_job_id) and self.is_alive()

    async def start(self, *, wait_ready: bool = False, ready_timeout: float = 12.0) -> bool:
        if self._closed or not self.worker_script.is_file():
            return False
        async with self._start_lock:
            if not self.is_alive():
                self._ready.clear()
                self.ready_meta = {}
                env = dict(os.environ, TITAN_DYNAMIC_THINK="1", TITAN_HOT_WORKER="1")
                if self.hud is not None:
                    env.update(self.hud.child_env())
                argv = [
                    str(desk.PY), "-I", "-B", "-u", "-X", "utf8",
                    str(self.worker_script),
                    "--config", str(desk.CFG),
                    "--provider", desk.SPEC,
                    "--decider", "local",
                ]
                self.proc = await asyncio.create_subprocess_exec(
                    *argv,
                    cwd=ROOT,
                    env=env,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self._pump_task = asyncio.create_task(self._pump())
        if wait_ready:
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=ready_timeout)
                return self.is_ready()
            except asyncio.TimeoutError:
                return False
        return True

    async def _pump(self) -> None:
        proc = self.proc
        if proc is None or proc.stdout is None:
            return
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").rstrip("\r\n")
                if line.startswith(HOT_PROTO_PREFIX):
                    try:
                        msg = json.loads(line[len(HOT_PROTO_PREFIX):])
                    except ValueError:
                        continue
                    self._handle_proto(msg)
                elif line:
                    print("[Freefall]", line, flush=True)
        except Exception:
            pass
        finally:
            self._ready.clear()
            err = HotWorkerError("hot worker exited unexpectedly")
            for fut in (self._ack_fut, self._done_fut):
                if fut is not None and not fut.done():
                    fut.set_exception(err)

    def _handle_proto(self, msg: dict) -> None:
        mtype = msg.get("type")
        if mtype == "ready":
            self.ready_meta = msg
            self._ready.set()
        elif mtype == "ack":
            if self._ack_fut is not None and not self._ack_fut.done() and msg.get("job_id") == self.active_job_id:
                self._ack_fut.set_result(msg)
        elif mtype == "done":
            if self._done_fut is not None and not self._done_fut.done() and msg.get("job_id") == self.active_job_id:
                self._done_fut.set_result(msg)
        elif mtype == "error":
            if self._done_fut is not None and not self._done_fut.done() and (
                not msg.get("job_id") or msg.get("job_id") == self.active_job_id
            ):
                self._done_fut.set_exception(HotWorkerError(str(msg.get("message") or "worker error")))

    def _write_json(self, payload: dict) -> bool:
        if not self.is_alive() or self.proc is None or self.proc.stdin is None:
            return False
        try:
            data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
            self.proc.stdin.write(data)
            return True
        except Exception:
            return False

    def steer(self, text: str, *, mode: str = "interrupt", goal_spec: ir.GoalSpec | None = None) -> bool:
        if not self.has_active_job():
            return False
        payload = {"type": "steer", "job_id": self.active_job_id, "text": text, "mode": mode}
        if goal_spec is not None:
            payload["goal_spec"] = goal_spec.to_dict()
        return self._write_json(payload)

    def stop_active_job(self) -> bool:
        if not self.has_active_job():
            return False
        return self._write_json({"type": "stop", "job_id": self.active_job_id})

    async def run_task(
        self,
        *,
        text: str,
        live: bool,
        max_turns: int,
        source: str,
        abort: asyncio.Event,
        prev_task: str = "",
        goal_spec: ir.GoalSpec | None = None,
    ) -> dict:
        if not self.is_ready():
            raise HotWorkerError("hot worker not ready")
        loop = asyncio.get_running_loop()
        self._seq += 1
        job_id = f"hw_{self._seq}"
        self.active_job_id = job_id
        self._ack_fut = loop.create_future()
        self._done_fut = loop.create_future()

        run_msg = {
            "type": "run",
            "job_id": job_id,
            "text": text,
            "live": bool(live),
            "max_turns": int(max_turns),
            "source": str(source or "model"),
            "prev_task": str(prev_task or ""),
        }
        if goal_spec is not None:
            run_msg["goal_spec"] = goal_spec.to_dict()
        if not self._write_json(run_msg):
            self.active_job_id = None
            raise HotWorkerError("failed to write run command to hot worker")
        with contextlib.suppress(Exception):
            await self.proc.stdin.drain()

        async def _watch_abort():
            await abort.wait()
            if self.stop_active_job() and self.proc is not None and self.proc.stdin is not None:
                with contextlib.suppress(Exception):
                    await self.proc.stdin.drain()

        abort_watcher = asyncio.create_task(_watch_abort())
        try:
            try:
                await asyncio.wait_for(self._ack_fut, timeout=self.ack_timeout)
            except asyncio.TimeoutError as exc:
                raise HotWorkerError(f"hot worker ack timeout ({self.ack_timeout}s)") from exc
            result = await self._done_fut
            return result
        finally:
            abort_watcher.cancel()
            await asyncio.gather(abort_watcher, return_exceptions=True)
            self.active_job_id = None
            self._ack_fut = None
            self._done_fut = None

    async def restart(self) -> bool:
        if self._closed:
            return False
        await self._terminate_proc()
        return await self.start(wait_ready=True, ready_timeout=12.0)

    async def _terminate_proc(self) -> None:
        proc = self.proc
        self.proc = None
        self._ready.clear()
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.write(b'{"type":"shutdown"}\n')
                    await proc.stdin.drain()
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                with contextlib.suppress(Exception):
                    proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
        if self._pump_task is not None and not self._pump_task.done():
            self._pump_task.cancel()
            await asyncio.gather(self._pump_task, return_exceptions=True)
        self._pump_task = None

    async def aclose(self) -> None:
        self._closed = True
        await self._terminate_proc()


class Desktop:
    def __init__(
        self,
        ws,
        live,
        turns,
        hud=None,
        *,
        fast_tools=True,
        dictation=None,
        hot_worker=None,
        router: ir.IntentRouter | None = None,
    ):
        self.ws, self.live, self.turns = ws, live, turns
        self.hud = hud
        self.fast_tools = bool(fast_tools)
        self.hot_worker: HotBrainClient | None = hot_worker
        self.router: ir.IntentRouter = router if router is not None else ir.IntentRouter()
        self.dictation: de.DictationController = dictation if dictation is not None else de.DictationController(
            injector=(de.Win32SendInputInjector() if live else de.DryRunTextInjector())
        )
        self.state: str = "IDLE"  # IDLE | VISUAL_AGENT | DICTATION
        self.job = self.abort = None
        self.active_task_text: str = ""
        self.steer_file = None
        self.last_caption = ""
        self.completed_jobs = 0
        self.last_job_done_t = 0.0
        self.last_job_code = ""
        self.recent_tasks: list[tuple[str, str, str]] = []
        self.seen = set()

    def _prev_task_summary(self) -> str:
        if not self.recent_tasks:
            return ""
        parts = []
        for t_txt, t_code, t_sum in self.recent_tasks[-2:]:
            s = f"[{t_code}] {t_txt[:90]}"
            if t_sum:
                s += f" ({t_sum[:60]})"
            parts.append(s)
        return " | ".join(parts)

    def _sync_injector_mode(self):
        if isinstance(self.dictation.injector, (de.Win32SendInputInjector, de.DryRunTextInjector)):
            want_live = bool(self.live)
            is_live = isinstance(self.dictation.injector, de.Win32SendInputInjector)
            if want_live != is_live:
                self.dictation.injector = de.Win32SendInputInjector() if want_live else de.DryRunTextInjector()

    def _mode_str(self):
        return "live" if self.live else "preview"

    async def enter_dictation(self, initial_text: str = "", *, require_editable: bool = True) -> bool:
        self._sync_injector_mode()
        if self.job and not self.job.done():
            await self.stop()
        ok, info = self.dictation.enter(require_editable=require_editable)
        if not ok:
            print(f"[听写直通/未进入] {info}", flush=True)
            if self.hud is not None:
                await self.hud.emit_notice("未能进入听写模式", info, level="warn", ttl_ms=3200)
            return False
        self.state = "DICTATION"
        print(f"[听写直通/已锁定] hwnd={self.dictation.locked_hwnd} title={info!r} live={self.live}", flush=True)
        if self.hud is not None:
            await self.hud.emit_state(
                "dictating",
                f"听写直通 · {info[:14]}" if info else "听写直通 · 鼠标已锁",
                subtitle="边说边打中 · 独立说「发送消息 / 撤销上一句 / 退出听写」",
                mode=self._mode_str(),
                route="dictating",
            )
            await self.hud.emit_notice("已进入听写直通态", f"鼠标已锁死，流式灌字至「{info[:26]}」", level="info", ttl_ms=2600)
            await self.hud.emit_chime("start")
        with contextlib.suppress(Exception):
            await notify(self.ws, "progress", "已进入听写直通模式（请保持静默，不要重复调用 delegate）")
        if initial_text.strip():
            self.dictation.on_final(initial_text.strip())
        return True

    async def exit_dictation(self, reason: str = "user_exit", *, notify_hud: bool = True) -> None:
        if self.state != "DICTATION" and not self.dictation.active:
            return
        self.dictation.exit(reason)
        self.state = "IDLE"
        print(f"[听写直通/已退出] reason={reason}", flush=True)
        if notify_hud and self.hud is not None:
            await self.hud.emit_state("listening", "聆听中", mode=self._mode_str())
            if reason.startswith("window_changed") or reason == "password_field":
                msg = "检测到密码框，已安全熔断停写" if reason == "password_field" else "前台窗口已切换，已自动停止听写"
                await self.hud.emit_notice("听写安全熔断", msg, level="warn", ttl_ms=3400)
            await self.hud.emit_chime("stop")
        with contextlib.suppress(Exception):
            await notify(self.ws, "progress", f"已退出听写直通模式（{reason}）")

    async def handle_dictation_delta(self, delta: str) -> None:
        if self.state != "DICTATION":
            return
        out = await asyncio.to_thread(self.dictation.on_delta, delta)
        if out.kind == "fuse_tripped":
            await self.exit_dictation(out.detail, notify_hud=True)

    async def handle_dictation_final(self, text: str, utterance_id: int | None = None) -> None:
        if self.state != "DICTATION":
            return
        out = await asyncio.to_thread(self.dictation.on_final, text, utterance_id)
        if out.kind == "fuse_tripped":
            await self.exit_dictation(out.detail, notify_hud=True)
            return
        if out.kind == "command":
            if out.detail == "exit":
                await self.exit_dictation("voice_exit", notify_hud=True)
            elif out.detail == "visual_handoff" and out.handoff_text:
                await self.exit_dictation("visual_handoff", notify_hud=False)
                self.abort = asyncio.Event()
                self.state = "VISUAL_AGENT"
                self.job = asyncio.create_task(self.execute(out.handoff_text, origin=None, source="dictation_handoff"))
            elif out.detail == "sent_enter" and self.hud is not None:
                await self.hud.emit_notice("已发送", "已执行回车发送", level="info", ttl_ms=1800)
                await self.hud.emit_chime("done")
            elif out.detail == "undo_last" and self.hud is not None:
                await self.hud.emit_notice("已撤销上一句", f"回退 {out.backspaces} 字", level="info", ttl_ms=1800)

    async def handle_dictation_refined(self, utterance_id: int, refined_text: str) -> None:
        if self.state != "DICTATION":
            return
        out = await asyncio.to_thread(self.dictation.on_refined, utterance_id, refined_text)
        if out.kind == "fuse_tripped":
            await self.exit_dictation(out.detail, notify_hud=True)
        elif out.kind == "refined":
            print(f"[听写/局部精听纠偏] bs={out.backspaces} {out.old_text!r} -> {out.new_text!r}", flush=True)
            if self.hud is not None:
                await self.hud.emit_notice("听写原地纠偏", f"「{out.old_text[:20]}」→「{out.new_text[:24]}」", level="info", ttl_ms=2000)

    async def stop(self):
        if self.state == "DICTATION" or self.dictation.active:
            await self.exit_dictation("stop", notify_hud=True)
        if self.job and not self.job.done():
            self.abort.set()
            if self.hot_worker is not None and self.hot_worker.has_active_job():
                self.hot_worker.stop_active_job()
            await self.job
            self.state = "IDLE"
            if self.hud is not None:
                await self.hud.emit_chime("stop")
                await self.hud.emit_state("listening", "已停止，等待指令", mode=self._mode_str())

    def _can_steer_active_job(self) -> bool:
        return bool(
            (self.hot_worker is not None and self.hot_worker.has_active_job())
            or (self.steer_file is not None and self.steer_file.parent.is_dir())
        )

    def _push_steer(self, text, frame, *, mode: str = "interrupt", goal_spec: ir.GoalSpec | None = None):
        if self.hot_worker is not None and self.hot_worker.has_active_job():
            if self.hot_worker.steer(text, mode=mode, goal_spec=goal_spec):
                return True
        if self.steer_file is None or not self.steer_file.parent.is_dir():
            return False
        rec = {"text": text, "frame": frame, "mode": mode, "ts": time.time()}
        if goal_spec is not None:
            rec["goal_spec"] = goal_spec.to_dict()
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with self.steer_file.open("a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
        return True

    async def route_and_dispatch(
        self,
        utterance: str,
        *,
        origin=None,
        source: str = "model",
        protocol_kind: str = "task",
        explicit_typed: bool = False,
    ) -> bool:
        """Single semantic routing entry driven by stateless IntentRouter(slot 1) + GoalSpec (zero NL regexes)."""
        clean = hw.apply_hotwords(" ".join(str(utterance or "").split()).strip())
        if not clean:
            return False
        if explicit_typed and (self.state == "DICTATION" or self.dictation.active):
            await self.exit_dictation("manual_submit", notify_hud=False)
        elif self.state == "DICTATION" and self.dictation.active:
            print(f"[听写直通/忽略委派] 听写态由本地直通处理：{clean!r}", flush=True)
            return True

        running = bool(self.job and not self.job.done())
        cur_state = "VISUAL_AGENT" if running else "IDLE"
        if not running and self.hud is not None and hasattr(self.hud, "emit_state"):
            await self.hud.emit_state(
                "routing",
                f"意图判断：{clean[:18]}",
                subtitle=clean,
                mode=self._mode_str(),
                route="router",
            )
        decision = await self.router.route(
            utterance=clean,
            state=cur_state,
            active_task=self.active_task_text if running else "",
            recent_tasks=self.recent_tasks,
        )
        # Re-evaluate live job status AFTER async router call (600-1300 ms) so a job that
        # finished mid-route never drops the new command and a newly started job never overlaps.
        running = bool(self.job and not self.job.done())
        intent = decision.intent
        if explicit_typed and intent == "ignore":
            intent = "redirect" if running else "new_task"
            decision = ir.RouteDecision(
                intent=intent,
                goal_type=decision.goal_type,
                complexity=decision.complexity,
                task=clean,
                latency_ms=decision.latency_ms,
                cached_tokens=decision.cached_tokens,
                raw_source=decision.raw_source,
            )

        if decision.raw_source == "llm":
            print(
                f"[语义路由/{decision.latency_ms}ms/kv={decision.cached_tokens}] "
                f"intent={intent} goal={decision.goal_type} cx={decision.complexity} task={decision.task!r}",
                flush=True,
            )

        if intent == "ignore":
            print(f"[语义路由/忽略] {clean!r}", flush=True)
            if not running and self.hud is not None and hasattr(self.hud, "emit_state"):
                await self.hud.emit_state("listening", "聆听中", mode=self._mode_str())
            if origin is not None:
                with contextlib.suppress(Exception):
                    await notify(self.ws, "result done", "未检测到明确电脑操作指令，已忽略。", origin=origin)
            return False

        if intent == "cancel":
            await self.stop()
            return True

        if intent == "enter_dictation":
            init_body = decision.task.strip()
            snap = await asyncio.to_thread(self.dictation.focus_probe)
            if snap.editable and not snap.is_password:
                entered = await self.enter_dictation(initial_text=init_body, require_editable=True)
                if entered:
                    return True
            spec = ir.GoalSpec(
                text=decision.task or clean,
                goal_type="dictate",
                complexity=decision.complexity,
                source=source,
            ).normalized()
            if running:
                await self.stop()
            self.abort = asyncio.Event()
            self.state = "VISUAL_AGENT"
            self.active_task_text = spec.text
            self.job = asyncio.create_task(self.execute(spec.text, origin=origin, source=source, goal_spec=spec))
            return True

        spec = decision.to_goal_spec(source=source)
        target_text = spec.text or clean

        if running:
            steer_mode = "append" if intent == "append" else "interrupt"
            if self._can_steer_active_job() and self._push_steer(target_text, origin, mode=steer_mode, goal_spec=spec):
                tag = "追加/Append" if steer_mode == "append" else "改口/热转向"
                prefix = "胶囊" if explicit_typed else "语音"
                print(f"[{prefix}{tag}/{source}] -> {target_text}", flush=True)
                if steer_mode != "append":
                    self.active_task_text = target_text
                if self.hud is not None:
                    if steer_mode == "append":
                        await self.hud.emit_notice("已追加后续任务", target_text[:80], level="info", ttl_ms=2400)
                    else:
                        title_prefix = "精听转向·" if source == "qwen_asr" else "热转向："
                        if source == "qwen_asr":
                            await self.hud.emit_caption(f"精听转向：{target_text}", final=True)
                        await self.hud.emit_state(
                            "steered",
                            title_prefix + target_text[:22],
                            subtitle=f"[{source}] {target_text}",
                            mode=self._mode_str(),
                            route="think",
                        )
                        await self.hud.emit_chime("steer")
                msg = (
                    f"已追加后续任务（当前步完成后衔接）：{target_text}"
                    if steer_mode == "append"
                    else f"已实时转向新要求：{target_text}"
                )
                with contextlib.suppress(Exception):
                    await notify(self.ws, "progress", msg, origin=origin)
                return True
            if protocol_kind == "interrupt" or explicit_typed:
                await self.stop()
            else:
                with contextlib.suppress(Exception):
                    await notify(self.ws, "progress", "上一项仍在执行，没有启动第二项。请先取消。", origin=origin)
                return True

        self.abort = asyncio.Event()
        self.state = "VISUAL_AGENT"
        self.active_task_text = target_text
        self.job = asyncio.create_task(self.execute(target_text, origin=origin, source=source, goal_spec=spec))
        if explicit_typed:
            with contextlib.suppress(Exception):
                await notify(self.ws, "progress", f"用户已手动下发桌面任务（执行中，可随时语音改口或喊停）：{target_text}")
        return True

    async def submit_text(self, text):
        await self.route_and_dispatch(text, origin=None, source="typed", protocol_kind="interrupt", explicit_typed=True)

    async def handle_fast_tool(self, event):
        frame = event.get("frame")
        parsed = ft.parse_fast_call(event)
        if parsed is None:
            name = str(event.get("name", "unknown"))
            print(f"[快通道/拒绝] 参数未通过白名单校验：{name}", flush=True)
            if self.hud is not None:
                await self.hud.emit_notice("快通道拦截", f"参数不在本地安全白名单内：{name}", level="blocked")
            await notify_tool(self.ws, name, "failed", "参数不在本地安全白名单内，已拒绝。", origin=frame)
            return
        name, args = parsed
        status, detail = await asyncio.to_thread(ft.execute_fast_tool, name, args, live=self.live)
        print(f"[快通道/{status}] {name}({args}) -> {detail}", flush=True)
        if self.hud is not None:
            await self.hud.emit_state("fast_tool", f"快通道：{name}", subtitle=detail, mode=self._mode_str())
            await self.hud.emit_notice(f"快通道 ({name})", detail, level="info" if status == "done" else "warn", ttl_ms=2600)
            await self.hud.emit_chime("done" if status == "done" else "stop")
        with contextlib.suppress(Exception):
            await notify_tool(self.ws, name, status, detail, origin=frame)

    async def submit(self, event) -> bool:
        frame = event.get("frame")
        if type(frame) is not int or frame in self.seen:
            return False
        if ft.is_fast_tool(event):
            self.seen.add(frame)
            if not self.fast_tools:
                name = str(event.get("name", "unknown"))
                print(f"[语音/忽略快通道] 当前为纯委派模式，已拒绝快工具调用：{name}({event.get('arguments')})", flush=True)
                with contextlib.suppress(Exception):
                    await notify_tool(self.ws, name, "failed", "当前未启用该前端工具，请改用 delegate 委派给桌面助手。", origin=frame)
                return False
            await self.handle_fast_tool(event)
            return True
        call = delegated(event)
        if not call:
            print(f"[语音/忽略工具] name={event.get('name')!r} args={event.get('arguments')!r} frame={frame}", flush=True)
            return False
        self.seen.add(frame)
        kind, text = call
        src = event.get("delegate_text_source") or "model"
        if kind == "cancel":
            await self.stop()
            return True
        text = hw.apply_hotwords(text)
        return await self.route_and_dispatch(text, origin=frame, source=src, protocol_kind=kind, explicit_typed=False)

    async def _execute_cold(self, text, source, *, prev_task: str = "", goal_spec: ir.GoalSpec | None = None):
        (ROOT / "runs").mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT/"runs", prefix="voice-") as folder:
            stop = Path(folder)/"stop"
            self.steer_file = stop.with_name("steer.jsonl")
            env = dict(os.environ, TITAN_VOICE_STOP=str(stop), TITAN_DYNAMIC_THINK="1", TITAN_VOICE_SOURCE=source)
            if prev_task:
                env["TITAN_PREV_TASK"] = prev_task
            if goal_spec is not None:
                env["TITAN_GOAL_SPEC"] = goal_spec.to_json()
            if self.hud is not None:
                env.update(self.hud.child_env())
            argv = [str(desk.PY), "-I","-B","-u","-X","utf8",str(HERE/"titan_freefall_runner.py"),
                    "run","--config",str(desk.CFG),"--provider",desk.SPEC,"--decider","local",
                    "--text="+text,"--max-turns",str(self.turns)]
            argv += ["--live","--yes-live"] if self.live else ["--dry-run"]
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            async def _pump_child():
                if proc.stdout is None:
                    return
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", "replace").rstrip()
                    if line:
                        print("[Freefall]", line, flush=True)
            pump = asyncio.create_task(_pump_child())
            try:
                while proc.returncode is None:
                    if self.abort.is_set():
                        stop.touch()
                        try:
                            await asyncio.wait_for(proc.wait(), 5)
                        except asyncio.TimeoutError:
                            proc.terminate()
                        break
                    await asyncio.sleep(.05)
                rc = await proc.wait()
            finally:
                self.steer_file = None
                if proc.returncode is None:
                    proc.terminate()
                    await proc.wait()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(pump, 2.0)
                if not pump.done():
                    pump.cancel()
                    await asyncio.gather(pump, return_exceptions=True)
            status_file = stop.with_name("status")
            summary_file = stop.with_name("summary")
            handover_file = stop.with_name("handover")
            status = status_file.read_text(encoding="ascii").strip() if status_file.exists() else "unknown"
            summary = summary_file.read_text(encoding="utf-8").strip()[:400] if summary_file.exists() else ""
            handover = handover_file.read_text(encoding="ascii").strip() if handover_file.exists() else ""
            return rc, status, summary, handover

    async def execute(self, text, origin=None, source="model", goal_spec: ir.GoalSpec | None = None):
        print(f"[语音委派/{source}]", text, flush=True)
        raw_cap = self.last_caption.strip()
        self.last_caption = ""
        self.active_task_text = text
        if self.hud is not None:
            if source == "qwen_asr":
                await self.hud.emit_caption(f"精听：{text}", final=True)
                pill_title = f"精听·{text[:22]}"
                norm_raw = "".join(ch for ch in raw_cap.lower() if ch.isalnum())
                norm_asr = "".join(ch for ch in text.lower() if ch.isalnum())
                if raw_cap and norm_raw and norm_raw != norm_asr:
                    await self.hud.emit_notice("二遍精听已纠偏", f"「{raw_cap[:28]}」→「{text[:32]}」", level="info", ttl_ms=3200)
            else:
                if source != "typed":
                    await self.hud.emit_caption(text, final=True)
                pill_title = text[:26]
            await self.hud.emit_state(
                "working",
                pill_title,
                subtitle=(f"精听：{text}" if source == "qwen_asr" else f"[{source}] {text}"),
                mode=self._mode_str(),
                route=("qwen_asr" if source == "qwen_asr" else ""),
            )

        rc, status, summary, handover = 0, "unknown", "", ""
        used_hot = False
        prev_ctx = self._prev_task_summary()
        try:
            if self.hot_worker is not None and self.hot_worker.is_ready():
                try:
                    res = await self.hot_worker.run_task(
                        text=text,
                        live=self.live,
                        max_turns=self.turns,
                        source=source,
                        abort=self.abort,
                        prev_task=prev_ctx,
                        goal_spec=goal_spec,
                    )
                    status = str(res.get("status") or "unknown")
                    summary = str(res.get("summary") or "")[:400]
                    handover = str(res.get("handover") or "")
                    used_hot = True
                except HotWorkerError as exc:
                    print(f"[热Worker/回退] {exc}；自动回退冷启通道并后台重启热 Worker。", flush=True)
                    asyncio.create_task(self.hot_worker.restart())
                    if self.abort.is_set():
                        status = "stopped"
                        used_hot = True
            if not used_hot:
                rc, status, summary, handover = await self._execute_cold(text, source, prev_task=prev_ctx, goal_spec=goal_spec)
        except asyncio.CancelledError:
            self.active_task_text = ""
            if self.state == "VISUAL_AGENT":
                self.state = "IDLE"
            raise
        except Exception as exc:
            rc = 1
            status = "error"
            summary = f"{type(exc).__name__}: {str(exc)[:180]}"

        if self.abort.is_set() or status == "stopped":
            code, detail = "stopped", "任务已停止，请检查已发生的操作。"
        elif status == "asked":
            code = "done"
            detail = f"桌面助手需要你补充信息：{summary}" if summary else "桌面助手提出了一个问题，请查看控制台。"
        elif rc != 0 or status != "done":
            code = "failed"
            detail = f"未确认完成（{status}）：{summary}" if summary else "未确认完成，请查看本机控制台。"
        else:
            code = "done"
            if self.live:
                detail = f"已完成：{summary}" if summary else "桌面助手报告完成，请核对屏幕。"
            else:
                detail = f"预演规划完成（未动键鼠）：{summary}" if summary else "预演结束，未操作电脑。"
        print(f"[桌面结果/{code}] {detail}", flush=True)
        self.completed_jobs += 1
        self.last_job_done_t = time.monotonic()
        self.last_job_code = code
        self.recent_tasks.append((text, code, summary))
        if len(self.recent_tasks) > 4:
            del self.recent_tasks[:-4]
        self.active_task_text = ""
        self.state = "IDLE"
        if handover == "dictation" and code == "done" and not self.abort.is_set():
            if self.hud is not None:
                await self.hud.emit_cursor("home")
            await self.enter_dictation(require_editable=False)
            return
        if self.hud is not None:
            await self.hud.emit_cursor("home")
            await self.hud.emit_state("listening", "聆听中", mode=self._mode_str())
            lvl = "info" if code == "done" else ("warn" if code == "stopped" else "error")
            title = "需要你补充" if status == "asked" else ("任务完成" if code == "done" else ("任务已停止" if code == "stopped" else "任务未完成"))
            await self.hud.emit_notice(title, detail, level=lvl, ttl_ms=4200)
            await self.hud.emit_chime("done" if code == "done" else "stop")
        with contextlib.suppress(Exception):
            await notify(self.ws, "result " + code, detail, origin=origin)


@dataclass
class UtteranceRecord:
    uid: int
    caption: str
    state: str = "FINALIZED"  # FINALIZED | ROUTED | DICTATION


class UtterancePipeline:
    """Single-source-of-truth, event-driven, idempotent voice state machine keyed by monotonic `utterance_id`.

    Lifecycle per utterance_id:
      OPEN (streaming deltas) -> FINALIZED (user.text final=True, uid)
        -> TERMINAL (user.text.refined | user.text.refine_skipped) -> ROUTED (exactly once)

    Completely eliminates 4B tool_call/reply routing authority, wall-clock idle resets,
    silent-caption age timers, and fallback sleep races.
    """

    def __init__(self, desktop: Desktop, hud=None) -> None:
        self.desktop = desktop
        self.hud = hud
        self.live_caption: str = ""
        self._pending: dict[int, UtteranceRecord] = {}
        self._done_uids: set[int] = set()
        self._dictation_uids: set[int] = set()
        self._local_seq: int = 0

    def has_open_speech(self) -> bool:
        return bool(self.live_caption)

    async def on_delta(self, delta: str) -> None:
        if not delta:
            return
        self.live_caption += delta
        if self.hud is not None:
            await self.hud.emit_caption(self.live_caption, final=False)
            if self.desktop.state == "IDLE" and (self.desktop.job is None or self.desktop.job.done()) and hasattr(self.hud, "emit_state"):
                await self.hud.emit_state(
                    "hearing",
                    f"识别中：{self.live_caption[:18]}",
                    subtitle=self.live_caption,
                    mode=self.desktop._mode_str(),
                    route="asr",
                )
        if self.desktop.state == "DICTATION":
            await self.desktop.handle_dictation_delta(delta)

    async def on_final(self, text: str, utterance_id: int | None = None) -> str:
        final_text = (text or self.live_caption).strip()
        self.live_caption = ""
        if not final_text:
            return "empty"
        print(f"[字幕/uid={utterance_id}] {final_text}", flush=True)
        if self.hud is not None:
            await self.hud.emit_caption(final_text, final=True)

        uid = int(utterance_id) if isinstance(utterance_id, int) and utterance_id > 0 else None

        if self.desktop.state == "DICTATION":
            if uid is not None:
                self._dictation_uids.add(uid)
                self._done_uids.add(uid)
                self._pending.pop(uid, None)
            await self.desktop.handle_dictation_final(final_text, utterance_id=uid)
            return "dictation_final"

        if uid is not None:
            if uid in self._done_uids:
                return "duplicate"
            self._pending[uid] = UtteranceRecord(uid=uid, caption=final_text, state="FINALIZED")
            if self.hud is not None and (self.desktop.job is None or self.desktop.job.done()) and hasattr(self.hud, "emit_state"):
                await self.hud.emit_state(
                    "refining",
                    f"精听中：{final_text[:18]}",
                    subtitle=final_text,
                    mode=self.desktop._mode_str(),
                    route="qwen_asr",
                )
            return "pending_terminal"

        # Server without DelegationASR (no utterance_id): final caption is itself the terminal event.
        self._local_seq -= 1
        self._done_uids.add(self._local_seq)
        cleaned = hw.apply_hotwords(final_text)
        self.desktop.last_caption = final_text
        await self.desktop.route_and_dispatch(cleaned, origin=None, source="user_asr", protocol_kind="task", explicit_typed=False)
        return "routed_direct"

    async def on_refined(self, utterance_id: int | None, refined_text: str, *, caption: str = "") -> str:
        uid = int(utterance_id) if isinstance(utterance_id, int) and utterance_id > 0 else None
        rtext = hw.apply_hotwords((refined_text or "").strip())
        if uid is not None and uid in self._dictation_uids:
            if rtext:
                print(f"[二遍精听/听写/uid={uid}] {rtext!r}", flush=True)
                await self.desktop.handle_dictation_refined(uid, rtext)
            return "dictation_refined"

        if uid is not None:
            if uid in self._done_uids:
                return "duplicate"
            self._done_uids.add(uid)
            rec = self._pending.pop(uid, None)
        else:
            rec = None

        raw_cap = (rec.caption if rec is not None else caption or "").strip()
        target = rtext or hw.apply_hotwords(raw_cap)
        if not target:
            return "empty"
        print(f"[二遍精听/uid={uid}] {target!r}", flush=True)
        if self.hud is not None and (self.desktop.job is None or self.desktop.job.done()):
            await self.hud.emit_caption(f"精听：{target}", final=True)
        self.desktop.last_caption = raw_cap
        await self.desktop.route_and_dispatch(target, origin=None, source="qwen_asr", protocol_kind="task", explicit_typed=False)
        return "routed_refined"

    async def on_refine_skipped(self, utterance_id: int | None, *, caption: str = "", reason: str = "") -> str:
        uid = int(utterance_id) if isinstance(utterance_id, int) and utterance_id > 0 else None
        if uid is not None and uid in self._dictation_uids:
            return "dictation_skipped"
        if uid is not None:
            if uid in self._done_uids:
                return "duplicate"
            self._done_uids.add(uid)
            rec = self._pending.pop(uid, None)
        else:
            rec = None

        raw_cap = (rec.caption if rec is not None else caption or "").strip()
        target = hw.apply_hotwords(raw_cap)
        if not target:
            return "empty"
        print(f"[精听跳过/uid={uid}/{reason or 'skip'}] 使用实时字幕直通路由 -> {target!r}", flush=True)
        self.desktop.last_caption = raw_cap
        await self.desktop.route_and_dispatch(target, origin=None, source="user_asr", protocol_kind="task", explicit_typed=False)
        return "routed_skipped"


def audio_devices():
    sys.path.insert(0, str(HERE/"voice_lib"))
    import sounddevice as sd
    sd.check_input_settings(channels=1, dtype="int16", samplerate=16000)
    return sd


async def talk(ws, live, turns, hud=None, *, fast_tools=True, session_state=None, hot_worker=None, router=None):
    sd = audio_devices()
    loop = asyncio.get_running_loop()
    mic = asyncio.Queue(maxsize=12)
    cur_live = session_state["live"] if session_state is not None else live
    desktop = Desktop(
        ws,
        cur_live,
        turns,
        hud=hud,
        fast_tools=fast_tools,
        hot_worker=hot_worker,
        router=router,
    )
    if session_state is not None and isinstance(session_state.get("recent_tasks"), list):
        desktop.recent_tasks = list(session_state["recent_tasks"])
    fg_mon = None
    if os.name == "nt":
        try:
            fg_mon = uia_mod.WinEventForegroundMonitor()
            if fg_mon.start(timeout=1.2):
                def _on_dictation_fg_fuse(reason: str) -> None:
                    def _sched():
                        if desktop.state == "DICTATION":
                            asyncio.create_task(desktop.exit_dictation(reason, notify_hud=True))
                    with contextlib.suppress(RuntimeError):
                        loop.call_soon_threadsafe(_sched)
                desktop.dictation.attach_foreground_monitor(fg_mon, on_fuse=_on_dictation_fg_fuse)
            else:
                fg_mon.close()
                fg_mon = None
        except Exception:
            if fg_mon is not None:
                with contextlib.suppress(Exception):
                    fg_mon.close()
            fg_mon = None
    pipeline = UtterancePipeline(desktop, hud=hud)
    activity = time.monotonic()
    idle_paused = False
    mic_muted = bool(session_state["mic_muted"]) if session_state is not None else False
    exit_reason = "quit"
    mic_meter = hb.BlossomAudioMeter(sample_rate=16000, fft_size=512, hop_size=256, preset="standard")
    quit_flag = asyncio.Event()

    def _sync_state():
        if session_state is not None:
            session_state["live"] = desktop.live
            session_state["mic_muted"] = mic_muted
            if desktop.recent_tasks:
                session_state["recent_tasks"] = list(desktop.recent_tasks[-4:])

    def enqueue(data):
        if mic.full():
            mic.get_nowait()
        mic.put_nowait(data)

    def capture(data, frames, when, status):
        loop.call_soon_threadsafe(enqueue, bytes(data))

    async def transmit():
        try:
            while not quit_flag.is_set():
                chunk = await mic.get()
                if mic_muted:
                    await ws.send(bytes(len(chunk)))
                    if hud is not None:
                        mic_meter.reset_envelope()
                        await hud.emit_mic([0.0, 0.0, 0.0, 0.0])
                else:
                    await ws.send(chunk)
                    if hud is not None:
                        bars = mic_meter.process_pcm16(chunk)
                        await hud.emit_mic(bars)
        except ConnectionClosed:
            quit_flag.set()
            return

    async def hud_commands():
        nonlocal activity, mic_muted, exit_reason
        if hud is None:
            await quit_flag.wait()
            return
        while not quit_flag.is_set():
            cmd = await hud.commands.get()
            activity = time.monotonic()
            act = cmd.get("action")
            if act == "quit":
                exit_reason = "quit"
                quit_flag.set()
                return
            if act == "stop":
                await desktop.stop()
            elif act == "toggle_mic":
                mic_muted = not mic_muted
                _sync_state()
                await hud.emit_state(
                    "listening",
                    "麦克风已静音" if mic_muted else "聆听中",
                    mode=desktop._mode_str(),
                    idle_paused=idle_paused,
                    mic_muted=mic_muted,
                )
            elif act == "set_mode":
                want_live = cmd.get("mode") == "live"
                desktop.live = want_live
                _sync_state()
                await hud.emit_state(
                    "listening",
                    "已切至实操模式" if want_live else "已切至预演模式",
                    mode=desktop._mode_str(),
                    idle_paused=idle_paused,
                    mic_muted=mic_muted,
                )
                await hud.emit_notice(
                    "模式已切换",
                    "实操模式将直接控制键鼠（双 Esc / 晃鼠标随时急停）" if want_live else "预演模式仅规划与展示，不动键鼠",
                    level="warn" if want_live else "info",
                    ttl_ms=3200,
                )
            elif act == "submit":
                await desktop.submit_text(cmd.get("text", ""))
            elif act == "toggle_dictation":
                if desktop.state == "DICTATION":
                    await desktop.exit_dictation("hud_toggle", notify_hud=True)
                else:
                    await desktop.enter_dictation(require_editable=False)
            elif act == "exit_dictation":
                await desktop.exit_dictation("hud_exit", notify_hud=True)

    async def controls():
        import msvcrt
        nonlocal activity, exit_reason
        has_console = bool(sys.stdin and hasattr(sys.stdin, "isatty") and sys.stdin.isatty())
        while not quit_flag.is_set():
            now = time.monotonic()
            job_running = bool(desktop.job and not desktop.job.done())
            if desktop.job and desktop.job.done():
                desktop.job.result()
            if job_running or desktop.state == "DICTATION" or pipeline.has_open_speech():
                activity = now
            if now - activity > 90:
                print("90 秒没有交互，释放租约。")
                if hud is not None:
                    await hud.emit_notice("空闲超时", "90 秒无交互，正在释放 Titan 双 3090", level="info", ttl_ms=2200)
                exit_reason = "timeout"
                return
            if has_console and msvcrt.kbhit():
                key = msvcrt.getwch().lower()
                if key in ("q", "\x03"):
                    exit_reason = "quit"
                    return
                if key == "\x1b":
                    await desktop.stop()
            await asyncio.sleep(.05)

    async def receive():
        nonlocal activity, idle_paused, exit_reason
        try:
            async for packet in ws:
                if quit_flag.is_set():
                    return
                if isinstance(packet, bytes):
                    continue
                ev = json.loads(packet)
                kind = ev["type"]
                if kind == "user.text":
                    activity = time.monotonic()
                    if ev.get("final"):
                        await pipeline.on_final(ev.get("text") or "", utterance_id=ev.get("utterance_id"))
                    else:
                        await pipeline.on_delta(ev.get("delta") or "")
                elif kind == "user.text.refined":
                    activity = time.monotonic()
                    await pipeline.on_refined(
                        ev.get("utterance_id"),
                        ev.get("text") or "",
                        caption=ev.get("caption") or "",
                    )
                elif kind == "user.text.refine_skipped":
                    activity = time.monotonic()
                    await pipeline.on_refine_skipped(
                        ev.get("utterance_id"),
                        caption=ev.get("caption") or "",
                        reason=str(ev.get("reason") or ""),
                    )
                elif kind == "stats":
                    paused = bool(ev.get("idle_paused"))
                    if paused != idle_paused:
                        idle_paused = paused
                        if paused:
                            print("[监听] 空闲休眠中（开口即唤醒）", flush=True)
                        if hud is not None and (desktop.job is None or desktop.job.done()):
                            await hud.emit_state(
                                "listening",
                                "空闲休眠（开口即唤醒）" if paused else "聆听中",
                                mode=desktop._mode_str(),
                                idle_paused=paused,
                                mic_muted=mic_muted,
                            )
                elif kind in ("tool_call", "reply.done", "reply.started", "reply.delta", "tool_call.rejected"):
                    # Step 2: AmphionLive-4B has ZERO routing authority; all voice intents flow through UtterancePipeline -> IntentRouter.
                    continue
                elif kind == "error":
                    raise RuntimeError("语音服务已中断: " + str(ev.get("message", "")))
        except ConnectionClosed:
            print("[连接关闭] Titan 已释放租约或连接中断（可能已礼让 GPU），正在安全退出。", flush=True)
            if hud is not None:
                await hud.emit_notice("Titan 租约已结束", "服务端已释放显卡（可能礼让 GPU 或超时），会话已安全关闭。", level="warn", ttl_ms=3500)
                await hud.emit_state("error", "Titan 已释放租约", mode=desktop._mode_str())
                await asyncio.sleep(1.2)
            exit_reason = "closed"
            quit_flag.set()
            return

    if hud is not None:
        await hud.emit_state("ready", "静音全双工就绪", subtitle="Alt+Shift+Space 随时唤出胶囊 · Esc 停止", mode=desktop._mode_str(), mic_muted=mic_muted)
        await hud.emit_chime("start")
    print("静音全双工监听已开启（事件驱动 utterance_id 流水线，不占用扬声器）。Alt+Shift+Space 唤出/收起胶囊，Esc 停止任务，Q 退出；前台实操时全局双 Esc 急停。")
    with sd.RawInputStream(samplerate=16000, blocksize=1280, channels=1, dtype="int16", callback=capture):
        jobs = [asyncio.create_task(fn()) for fn in (transmit, receive, controls, hud_commands)]
        try:
            done, _ = await asyncio.wait(jobs, return_when=asyncio.FIRST_COMPLETED)
            for job in done:
                job.result()
        finally:
            quit_flag.set()
            _sync_state()
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            if fg_mon is not None:
                with contextlib.suppress(Exception):
                    fg_mon.remove_listener(desktop.dictation.on_foreground_changed)
                    fg_mon.close()
            await desktop.stop()
    return exit_reason


async def run(key, mode, turns, *, fast_tools=True, hud=None):
    if mode in ("probe", "speech-test"):
        async with connected(key, fast_tools=fast_tools) as ws:
            await probe(ws, mode == "probe", fast_tools=fast_tools)
        return
    hot_worker = None
    if os.environ.get("TITAN_HOT_WORKER", "1").strip().lower() not in ("0", "false", "off", "no"):
        hot_worker = HotBrainClient(hud=hud)
        # Pre-warm in background so voice listening starts immediately while Python/mss/Dexter warm (~0.5s)
        asyncio.create_task(hot_worker.start(wait_ready=False))
    router = ir.IntentRouter()
    asyncio.create_task(router.warmup())
    session_state = {"live": mode == "live", "mic_muted": False}
    try:
        async with connected(key, fast_tools=fast_tools) as ws:
            await talk(
                ws,
                session_state["live"],
                turns,
                hud=hud,
                fast_tools=fast_tools,
                session_state=session_state,
                hot_worker=hot_worker,
                router=router,
            )
    finally:
        router.close()
        if hot_worker is not None:
            await hot_worker.aclose()


async def _run_interactive_with_hud(args, profile):
    hud = hb.HudBridge()
    launched = await hud.start(launch_hud=True)
    if launched:
        ready = await hud.wait_hud_ready(timeout=4.0)
        if not ready:
            print("[HUD/警告] FreefallHUD 首次握手超时，尝试自动重启一次…", flush=True)
            ready = await hud.restart_hud(timeout=4.0)
        if not ready:
            print("[HUD/错误] FreefallHUD 无法启动或握手失败，已中止连接 Titan，避免后台无窗空转。", flush=True)
            await hud.aclose()
            if getattr(args, "windowless", False):
                show_windows_alert(
                    "Freefall 悬浮窗启动失败",
                    "未检测到 FreefallHUD.exe 正常响应，已自动取消连接 Titan 双 3090，防止后台失控。\n\n请检查 runs\\hud-crash.log 与 runs\\hud-stderr.log。",
                    icon=0x10,
                )
            return
        await hud.emit_state("connecting", "正在连接 Titan 双 3090…", mode=args.mode)
    loop = asyncio.get_running_loop()

    def on_status(phase, title):
        if phase == "error":
            loop.call_soon_threadsafe(
                asyncio.create_task,
                hud.emit_notice("Titan 租约未就绪", title, level="error", ttl_ms=5000),
            )
            loop.call_soon_threadsafe(
                asyncio.create_task,
                hud.emit_state("error", "连接未就绪", subtitle=title, mode=args.mode),
            )
        elif phase == "yielded":
            loop.call_soon_threadsafe(
                asyncio.create_task,
                hud.emit_notice("Titan 已主动礼让释放", title, level="warn", ttl_ms=4200),
            )
            loop.call_soon_threadsafe(
                asyncio.create_task,
                hud.emit_state("error", "Titan 已释放租约", subtitle=title, mode=args.mode),
            )
        else:
            loop.call_soon_threadsafe(
                asyncio.create_task,
                hud.emit_state(phase, title, mode=args.mode),
            )

    ready_q = queue.Queue(maxsize=1)
    done_ev = threading.Event()
    cancel_startup = asyncio.Event()
    hud_dead_ev = asyncio.Event()

    def lease_worker():
        try:
            with lease("joint", profile, on_status=on_status) as key:
                ready_q.put(("ok", key))
                done_ev.wait()
        except BaseException as exc:
            ready_q.put(("err", exc))

    async def watch_startup_quit():
        while not cancel_startup.is_set():
            try:
                cmd = await asyncio.wait_for(hud.commands.get(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            if cmd.get("action") == "quit":
                cancel_startup.set()
                return

    async def hud_watchdog():
        if not launched:
            return
        restarts = 0
        while not done_ev.is_set():
            await asyncio.sleep(1.0)
            if done_ev.is_set():
                return
            if not hud.is_hud_alive():
                if restarts < 1:
                    restarts += 1
                    print("[HUD/看门狗] 检测到 FreefallHUD 异常退出，正在自动拉起…", flush=True)
                    if await hud.restart_hud(timeout=4.0):
                        print("[HUD/看门狗] FreefallHUD 已自动恢复。", flush=True)
                        continue
                print("[HUD/看门狗] FreefallHUD 异常退出且恢复失败，自动结束会话并释放 Titan 双 3090。", flush=True)
                hud_dead_ev.set()
                cancel_startup.set()
                with contextlib.suppress(asyncio.QueueFull):
                    hud.commands.put_nowait({"type": "cmd", "action": "quit"})
                if getattr(args, "windowless", False):
                    show_windows_alert(
                        "Freefall 悬浮窗异常退出",
                        "检测到悬浮窗异常关闭且重启失败，为防止后台失控，已自动停止任务并释放 Titan 双 3090。\n\n详情请见 runs\\hud-crash.log。",
                        icon=0x30,
                    )
                return

    t = threading.Thread(target=lease_worker, daemon=True)
    t.start()
    wait_ready = asyncio.create_task(asyncio.to_thread(ready_q.get))
    wait_quit = asyncio.create_task(watch_startup_quit())
    watchdog = asyncio.create_task(hud_watchdog())
    try:
        done, pending = await asyncio.wait({wait_ready, wait_quit}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        if cancel_startup.is_set() or hud_dead_ev.is_set():
            return
        kind, payload = wait_ready.result()
        if kind == "err":
            await asyncio.sleep(0.6)
            raise payload
        await run(payload, args.mode, profile["front_steps"], fast_tools=args.fast_tools, hud=hud)
    finally:
        cancel_startup.set()
        done_ev.set()
        watchdog.cancel()
        await asyncio.gather(watchdog, return_exceptions=True)
        await asyncio.to_thread(t.join, 25)
        await hud.aclose()


def _configure_windowless_logging():
    os.environ["TEMP"] = os.environ["TMP"] = os.environ["TMPDIR"] = str(ROOT)
    if sys.stdout is None or sys.stderr is None:
        log_dir = ROOT / "runs"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_fp = (log_dir / "voice-hud-latest.log").open("a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log_fp
        if sys.stderr is None:
            sys.stderr = log_fp


def main():
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["check","speech-test","probe","preview","live","hud-demo"], default="preview", nargs="?")
    p.add_argument("--fast-tools", action=argparse.BooleanOptionalAction, default=True,
                   help="启用/关闭前端快通道（--no-fast-tools 时全部指令走 delegate + Qwen3-ASR 精听）")
    p.add_argument("--no-hud", action="store_true", help="禁用 Skydive 悬浮胶囊 HUD，回退纯控制台模式")
    p.add_argument("--windowless", action="store_true", help="无黑框桌面模式（搭配 pythonw.exe，日志落盘 runs/voice-hud-latest.log）")
    args = p.parse_args()
    if args.windowless or sys.stdout is None or sys.stderr is None:
        _configure_windowless_logging()
    if args.mode == "hud-demo":
        if not hb.HUD_EXE.is_file():
            raise SystemExit(f"未找到 {hb.HUD_EXE}，请先运行 .\\titan\\hud\\build_hud.ps1 编译。")
        subprocess.run([str(hb.HUD_EXE), "--demo"], check=False)
        return
    profile = desk.load_profile(desk.LAUNCH)
    if args.mode in ("live","preview"):
        guard = None
        if os.environ.get("TITAN_SKIP_SINGLE_INSTANCE", "").strip() != "1":
            guard = SingleInstanceGuard()
            if not guard.acquire():
                print("[单实例拦截] Freefall 语音助手已在运行，忽略重复启动。", flush=True)
                if args.windowless:
                    show_windows_alert(
                        "Freefall 语音助手已在运行",
                        "程序已经在后台运行，无需重复双击启动。\n\n• 点击桌面右下角系统托盘的 Freefall 图标可唤出胶囊或彻底退出\n• 按 Alt+Shift+Space 随时唤出/收起悬浮胶囊",
                        icon=0x40,
                    )
                return
        try:
            audio_devices()
            print("声音及任务画面会送往 Titan。预演也会传屏。请收起隐私窗口。")
            if args.mode == "live" and not args.windowless and input("实操会直接控制键鼠。输入 LIVE 确认，其他输入退出 > ").strip() != "LIVE":
                return
            if not args.no_hud and hb.HUD_EXE.is_file():
                asyncio.run(_run_interactive_with_hud(args, profile))
                return
            with lease("joint", profile) as key:
                asyncio.run(run(key, args.mode, profile["front_steps"], fast_tools=args.fast_tools))
            return
        finally:
            if guard is not None:
                guard.release()
    target = {"check":"check","speech-test":"voice"}.get(args.mode,"joint")
    with lease(target, profile) as key:
        if target != "check":
            asyncio.run(run(key, args.mode, profile["front_steps"], fast_tools=args.fast_tools))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
