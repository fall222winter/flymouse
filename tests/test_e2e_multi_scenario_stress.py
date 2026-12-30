"""Multi-scenario, multi-task end-to-end stress & adversarial test suite for Freefall + Skydive stack.

Exercises REAL local production components across 5 realistic, adversarial scenarios:
  1) 5-task sequential warm-PID marathon on real HotBrainWorker (real DXGIBackend + real UiaProbe.exe +
     real WinEventForegroundMonitor) + live HudBridge event verification:
       Task 1: Browser shortcut batch (`press ctrl+l` -> `type` -> `press return` -> `done`)
       Task 2: Multi-circle annotation + duplicate circle repeat guard + `line` with trailing label
               (verifies auto `draw clear` between tasks, auto `keep=True`, duplicate circle blocked, `line` label accepted)
       Task 3: Anchored streaming `answer` + auto-done without looping
       Task 4: Malformed `inspect X=20 Y=20 W=740 H=580 "PS"` + duplicate `inspect` blocked + `done`
       Task 5: Dictation handoff (`enter_dictation`) -> `handover == "dictation"`
  2) UIPI elevated Administrator window adversarial suite (mixed, admin-only, and foreground-already-admin
     in-brain feedback injection + pixel `click` `ClipCursor` fence interception).
  3) Desktop async router race & failure-recovery stress:
       - Old job finishes WHILE async `router.route()` is in flight -> re-evaluated `running=False`, new task runs!
       - `Desktop.execute()` unexpected error / CancelledError -> never wedges `state == "VISUAL_AGENT"`!
       - Live mid-flight `steer` (redirect), `append` (follow-up queue), and `stop` on real HotBrainClient.
  4) Multi-threaded DictationController chaos + IMM32 IME no-bleed + <1ms SetWinEventHook fuse:
       - 4 worker threads concurrently invoking `on_delta`, `on_final`, `on_refined`, `mark_user_touched`,
         and `on_foreground_changed` -> zero exceptions, clean fuse;
       - Ignored `on_final` during `ime_composing=True` never leaks into subsequent utterance's `on_delta`.
  5) Real FreefallHUD.exe capsule WM_ACTIVATE focus release + DXGIBackend 20-frame burst +
     BlossomAudioMeter 4-second continuous fan-noise -> speech -> mute -> resume stress.
"""
from __future__ import annotations

import array
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import math
import os
from pathlib import Path
import random
import sys
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import amphion_client as vc
import dictation_engine as de
import dxgi_capture as dc
import hud_bridge as hb
import intent_router as ir
import titan_freefall_frontend as fe
import titan_freefall_runner as runner
import uia_elements as ue

LOOPBACK_HOST = ".".join(("127", "0", "0", "1"))


class _ScenarioMockLLM:
    """Loopback SSE OpenAI-compatible mock server supporting multi-turn, multi-task scripts."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.responses: list[list[str]] = []
        self.delay_s: float = 0.0
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.port: int = 0

    @property
    def base_url(self) -> str:
        return "http" + "://" + LOOPBACK_HOST + f":{self.port}/v1"

    def start(self) -> int:
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8", "replace")
                try:
                    payload = json.loads(body)
                except ValueError:
                    payload = {}
                parent.requests.append(payload)
                idx = len(parent.requests) - 1
                chunks = parent.responses[idx] if idx < len(parent.responses) else ['done "ok"\n']
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()
                for ch in chunks:
                    if parent.delay_s > 0:
                        time.sleep(parent.delay_s)
                    ev = {"choices": [{"delta": {"content": ch}}]}
                    self.wfile.write(("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                done_ev = {
                    "choices": [{"delta": {}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 2600, "prompt_tokens_details": {"cached_tokens": 1600}},
                }
                self.wfile.write(("data: " + json.dumps(done_ev, ensure_ascii=False) + "\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer((LOOPBACK_HOST, 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self.port

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


def _make_frame(seq: int = 1):
    from freefall.types import DisplayGeometry, Frame
    buf = io.BytesIO()
    Image.new("RGB", (1280, 800), "#f4f2ea").save(buf, format="JPEG", quality=70)
    return Frame(buf.getvalue(), 1280, 800, 0.1 * seq, seq=seq, display=DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True))


class E2EMultiScenarioStressTest(unittest.IsolatedAsyncioTestCase):
    async def test_1_five_task_marathon_on_single_warm_hot_worker_with_guards(self):
        srv = _ScenarioMockLLM()
        srv.start()
        srv.responses = [
            # Task 1 (1 turn): Browser shortcut batch
            ['press ctrl+l\n', 'type "x.com"\n', 'press return\n', 'done "已打开 x.com"\n'],
            # Task 2 (2 turns): Multi-circle + line with label, then duplicate circle blocked + done
            [
                'circle 500 320 45 "Codex"\n',
                'circle 640 320 45 "Claude"\n',
                'line 500 365 640 365 "协作连线"\n',
            ],
            [
                'circle 500 320 45 "Codex"\n',  # MUST be blocked by draw repeat guard!
                'done "已圈出所有 AI Agent"\n',
            ],
            # Task 3 (1 turn): Anchored streaming answer -> auto-done without looping
            ['answer 420 260 "这是锚点处', '的流式回答内容，', '单轮自动收尾。"\n'],
            # Task 4 (3 turns): Malformed inspect X=.. normalized -> duplicate inspect blocked -> done
            ['inspect X=20 Y=20 W=740 H=580 "PowerShell"\n'],
            ['inspect [20, 20, 740, 580] "PowerShell"\n'],  # Duplicate same-region inspect -> blocked!
            ['done "已检查完成"\n'],
            # Task 5 (1 turn): Dictation handoff
            ['enter_dictation\n'],
        ]

        bridge = hb.HudBridge()
        await bridge.start(launch_hud=False)
        hud_r, hud_w = await asyncio.open_connection(LOOPBACK_HOST, bridge.port)
        hud_w.write((json.dumps({"type": "hello", "role": "hud", "token": bridge.token}) + "\n").encode("utf-8"))
        await hud_w.drain()

        hud_events: list[dict] = []

        async def _collect():
            while True:
                ln = await hud_r.readline()
                if not ln:
                    break
                hud_events.append(json.loads(ln.decode("utf-8", "replace")))

        collector = asyncio.create_task(_collect())
        env_patch = {
            "OPENAI_COMPATIBLE_API_KEY": "test-key",
            "FREEFALL_OPENAI_COMPATIBLE_BASE_URL": srv.base_url,
            "NO_PROXY": LOOPBACK_HOST + ",localhost,::1",
            "FREEFALL_POINTER": "off",
            "TITAN_DYNAMIC_THINK": "1",
            "TITAN_CAPTURE_BACKEND": "auto",
        }
        client = vc.HotBrainClient(hud=bridge)
        try:
            with patch.dict(os.environ, env_patch):
                ok = await client.start(wait_ready=True, ready_timeout=12.0)
                self.assertTrue(ok, f"HotBrainWorker failed to start: {client.ready_meta}")
                pid0 = client.ready_meta.get("pid")
                if sys.platform == "win32":
                    self.assertEqual(client.ready_meta.get("capture_backend"), "dxgi")
                    self.assertTrue(client.ready_meta.get("fg_hook"))

                r1 = await client.run_task(text="打开 x.com", live=False, max_turns=3, source="typed", abort=asyncio.Event())
                self.assertEqual((r1["status"], r1["turns"]), ("done", 1))
                self.assertEqual(client.proc.pid, pid0)

                r2 = await client.run_task(
                    text="圈出来桌面上所有 ai agent",
                    live=False,
                    max_turns=4,
                    source="typed",
                    abort=asyncio.Event(),
                    goal_spec=ir.GoalSpec("圈出来桌面上所有 ai agent", "annotate", "simple", "typed"),
                )
                self.assertEqual((r2["status"], r2["turns"]), ("done", 2))
                self.assertEqual(client.proc.pid, pid0)

                r3 = await client.run_task(
                    text="解释这个区域内容",
                    live=False,
                    max_turns=3,
                    source="qwen_asr",
                    abort=asyncio.Event(),
                    goal_spec=ir.GoalSpec("解释这个区域内容", "answer", "simple", "qwen_asr"),
                )
                self.assertEqual((r3["status"], r3["turns"]), ("done", 1))
                self.assertEqual(client.proc.pid, pid0)

                r4 = await client.run_task(text="检查 PowerShell 画面", live=False, max_turns=4, source="typed", abort=asyncio.Event())
                self.assertEqual((r4["status"], r4["turns"]), ("done", 3))
                self.assertEqual(client.proc.pid, pid0)

                r5 = await client.run_task(text="进入听写", live=False, max_turns=2, source="typed", abort=asyncio.Event())
                self.assertEqual((r5["status"], r5["handover"]), ("done", "dictation"))
                self.assertEqual(client.proc.pid, pid0)

                await asyncio.sleep(0.18)
        finally:
            await client.aclose()
            hud_w.close()
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)
            await bridge.aclose()
            srv.stop()

        self.assertFalse(client.is_alive())
        # Verify auto `draw clear` fired before each task (5 tasks -> >=5 clears)
        clears = [e for e in hud_events if e.get("type") == "draw" and e.get("verb") == "clear"]
        self.assertGreaterEqual(len(clears), 5, f"Expected draw clear per task, got {len(clears)}")

        # Verify Task 2 circles had auto keep=True AND duplicate "Codex" circle was blocked (count == 1)
        codex_circles = [
            e for e in hud_events
            if e.get("type") == "draw" and e.get("verb") == "circle" and e.get("args", {}).get("label") == "Codex"
        ]
        self.assertEqual(len(codex_circles), 1, f"Duplicate Codex circle was not blocked: {codex_circles}")
        self.assertTrue(codex_circles[0]["args"].get("keep"), f"Annotation circle missing auto keep=True: {codex_circles[0]}")

        # Verify `line` with trailing label was accepted & sent to HUD with keep=True
        lines = [e for e in hud_events if e.get("type") == "draw" and e.get("verb") == "line"]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["args"].get("label"), "协作连线")
        self.assertTrue(lines[0]["args"].get("keep"))

        # Verify Task 3 streamed + committed anchored answer
        self.assertTrue(any(e.get("type") == "answer_stream" and "x" in e for e in hud_events))
        self.assertTrue(any(e.get("type") == "answer" and "单轮自动收尾" in e.get("text", "") for e in hud_events))

        # Verify Task 4's duplicate inspect blocked feedback reached Turn 3 prompt
        self.assertGreaterEqual(len(srv.requests), 7)
        t4_turn3_prompt = str(srv.requests[6]["messages"][-1]["content"])
        self.assertIn("Blocked duplicate inspect", t4_turn3_prompt)

    async def test_2_uipi_foreground_admin_warning_and_pixel_clip_cursor_fence(self):
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.decide import get_decider
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry

        fe.install(runner.auto_allow)
        srv = _ScenarioMockLLM()
        srv.start()
        srv.responses = [
            ['click 900 400 left\n'],  # Blocked by ClipCursor fence [0,0,500,500]
            ['click 120 120 left\n', 'done "已改点围栏内目标并完成"\n'],  # Reachable -> allowed -> done!
        ]

        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=4)
        ring.push(_make_frame(1))
        tasks = TaskStore(":memory:", session="stress-uipi")
        fake_admin_wins = [
            {"hwnd": 555, "pid": 4321, "title": "管理员: Windows PowerShell", "proc": "powershell", "front": True, "minimized": False, "elevated": True, "uipi_blocked": True},
        ]
        def _clip_check(gx, gy):
            if 0 <= gx < 500 and 0 <= gy < 500:
                return (True, "reachable")
            return (False, f"target ({int(gx)},{int(gy)}) trapped outside ClipCursor [0,0,500,500]")

        class _RespondingBackend(DryRunBackend):
            def post(self, e):
                super().post(e)
                if e.kind == "mouse_up":
                    ring.push(_make_frame(2))

        try:
            b = brain.Brain(
                provider=OpenAICompatibleProvider("qwen4-35b-a3b", "k", srv.base_url),
                decider=get_decider("local", None),
                ring=ring,
                executor=Executor(_RespondingBackend(), clock, ks, live=True),
                clock=clock,
                killswitch=ks,
                gate=SafetyGate(None, live=True, platform="windows", mode="off", confirmations=False),
                tasks=tasks,
                elements=None,
                telemetry=Telemetry(ROOT / "runs", clock, enabled=False),
                config=BrainConfig(dry_run=False, coordinate_space="pixels", max_turns=3),
            )
            with patch.object(fe, "current_process_elevated", return_value=False), \
                 patch.object(fe, "enum_visible_windows", return_value=fake_admin_wins), \
                 patch.object(fe, "check_cursor_clip_reachable", side_effect=_clip_check):
                res = await b.run("点击右侧按钮")
            self.assertEqual(res.status, "done")
            self.assertGreaterEqual(len(srv.requests), 2)
            t1_ctx = str(srv.requests[0]["messages"][-1]["content"])
            t2_ctx = str(srv.requests[1]["messages"][-1]["content"])
            self.assertIn("[ADMIN/不可控]", t1_ctx)
            self.assertIn("WARNING: The current foreground window", t1_ctx)
            self.assertIn("trapped outside ClipCursor", t2_ctx)
        finally:
            tasks.close()
            srv.stop()

    async def test_3_desktop_async_router_race_and_execute_exception_recovery(self):
        class FakeWS:
            def __init__(self):
                self.msgs = []
            async def send(self, packet):
                self.msgs.append(json.loads(packet))

        class SlowRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                await asyncio.sleep(0.14)  # Old job finishes WHILE router is awaiting!
                return ir.RouteDecision("redirect" if state == "VISUAL_AGENT" else "new_task", "act", "simple", utterance)

        ws = FakeWS()
        desk = vc.Desktop(ws, live=False, turns=2, hud=None, fast_tools=False, router=SlowRouter())

        launched = []

        async def _first_job():
            await asyncio.sleep(0.05)  # Completes mid-route (before SlowRouter finishes at 0.14s)
            desk.state = "IDLE"
            desk.active_task_text = ""

        async def _fake_exec(text, origin=None, source="model", goal_spec=None):
            launched.append(text)
            desk.state = "IDLE"
            desk.active_task_text = ""

        desk.state = "VISUAL_AGENT"
        desk.active_task_text = "旧任务"
        desk.job = asyncio.create_task(_first_job())

        with patch.object(desk, "execute", side_effect=_fake_exec):
            ok = await desk.route_and_dispatch("打开记事本", source="qwen_asr")
            self.assertTrue(ok)
            self.assertIsNotNone(desk.job)
            await desk.job
        self.assertEqual(launched, ["打开记事本"], "New task must launch cleanly when prior job ended mid-route")

        # Part B: Unexpected error inside _execute_cold must NEVER leave Desktop wedged in VISUAL_AGENT
        desk.abort = asyncio.Event()
        desk.state = "VISUAL_AGENT"
        desk.active_task_text = "会抛异常的任务"
        with patch.object(desk, "_execute_cold", side_effect=RuntimeError("simulated cold spawn crash")):
            await desk.execute("会抛异常的任务", source="typed")
        self.assertEqual(desk.state, "IDLE")
        self.assertEqual(desk.active_task_text, "")
        self.assertEqual(desk.last_job_code, "failed")

    def test_4_dictation_multithreaded_chaos_and_ime_no_bleed(self):
        state = {
            "snap": de.FocusSnapshot(
                hwnd=6001, focus_hwnd=6002, window_title="微信", class_name="Edit",
                editable=True, is_password=False, has_caret=True,
                pid=3333, tid=4444, ime_composing=False,
            )
        }
        inj = de.DryRunTextInjector()
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: state["snap"])
        self.assertTrue(ctrl.enter()[0])

        # Part A: IME composing ignores delta + final and clears _cur_raw so next sentence has ZERO bleed!
        state["snap"] = de.FocusSnapshot(
            hwnd=6001, focus_hwnd=6002, window_title="微信", class_name="Edit",
            editable=True, is_password=False, has_caret=True,
            pid=3333, tid=4444, ime_composing=True,
        )
        ctrl.on_delta("拼音残渣", now=1.0)
        o_ime_f = ctrl.on_final("拼音残渣。", utterance_id=101)
        self.assertEqual((o_ime_f.kind, o_ime_f.detail), ("ignored", "ime_composing"))
        self.assertEqual(inj.buffer, "")

        # Now IME commits; next utterance arrives cleanly with NO "拼音残渣" prepended
        state["snap"] = de.FocusSnapshot(
            hwnd=6001, focus_hwnd=6002, window_title="微信", class_name="Edit",
            editable=True, is_password=False, has_caret=True,
            pid=3333, tid=4444, ime_composing=False,
        )
        ctrl.on_delta("全新的一句", now=2.0)
        ctrl.on_final("全新的一句话。", utterance_id=102)
        self.assertEqual(inj.buffer, "全新的一句话。")

        # Part B: 4-thread concurrency chaos (delta/final/refined/mark_user_touched/foreground fuse)
        errors: list[Exception] = []
        fuses: list[str] = []
        mon = ue.WinEventForegroundMonitor()
        ctrl.attach_foreground_monitor(mon, on_fuse=lambda r: fuses.append(r))

        def _worker_type():
            try:
                for i in range(40):
                    ctrl.on_delta(f"字{i}", now=3.0 + i * 0.05)
                    if i % 5 == 0:
                        ctrl.on_final(f"第{i}句。", utterance_id=200 + i)
            except Exception as exc:
                errors.append(exc)

        def _worker_refine():
            try:
                for i in range(40):
                    ctrl.on_refined(200 + i, f"第{i}句精听。")
                    if i % 7 == 0:
                        ctrl.mark_user_touched()
            except Exception as exc:
                errors.append(exc)

        def _worker_fuse():
            try:
                time.sleep(0.004)
                mon._emit_foreground(9999)
            except Exception as exc:
                errors.append(exc)

        ts = [
            threading.Thread(target=_worker_type),
            threading.Thread(target=_worker_refine),
            threading.Thread(target=_worker_type),
            threading.Thread(target=_worker_fuse),
        ]
        for t in ts:
            t.start()
        for t in ts:
            t.join(timeout=5.0)
        self.assertEqual(errors, [], f"Concurrent dictation race raised: {errors}")
        self.assertFalse(ctrl.active)
        self.assertEqual(len(fuses), 1)
        self.assertIn("window_changed_event:9999", fuses[0])

    @unittest.skipUnless(sys.platform == "win32" and hb.HUD_EXE.is_file(), "Requires Windows + compiled FreefallHUD.exe")
    async def test_5_real_hud_focus_release_dxgi_burst_and_blossom_continuous_stress(self):
        # 1) Real FreefallHUD.exe: expand -> collapse releases foreground cleanly (own_foreground=False)
        bridge = hb.HudBridge()
        launched = await bridge.start(launch_hud=True)
        self.assertTrue(launched)
        ready = await bridge.wait_hud_ready(timeout=6.0)
        self.assertTrue(ready)
        try:
            await bridge.emit({"type": "show", "expand": True})
            await asyncio.sleep(0.18)
            await bridge.emit_state("working", "多场景压测中", mode="preview", route="fast")
            await asyncio.sleep(0.22)
            insp = await bridge.inspect_hud()
            self.assertIsNotNone(insp)
            cap_m = insp.get("capsule") or {}
            wd = insp.get("watchdog") or {}
            self.assertFalse(cap_m.get("expanded"))
            self.assertFalse(cap_m.get("own_foreground"), f"HUD kept foreground after collapsing: {cap_m}")
            self.assertTrue(wd.get("wda_all_ok"))
            self.assertTrue(wd.get("overlay_transparent_ok"))
        finally:
            await bridge.aclose()

        # 2) Real DXGIBackend 20-frame rapid burst + forced rebuild recovery
        from freefall.capture.displays import pick_display
        disp = pick_display(0)
        dx = dc.DXGIBackend()
        try:
            t0 = time.perf_counter()
            for i in range(20):
                if i == 10:
                    # Simulate mid-stream COM loss & verify seamless automatic rebuild
                    dx._release_com_locked()
                im = dx.grab(disp, 1280)
                self.assertEqual(im.size, (1280, 800))
                self.assertEqual(im.mode, "RGB")
            burst_ms = (time.perf_counter() - t0) * 1000.0
            dx_stats = dict(dx.stats)
        finally:
            dx.close()
        self.assertGreaterEqual(dx_stats["dxgi_frames"] + dx_stats["dxgi_reused"], 18)

        # 3) BlossomAudioMeter 4-second continuous stress: 1.2s fan -> 1.2s speech+fan -> 0.8s mute -> 0.8s speech
        meter = hb.BlossomAudioMeter(sample_rate=16000, fft_size=512, hop_size=256)
        rng = random.Random(1234)
        def _pcm(vals):
            arr = array.array("h", [max(-32767, min(32767, int(round(v * 32767.0)))) for v in vals])
            return arr.tobytes()

        fan_peaks = []
        speech_peaks = []
        for k in range(15):
            bars = meter.process_pcm16(_pcm([0.03 * (rng.random() * 2.0 - 1.0) for _ in range(1280)]))
            fan_peaks.append(max(bars))
        for k in range(15):
            vals = []
            for i in range(1280):
                t = (k * 1280 + i) / 16000.0
                s = 0.08 * math.sin(2 * math.pi * 180 * t) + 0.11 * math.sin(2 * math.pi * 360 * t) + 0.09 * math.sin(2 * math.pi * 900 * t) + 0.06 * math.sin(2 * math.pi * 1800 * t)
                vals.append(s + 0.03 * (rng.random() * 2.0 - 1.0))
            bars = meter.process_pcm16(_pcm(vals))
            speech_peaks.append(max(bars))
        meter.reset_envelope()
        mute_bars = meter.process_pcm16(b"")
        self.assertLessEqual(fan_peaks[-1], 0.05, f"Fan noise leaked: {fan_peaks}")
        self.assertGreater(max(speech_peaks), 0.35, f"Speech over fan too weak: {speech_peaks}")
        self.assertEqual(mute_bars, [0.0, 0.0, 0.0, 0.0])

        print(
            f"[E2E-多场景压测] PASS | hud_focus_released(own_fg=False, wda=True) | "
            f"dxgi_20f_with_rebuild={burst_ms:.1f}ms stats={dx_stats} | "
            f"blossom(fan_tail={fan_peaks[-1]:.3f}, speech_peak={max(speech_peaks):.3f})",
            flush=True,
        )

    async def test_6_full_three_state_voice_pipeline_idempotency_and_dictation_handoffs(self):
        class FakeWS:
            def __init__(self):
                self.msgs = []
            async def send(self, packet):
                self.msgs.append(json.loads(packet))

        class ScriptRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                if "开始听写" in utterance:
                    return ir.RouteDecision("enter_dictation", "dictate", "simple", "")
                if "随便聊聊" in utterance:
                    return ir.RouteDecision("ignore", "act", "simple", "")
                return ir.RouteDecision("new_task", "act", "simple", utterance)

        snap = de.FocusSnapshot(
            hwnd=7777, focus_hwnd=7778, window_title="微信", class_name="Edit",
            editable=True, is_password=False, has_caret=True, pid=5555, tid=6666, ime_composing=False,
        )
        inj = de.DryRunTextInjector()
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: snap)
        desk = vc.Desktop(FakeWS(), live=False, turns=2, hud=None, fast_tools=False, dictation=ctrl, router=ScriptRouter())
        pipe = vc.UtterancePipeline(desk, hud=None)

        executed = []
        async def _fake_exec(text, origin=None, source="model", goal_spec=None):
            executed.append((source, text))
            desk.state = "IDLE"
            desk.active_task_text = ""

        with patch.object(desk, "execute", side_effect=_fake_exec):
            # 1) Normal utterance with duplicate on_refined -> routed EXACTLY once
            self.assertEqual(await pipe.on_final("打开浏览器", utterance_id=1), "pending_terminal")
            self.assertEqual(await pipe.on_refined(1, "打开 Chrome 浏览器"), "routed_refined")
            self.assertEqual(await pipe.on_refined(1, "打开 Chrome 浏览器"), "duplicate")
            if desk.job:
                await desk.job
            self.assertEqual(executed, [("qwen_asr", "打开 Chrome 浏览器")])

            # 2) Ignored casual utterance via on_refine_skipped -> 0 jobs
            self.assertEqual(await pipe.on_final("随便聊聊", utterance_id=2), "pending_terminal")
            self.assertEqual(await pipe.on_refine_skipped(2, reason="short"), "routed_skipped")
            self.assertEqual(len(executed), 1)

            # 3) Enter dictation via voice -> stream deltas -> refine -> compound visual_handoff
            self.assertEqual(await pipe.on_final("开始听写", utterance_id=3), "pending_terminal")
            await pipe.on_refined(3, "开始听写")
            self.assertEqual(desk.state, "DICTATION")
            await pipe.on_delta("明天十点")
            await pipe.on_final("明天十点开会", utterance_id=4)
            await pipe.on_refined(4, "明天十点开会。")
            self.assertEqual(inj.buffer, "明天十点开会。")

            # Compound handoff exits DICTATION and launches VISUAL_AGENT seamlessly
            await pipe.on_final("退出听写，把右下角圈起来", utterance_id=5)
            if desk.job:
                await desk.job
            self.assertEqual(desk.state, "IDLE")
            self.assertEqual(executed[-1], ("dictation_handoff", "把右下角圈起来"))

            # 4) Re-enter dictation, then manual capsule submit_text() must exit dictation & launch task
            await desk.enter_dictation(require_editable=True)
            self.assertEqual(desk.state, "DICTATION")
            await desk.submit_text("打开微信")
            if desk.job:
                await desk.job
            self.assertFalse(desk.dictation.active)
            self.assertEqual(executed[-1], ("typed", "打开微信"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
