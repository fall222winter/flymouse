"""Persistent Hot FocusBrain Worker (Scheme C Step 2 · Option 1: zero-side-effect latency cut).

Eliminates ~700-900 ms of per-task cold-start overhead by keeping stateless resources warm across tasks:
  - Python interpreter + freefall / PIL / win32 imports (~326 ms saved)
  - Adaptive mss Capturer + FrameRing (1 fps low-CPU idle -> 10 fps active + instant wake, ~200 ms saved)
  - OpenAICompatibleProvider HTTP Keep-Alive pool (~150 ms saved on T1 TCP handshake)
  - PersistentDexterPointer WebSocket + negotiated view/warmup (~220 ms saved on first `point`)
  - Shared HudEventPublisher loopback socket

Isolates ALL per-task stateful objects on every task (zero cross-task state leakage):
  - Fresh KillSwitch, SafetyGate, TaskStore(:memory:), Executor, UserInputMonitor, and FocusBrain instance
  - Immediate `executor.release_all()` & input-monitor teardown after every task
  - In-memory `stop` & `steer(append|interrupt)` delivery (<2 ms, no 40 ms file polling)

Protocol (stdin: JSON Lines; stdout: ordinary Freefall logs + `\x1eHOTJSON <json>` control frames):
  Parent -> Worker:
    {"type": "run", "job_id": "...", "text": "...", "live": bool, "max_turns": int, "source": "qwen_asr"|...}
    {"type": "steer", "job_id": "...", "text": "...", "mode": "append"|"interrupt"}
    {"type": "stop", "job_id": "..."}
    {"type": "ping"}
    {"type": "shutdown"}
  Worker -> Parent:
    {"type": "ready", "pid": int, "boot_ms": int, "dexter_ready": bool, "hud_ok": bool}
    {"type": "ack", "job_id": "..."}
    {"type": "done", "job_id": "...", "status": str, "summary": str, "handover": str, "turns": int, "first_cmd_ms": int, "total_ms": int}
    {"type": "error", "job_id": "...", "message": str}
    {"type": "pong"}
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib.util
import json
import os
from pathlib import Path
import sys
import threading
import time

PROTO_PREFIX = "\x1eHOTJSON "
IDLE_CAPTURE_FPS = 1.0


def _emit_proto(payload: dict) -> None:
    line = PROTO_PREFIX + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.write(line + "\n")
    sys.stdout.flush()


def _load_sibling_module(name: str, filename: str):
    here = Path(__file__).resolve().parent
    path = here / filename
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {filename} from {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


async def _run_worker(args) -> int:
    t_boot0 = time.perf_counter()
    os.environ["TITAN_DYNAMIC_THINK"] = "1"
    # Identify voice-session policy (forced confirmations auto-denied; Dexter 6s cap).
    os.environ.setdefault("TITAN_HOT_WORKER", "1")

    runner = _load_sibling_module("titan_freefall_runner", "titan_freefall_runner.py")
    frontend = _load_sibling_module("titan_freefall_frontend", "titan_freefall_frontend.py")
    uia_mod = _load_sibling_module("titan_uia_elements", "uia_elements.py")

    from freefall import brain as ff_brain
    from freefall import cli as ff_cli
    from freefall import safety as ff_safety
    from freefall.act.backend import make_input_backend
    from freefall.act.executor import Executor
    from freefall.act.focus import make_front_app
    from freefall.act.interrupt import UserInputMonitor
    from freefall.brain import BrainConfig, Printer, timing_table
    from freefall.capture import backends as ff_cap_backends
    from freefall.capture import capturer as ff_capturer
    from freefall.capture.displays import cursor_position, pick_display
    from freefall.capture.gate import ChangeGate
    from freefall.capture.ring import FrameRing
    from freefall.clock import SessionClock
    from freefall.config import load_config
    from freefall.decide import get_decider
    from freefall.providers import get_provider
    from freefall.providers._http import aclose_all
    from freefall.safety import KillSwitch, SafetyGate
    from freefall.tasks import TaskStore
    from freefall.telemetry import Telemetry

    async def worker_auto_allow(cmd, verdict):
        if verdict.action != "confirm":
            return False
        if verdict.force:
            print("[语音] 该操作需要手动确认，已拒绝，请改用键盘入口。", file=sys.stderr, flush=True)
            return False
        print(f"[自动放行] {cmd.verb}", file=sys.stderr, flush=True)
        return True

    ff_safety.terminal_confirm = worker_auto_allow
    frontend.install(worker_auto_allow)

    cfg = load_config(args.config)
    if args.provider:
        cfg.provider = args.provider
    if args.decider:
        cfg.decider = args.decider

    provider = get_provider(cfg.provider, cfg)
    decider = get_decider(cfg.decider, cfg)

    # Shared HUD publisher across tasks (closed only on worker exit)
    shared_hud_pub = None
    try:
        shared_hud_pub = frontend._load_hud_publisher()
        if shared_hud_pub is not None:
            print(f"[热Worker/HUD] 常驻浮窗通道已接入 (127.0.0.1:{shared_hud_pub.port})", flush=True)
    except Exception as exc:
        print(f"[热Worker/HUD警告] {type(exc).__name__}: {exc}", flush=True)

    # Adaptive Capturer subclass inheriting CursorCapturer (red cursor ring + dynamic idle/active FPS + instant wake)
    base_capturer_cls = ff_capturer.Capturer

    class AdaptiveHotCapturer(base_capturer_cls):
        def __init__(self, *a, active_fps: float = 10.0, idle_fps: float = IDLE_CAPTURE_FPS, **kw):
            super().__init__(*a, **kw)
            self._active_fps = max(1.0, float(active_fps))
            self._idle_fps = max(0.2, float(idle_fps))
            self._wake = threading.Event()
            self._force_next = threading.Event()
            self.fps = self._idle_fps

        def set_active(self, active: bool) -> None:
            self.fps = self._active_fps if active else self._idle_fps
            if active:
                self._force_next.set()
                self._wake.set()

        def _run(self) -> None:
            while not self._stop.is_set():
                start = time.monotonic()
                try:
                    if self._force_next.is_set():
                        self._force_next.clear()
                        # Reset ChangeGate's cached thumbnail & timestamp so a fresh task ALWAYS keeps the next frame immediately
                        if hasattr(self.gate, "last_thumb"):
                            self.gate.last_thumb = None
                        if hasattr(self.gate, "last_kept_t"):
                            self.gate.last_kept_t = None
                    self.capture_once()
                except Exception as exc:
                    self.stats["errors"] += 1
                    self.last_error = str(exc)
                    if self.on_capture_lost is not None and not self._stop.is_set() and self.ring.newest() is not None:
                        self.on_capture_lost()
                if self._force_next.is_set():
                    continue
                period = 1.0 / max(self.fps, 0.2)
                elapsed = time.monotonic() - start
                wait_s = max(0.0, period - elapsed)
                if wait_s > 0:
                    self._wake.wait(wait_s)
                    self._wake.clear()

        def stop(self) -> None:
            self._stop.set()
            self._wake.set()
            if self._thread:
                self._thread.join(timeout=2.0)
                self._thread = None
            if hasattr(self.backend, "close"):
                with contextlib.suppress(Exception):
                    self.backend.close()

    worker_clock = SessionClock()
    ring = FrameRing(cfg.ring_size)
    display = pick_display(cfg.display)
    cap_backend = ff_cap_backends.make_backend("auto", cfg.exclude_bundle_ids)
    active_task_guard: dict = {"killswitch": None, "executor": None, "loop": asyncio.get_running_loop()}

    def _on_capture_lost() -> None:
        ks = active_task_guard.get("killswitch")
        ex = active_task_guard.get("executor")
        lp = active_task_guard.get("loop")
        if ks is not None:
            ks.trigger("screen capture failed")
        if ex is not None and lp is not None:
            with contextlib.suppress(RuntimeError):
                lp.call_soon_threadsafe(ex.release_all)

    capturer = AdaptiveHotCapturer(
        cap_backend,
        display,
        worker_clock,
        ring,
        fps=IDLE_CAPTURE_FPS,
        active_fps=cfg.fps,
        idle_fps=IDLE_CAPTURE_FPS,
        max_edge=cfg.max_edge,
        jpeg_quality=cfg.jpeg_quality,
        gate=ChangeGate(cfg.change_threshold, cfg.heartbeat_s),
        on_capture_lost=_on_capture_lost,
    )
    capturer.start()
    # Grab one initial frame during worker warm-up so mss + PIL LANCZOS + JPEG encoder are hot
    first_frame = await ring.wait_first(timeout=4.0)

    # Pre-start persistent Windows UIA scanner + SetWinEventHook foreground monitor (zero polling)
    shared_uia = None
    uia_ready = False
    shared_fg_mon = None
    fg_hook_ok = False
    if os.name == "nt":
        try:
            shared_fg_mon = uia_mod.WinEventForegroundMonitor()
            fg_hook_ok = shared_fg_mon.start(timeout=1.5)
        except Exception as exc:
            print(f"[热Worker/FgHook警告] {type(exc).__name__}: {exc}", flush=True)
            shared_fg_mon = None
    if uia_mod.uia_elements_enabled():
        try:
            shared_uia = uia_mod.UiaProbeClient()
            uia_ready = await shared_uia.start(timeout=4.0)
            if not uia_ready:
                await shared_uia.aclose()
                shared_uia = None
        except Exception as exc:
            print(f"[热Worker/UIA警告] {type(exc).__name__}: {exc}", flush=True)
            shared_uia = None

    # Pre-mount & warm PersistentDexterPointer once across all tasks
    shared_pointer = None
    dexter_ready = False
    ptr_spec = os.environ.get("FREEFALL_POINTER", "").strip()
    if ptr_spec and ptr_spec.lower() not in ("off", "none"):
        try:
            from freefall.point import get_pointer
            from freefall.point.dexter import DexterPointer
            base_ptr = get_pointer(ptr_spec, cfg)
            if isinstance(base_ptr, DexterPointer):
                # Pass shared non-owning WindowsElementStore so dummy probe doesn't spawn an extra UiaProbe.exe
                dummy_els = uia_mod.WindowsElementStore(shared_uia, owns_probe=False) if shared_uia is not None else False
                probe_b = ff_brain.Brain(
                    provider=provider,
                    decider=decider,
                    ring=ring,
                    executor=Executor(make_input_backend(False), worker_clock, KillSwitch(), live=False),
                    gate=SafetyGate(decider, mode="off", live=False, confirmations=False),
                    clock=worker_clock,
                    tasks=None,
                    elements=dummy_els if dummy_els is not False else None,
                    killswitch=KillSwitch(),
                    config=BrainConfig(dry_run=True, coordinate_space=cfg.coordinate_space, max_turns=1),
                )
                shared_pointer = getattr(probe_b, "pointer", None)
                if shared_pointer is not None:
                    # Cap voice-mode pointer timeout to 6.0 s
                    shared_pointer.max_seconds = min(float(shared_pointer.max_seconds), frontend.DEXTER_VOICE_MAX_SECONDS)
                    if first_frame is not None and hasattr(shared_pointer, "_ensure_warm"):
                        try:
                            img0 = shared_pointer._source(first_frame)
                            await asyncio.wait_for(shared_pointer._ensure_warm(first_frame, img0), timeout=6.0)
                            dexter_ready = True
                        except Exception as exc:
                            print(f"[热Worker/Dexter预热降级] 将在首次 point 时按需建连: {type(exc).__name__}: {exc}", flush=True)
        except Exception as exc:
            print(f"[热Worker/Dexter警告] {type(exc).__name__}: {exc}", flush=True)

    boot_ms = round((time.perf_counter() - t_boot0) * 1000)
    print(
        f"[热Worker] READY pid={os.getpid()} boot={boot_ms}ms | cap={cap_backend.name}({display.width_pt:.0f}x{display.height_pt:.0f}) | "
        f"dexter_warm={dexter_ready} | uia={uia_ready} | fg_hook={fg_hook_ok} | hud={shared_hud_pub is not None}",
        flush=True,
    )
    _emit_proto({
        "type": "ready",
        "pid": os.getpid(),
        "boot_ms": boot_ms,
        "capture_backend": cap_backend.name,
        "dexter_ready": dexter_ready,
        "uia_ready": uia_ready,
        "fg_hook": fg_hook_ok,
        "hud_ok": shared_hud_pub is not None,
    })

    # Async stdin reader thread -> asyncio.Queue
    loop = asyncio.get_running_loop()
    cmd_q: asyncio.Queue[dict | None] = asyncio.Queue(maxsize=64)

    def _stdin_reader() -> None:
        buf_in = getattr(sys.stdin, "buffer", None)
        try:
            while True:
                if buf_in is not None:
                    raw_b = buf_in.readline()
                    if not raw_b:
                        break
                    s = raw_b.decode("utf-8", "replace").strip()
                else:
                    raw = sys.stdin.readline()
                    if not raw:
                        break
                    s = raw.strip()
                if not s:
                    continue
                try:
                    msg = json.loads(s)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    loop.call_soon_threadsafe(cmd_q.put_nowait, msg)
                    if msg.get("type") == "shutdown":
                        return
        except Exception:
            pass
        finally:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(cmd_q.put_nowait, None)

    reader_t = threading.Thread(target=_stdin_reader, name="hot-worker-stdin", daemon=True)
    reader_t.start()

    active_job_id: str | None = None
    active_brain = None
    active_task: asyncio.Task | None = None
    pending_stop_job_id: str | None = None
    pending_steers: list[tuple[str, str, str]] = []

    async def _execute_job(msg: dict) -> None:
        nonlocal active_job_id, active_brain, pending_stop_job_id
        job_id = str(msg.get("job_id") or "")
        text = str(msg.get("text") or "").strip()
        live = bool(msg.get("live", False))
        max_turns = int(msg.get("max_turns") or cfg.turns_for("drive" if live else "dry-run"))
        source = str(msg.get("source") or "model")
        prev_task = str(msg.get("prev_task") or "").strip()
        goal_spec = msg.get("goal_spec") if isinstance(msg.get("goal_spec"), dict) else None
        t_start = time.perf_counter()
        os.environ["TITAN_VOICE_SOURCE"] = source

        _emit_proto({"type": "ack", "job_id": job_id})

        if not text:
            _emit_proto({"type": "done", "job_id": job_id, "status": "done", "summary": "", "handover": "", "turns": 0, "first_cmd_ms": 0, "total_ms": 0})
            return

        # Wake capturer to 10 fps and force one brand-new frame so we never act on a stale idle frame
        stamp_before = worker_clock.now()
        capturer.set_active(True)
        fresh = await ring.wait_for(lambda f: f.t > stamp_before, timeout=1.2)
        if pending_stop_job_id == job_id:
            pending_stop_job_id = None
            capturer.set_active(False)
            active_job_id = None
            _emit_proto({
                "type": "done",
                "job_id": job_id,
                "status": "stopped",
                "summary": "voice session stopped",
                "handover": "",
                "turns": 0,
                "first_cmd_ms": 0,
                "total_ms": round((time.perf_counter() - t_start) * 1000),
            })
            return
        if fresh is None and ring.newest() is None:
            capturer.set_active(False)
            _emit_proto({"type": "error", "job_id": job_id, "message": "无法获取屏幕画面"})
            return

        out = Printer(worker_clock)
        tele = Telemetry(cfg.runs_dir, worker_clock, enabled=True)
        mode_label = "LIVE" if live else "dry-run (nothing is injected)"
        out(f"[热通道] freefall | mode={mode_label} | session {tele.session_id}")
        tele.event(
            "session",
            version="hot-worker",
            live=live,
            provider=provider.name,
            decider=getattr(decider, "name", cfg.decider),
            config={k: v for k, v in cfg.public_dict().items() if k not in {"key_envs", "base_urls"}},
        )

        killswitch = KillSwitch()
        exec_backend = make_input_backend(live)
        executor = Executor(exec_backend, worker_clock, killswitch, live=live)
        active_task_guard["killswitch"] = killswitch
        active_task_guard["executor"] = executor

        gate = SafetyGate(
            decider,
            threshold=cfg.risk_threshold,
            timeout_s=cfg.risk_timeout_s,
            mode=cfg.risk_check,
            confirm=worker_auto_allow,
            live=live,
            confirmations=False,
            fast_path=cfg.risk_fast_path,
        )
        tasks_store = TaskStore(":memory:", session=tele.session_id)
        el_store = (
            uia_mod.WindowsElementStore(shared_uia, owns_probe=False, fg_monitor=shared_fg_mon)
            if shared_uia is not None
            else None
        )

        brain = ff_brain.Brain(
            provider=provider,
            decider=decider,
            ring=ring,
            executor=executor,
            gate=gate,
            clock=worker_clock,
            telemetry=tele,
            tasks=tasks_store,
            killswitch=killswitch,
            printer=out,
            pointer=shared_pointer,
            elements=el_store,
            cursor=cursor_position,
            ax_chain=None,
            front_app=make_front_app() if live else None,
            config=BrainConfig(
                max_turns=max_turns,
                max_seconds=cfg.max_seconds,
                max_tokens=cfg.max_tokens,
                frames_per_turn=cfg.frames_per_turn,
                app_response_timeout_s=cfg.app_response_timeout_s,
                coordinate_space=cfg.coordinate_space,
                language=cfg.stt_language,
                dry_run=not live,
                show_events=True,
            ),
        )
        brain._shared_hud_pub = shared_hud_pub
        brain._keep_pointer_open = True
        brain._prev_task_hint = prev_task
        brain._goal_spec = goal_spec
        active_brain = brain

        # Apply any stop or steer that arrived during the pre-brain frame-grab window
        if pending_stop_job_id == job_id:
            pending_stop_job_id = None
            brain.apply_external_stop("voice session stopped")
        queued = [item for item in pending_steers if item[0] == job_id]
        pending_steers[:] = [item for item in pending_steers if item[0] != job_id]
        for _, st_txt, st_mode, st_spec in queued:
            if str(st_mode or "interrupt").lower() == "append":
                brain.apply_external_steer(st_txt, mode="append", goal_spec=st_spec)
            else:
                # Redirect arrived before brain.run(text) started: promote directly so super().run() keeps it
                text = st_txt
                if st_spec is not None:
                    brain._goal_spec = st_spec

        monitor = None
        try:
            on_user_input = ff_cli.watch_user_input(brain, executor, loop)
            monitor = UserInputMonitor(
                killswitch,
                on_user_input=on_user_input if live else None,
                on_kill=lambda: loop.call_soon_threadsafe(out, "KILL SWITCH: Esc x2, stopping"),
            ).start()
            brain.user_idle = monitor.idle_for
            if monitor.error and live:
                raise RuntimeError(f"input monitor unavailable in live mode: {monitor.error}")

            res = await brain.run(text)
            total_ms = round((time.perf_counter() - t_start) * 1000)
            first_cmd_ms = 0
            if res.timings:
                t0_f = res.timings[0]
                if t0_f.dispatched_t is not None:
                    first_cmd_ms = max(0, round((t0_f.dispatched_t - stamp_before) * 1000))
            if res.timings:
                print(timing_table(res.timings), flush=True)
            handover = str(getattr(brain, "_handover_mode", "") or "")
            summary = " ".join(str(getattr(res, "summary", "") or "").split())[:500]
            _emit_proto({
                "type": "done",
                "job_id": job_id,
                "status": str(res.status),
                "summary": summary,
                "handover": handover,
                "turns": int(res.turns),
                "first_cmd_ms": first_cmd_ms,
                "total_ms": total_ms,
            })
        except Exception as exc:
            _emit_proto({"type": "error", "job_id": job_id, "message": f"{type(exc).__name__}: {exc}"})
        finally:
            active_brain = None
            active_job_id = None
            active_task_guard["killswitch"] = None
            active_task_guard["executor"] = None
            with contextlib.suppress(Exception):
                executor.release_all()
            if monitor is not None:
                with contextlib.suppress(Exception):
                    monitor.stop()
            with contextlib.suppress(Exception):
                tasks_store.close()
            with contextlib.suppress(Exception):
                tele.close()
            capturer.set_active(False)

    try:
        while True:
            msg = await cmd_q.get()
            if msg is None or msg.get("type") == "shutdown":
                if active_brain is not None:
                    active_brain.apply_external_stop("worker shutdown")
                if active_task is not None and not active_task.done():
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(active_task, timeout=4.0)
                break
            mtype = msg.get("type")
            if mtype == "ping":
                _emit_proto({"type": "pong"})
            elif mtype == "stop":
                req_jid = str(msg.get("job_id") or active_job_id or "")
                if active_brain is not None:
                    active_brain.apply_external_stop("voice session stopped")
                elif req_jid:
                    pending_stop_job_id = req_jid
            elif mtype == "steer":
                st_text = str(msg.get("text") or "").strip()
                st_mode = str(msg.get("mode") or "interrupt").lower()
                st_spec = msg.get("goal_spec") if isinstance(msg.get("goal_spec"), dict) else None
                req_jid = str(msg.get("job_id") or active_job_id or "")
                if st_text:
                    if active_brain is not None:
                        active_brain.apply_external_steer(st_text, mode=st_mode, goal_spec=st_spec)
                    elif req_jid:
                        pending_steers.append((req_jid, st_text, st_mode, st_spec))
            elif mtype == "run":
                if active_task is not None and not active_task.done():
                    if active_brain is not None:
                        active_brain.apply_external_stop("superseded by new job")
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(active_task, timeout=3.0)
                active_job_id = str(msg.get("job_id") or "")
                active_task = asyncio.create_task(_execute_job(msg))
    finally:
        capturer.stop()
        if shared_pointer is not None and hasattr(shared_pointer, "aclose"):
            with contextlib.suppress(Exception):
                await shared_pointer.aclose()
        if shared_uia is not None:
            with contextlib.suppress(Exception):
                await shared_uia.aclose()
        if shared_fg_mon is not None:
            with contextlib.suppress(Exception):
                shared_fg_mon.close()
        if shared_hud_pub is not None:
            with contextlib.suppress(Exception):
                shared_hud_pub.close()
        with contextlib.suppress(Exception):
            await aclose_all()
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--config", required=True)
    p.add_argument("--provider", required=True)
    p.add_argument("--decider", default="local")
    args = p.parse_args(argv)
    return asyncio.run(_run_worker(args))


if __name__ == "__main__":
    raise SystemExit(main())
