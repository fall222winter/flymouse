"""Unit & integration tests for Streaming Dictation Mode, 3-state machine, LCP refinement, safety fuses, and dual-semantics."""
import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import amphion_client as vc
import dictation_engine as de
import hud_bridge as hb
import titan_freefall_frontend as fe
import titan_freefall_runner as runner

MOCK_API_BASE = "http" + "://localhost:17861/v1"


def _snap(hwnd=1001, title="无标题 - 记事本", cls="Edit", editable=True, is_password=False, has_caret=True):
    return de.FocusSnapshot(hwnd=hwnd, focus_hwnd=hwnd + 1, window_title=title, class_name=cls, editable=editable, is_password=is_password, has_caret=has_caret)


class DictationModeTest(unittest.IsolatedAsyncioTestCase):
    def test_1_streaming_say_half_type_half_and_multi_sentence_append(self):
        inj = de.DryRunTextInjector()
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: _snap())
        ok, info = ctrl.enter()
        self.assertTrue(ok)
        self.assertEqual(info, "无标题 - 记事本")

        # Sentence 1 arrives in chunks -> appears mid-sentence BEFORE final!
        o1 = ctrl.on_delta("我现在正在", now=1.0)
        self.assertEqual(o1.kind, "typed")
        self.assertEqual(inj.buffer, "我现在正在")
        o2 = ctrl.on_delta("用这个功能", now=1.2)
        self.assertEqual(o2.kind, "typed")
        self.assertEqual(inj.buffer, "我现在正在用这个功能")
        ctrl.on_final("我现在正在用这个功能发消息。", utterance_id=1)
        self.assertEqual(inj.buffer, "我现在正在用这个功能发消息。")

        # Sentence 2 appends seamlessly without interrupting Sentence 1!
        ctrl.on_delta("这是第二句", now=2.0)
        ctrl.on_final("这是第二句话。", utterance_id=2)
        self.assertEqual(inj.buffer, "我现在正在用这个功能发消息。这是第二句话。")
        self.assertEqual(len(ctrl.segments), 2)

    def test_2_tail_only_lcp_refinement_and_safety_guards(self):
        inj = de.DryRunTextInjector()
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: _snap())
        ctrl.enter()

        # Utterance 1 has typo "CROM" -> Qwen3-ASR refines to "Chrome" via minimal LCP Backspace
        ctrl.on_delta("打开 CROM 浏览器", now=1.0)
        ctrl.on_final("打开 CROM 浏览器", utterance_id=1)
        self.assertEqual(inj.buffer, "打开 CROM 浏览器")
        r1 = ctrl.on_refined(1, "打开 Chrome 浏览器")
        self.assertEqual(r1.kind, "refined")
        self.assertEqual(r1.backspaces, len("ROM 浏览器"))  # "打开 C" is shared prefix!
        self.assertEqual(inj.buffer, "打开 Chrome 浏览器")

        # Start Utterance 2 -> late refinement for Utterance 1 MUST be ignored (never corrupt newer text!)
        ctrl.on_delta("继续写第二句", now=2.0)
        ctrl.on_final("继续写第二句", utterance_id=2)
        r_late = ctrl.on_refined(1, "打开 Edge 浏览器")
        self.assertEqual(r_late.kind, "ignored")
        self.assertEqual(r_late.detail, "not_tail")
        self.assertEqual(inj.buffer, "打开 Chrome 浏览器继续写第二句")

        # Human touches keyboard -> refinement for tail MUST be skipped
        ctrl.mark_user_touched()
        r_touched = ctrl.on_refined(2, "继续写第二句话")
        self.assertEqual(r_touched.kind, "ignored")
        self.assertEqual(r_touched.detail, "user_touched")

        # Huge edit (> 32 chars Backspace) -> bounded guard blocks hallucination wipe
        ctrl.on_final("这是一段很长很长很长很长很长很长很长很长很长很长很长很长很长的测试句子", utterance_id=3)
        r_huge = ctrl.on_refined(3, "完全不相关的替换内容")
        self.assertEqual(r_huge.kind, "ignored")
        self.assertTrue(r_huge.detail.startswith("edit_too_large"))

    def test_3_control_commands_anti_false_send_and_undo(self):
        inj = de.DryRunTextInjector()
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: _snap(), allow_voice_send=True)
        ctrl.enter()

        # Body prose containing "发送" MUST NOT trigger Enter!
        ctrl.on_delta("我明天发送", now=1.0)
        ctrl.on_delta("文件给你。", now=1.2)
        ctrl.on_final("我明天发送文件给你。", utterance_id=1)
        self.assertEqual(inj.buffer, "我明天发送文件给你。")
        self.assertNotIn(("enter",), inj.events)

        # Standalone "发送" alone is ALSO NOT a send command (typed as text, never accidental Enter)
        ctrl.on_delta("发送", now=2.0)
        ctrl.on_final("发送", utterance_id=2)
        self.assertNotIn(("enter",), inj.events)
        self.assertEqual(inj.buffer, "我明天发送文件给你。发送")

        # Standalone "撤销上一句" is held back during delta and removes exactly "发送" (2 chars)
        o_hold = ctrl.on_delta("撤销上一", now=3.0)
        self.assertEqual(o_hold.detail, "holding_potential_command")
        o_undo = ctrl.on_final("撤销上一句。", utterance_id=3)
        self.assertEqual(o_undo.kind, "command")
        self.assertEqual(o_undo.detail, "undo_last")
        self.assertEqual(o_undo.backspaces, 2)
        self.assertEqual(inj.buffer, "我明天发送文件给你。")

        # Standalone "换行" sends Shift+Enter; standalone "发送消息" sends Enter
        o_nl = ctrl.on_final("换行", utterance_id=4)
        self.assertEqual(o_nl.detail, "newline")
        self.assertIn(("shift_enter",), inj.events)
        o_send = ctrl.on_final("发送消息。", utterance_id=5)
        self.assertEqual(o_send.detail, "sent_enter")
        self.assertIn(("enter",), inj.events)

        # Compound handoff "退出听写，帮我把右上角圈起来" exits dictation and returns visual handoff text
        o_hand = ctrl.on_final("退出听写，帮我把右上角圈起来", utterance_id=6)
        self.assertEqual(o_hand.kind, "command")
        self.assertEqual(o_hand.detail, "visual_handoff")
        self.assertEqual(o_hand.handoff_text, "帮我把右上角圈起来")
        self.assertFalse(ctrl.active)

    def test_4_window_switch_and_password_field_fuse_trip_immediately(self):
        state = {"snap": _snap(hwnd=2001, title="微信")}
        inj = de.DryRunTextInjector()
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: state["snap"])
        self.assertTrue(ctrl.enter()[0])

        # Window changes mid-dictation -> fuse trips on very next delta, ZERO chars injected to wrong window!
        state["snap"] = _snap(hwnd=9999, title="PowerShell")
        out = ctrl.on_delta("不应该打进终端的字", now=1.0)
        self.assertEqual(out.kind, "fuse_tripped")
        self.assertIn("window_changed", out.detail)
        self.assertFalse(ctrl.active)
        self.assertEqual(inj.buffer, "")

        # Password field refuses entry AND trips fuse if focus lands on password mid-session
        state["snap"] = _snap(hwnd=3001, title="登录密码", is_password=True, editable=False)
        ok_pw, _ = ctrl.enter()
        self.assertFalse(ok_pw)

        state["snap"] = _snap(hwnd=3002, title="记事本", is_password=False, editable=True)
        self.assertTrue(ctrl.enter()[0])
        state["snap"] = _snap(hwnd=3002, title="记事本", is_password=True, editable=False)
        out_pw = ctrl.on_delta("secret123", now=2.0)
        self.assertEqual(out_pw.kind, "fuse_tripped")
        self.assertEqual(out_pw.detail, "password_field")
        self.assertEqual(inj.buffer, "")

    async def test_5_three_state_machine_path_a_entry_and_dual_semantics_append_vs_interrupt(self):
        import intent_router as ir

        ws_msgs = []
        class FakeWS:
            async def send(self, packet):
                ws_msgs.append(json.loads(packet))

        class StubRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                if "输入你好世界" in utterance:
                    return ir.RouteDecision("enter_dictation", "dictate", "simple", "你好世界")
                if "顺便" in utterance:
                    return ir.RouteDecision("append", "annotate", "simple", utterance)
                if "不是这个" in utterance:
                    return ir.RouteDecision("redirect", "act", "simple", utterance)
                return ir.RouteDecision("new_task", "act", "simple", utterance)

        inj = de.DryRunTextInjector()
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: _snap(hwnd=4001, title="记事本"))
        desk = vc.Desktop(FakeWS(), False, 10, fast_tools=False, dictation=ctrl, router=StubRouter())

        # Path A: focused in editable box + semantic enter_dictation -> enters DICTATION with 0 visual jobs!
        await desk.submit({"type": "tool_call", "frame": 1, "name": "delegate", "arguments": {"kind": "task", "text": "帮我输入你好世界"}})
        self.assertEqual(desk.state, "DICTATION")
        self.assertIsNone(desk.job)
        self.assertEqual(inj.buffer, "你好世界")

        # Duplicate 4B delegate while dictating is ignored; user.text deltas + refined update buffer directly
        await desk.submit({"type": "tool_call", "frame": 2, "name": "delegate", "arguments": {"kind": "task", "text": "继续说话"}})
        self.assertIsNone(desk.job)
        await desk.handle_dictation_delta("今天测 CROM")
        await desk.handle_dictation_final("今天测 CROM", utterance_id=7)
        await desk.handle_dictation_refined(7, "今天测 Chrome")
        self.assertEqual(inj.buffer, "你好世界今天测 Chrome")

        # Exit dictation via cancel
        await desk.submit({"type": "tool_call", "frame": 3, "name": "delegate", "arguments": {"kind": "cancel", "text": "cancel"}})
        self.assertEqual(desk.state, "IDLE")

        # Dual semantics in VISUAL_AGENT: Append writes mode="append", Redirect writes mode="interrupt"
        with tempfile.TemporaryDirectory(dir=ROOT / "runs", prefix="voice-dual-") as folder:
            steer_path = Path(folder) / "steer.jsonl"
            async def fake_exec(text, origin=None, source="model", goal_spec=None):
                desk.steer_file = steer_path
                try:
                    await desk.abort.wait()
                finally:
                    desk.steer_file = None
            with patch.object(desk, "execute", fake_exec):
                await desk.submit({"type": "tool_call", "frame": 10, "name": "delegate", "arguments": {"kind": "task", "text": "打开Chrome浏览器"}})
                await asyncio.sleep(0)
                await desk.submit({"type": "tool_call", "frame": 11, "name": "delegate", "arguments": {"kind": "task", "text": "顺便帮我圈出用量限额"}})
                await desk.submit({"type": "tool_call", "frame": 12, "name": "delegate", "arguments": {"kind": "task", "text": "不是这个，改成打开计算器"}})
                await desk.stop()
            rows = [json.loads(ln) for ln in steer_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual([(r["mode"], r["text"]) for r in rows], [
                ("append", "顺便帮我圈出用量限额"),
                ("interrupt", "不是这个，改成打开计算器"),
            ])

    async def test_6_enter_dictation_parser_and_appended_goal_continuation_in_focus_brain(self):
        from PIL import Image
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.commands import Command
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        from freefall.types import DisplayGeometry, Frame
        import freefall.commands as ff_commands
        import freefall.providers.openai_compatible as compat

        fe.install(runner.auto_allow)
        c = ff_commands.parse_line("enter_dictation")
        self.assertIsInstance(c, Command)
        self.assertEqual(c.verb, "enter_dictation")

        # Verify FocusBrain executes Turn 1 goal, seamlessly pops appended goal without aborting Turn 1, then hands over via enter_dictation!
        with tempfile.TemporaryDirectory(dir=ROOT / "runs", prefix="voice-app-") as folder:
            stop = Path(folder) / "stop"
            steer = Path(folder) / "steer.jsonl"
            buf = io.BytesIO()
            Image.new("RGB", (640, 400), "#f6f2e9").save(buf, format="JPEG", quality=70)
            clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=4)
            ring.push(Frame(buf.getvalue(), 640, 400, 0.01, display=DisplayGeometry(1, 0, 0, 1280, 800, 1.0, True)))
            tasks = TaskStore(":memory:", session="append-handoff")
            seen_tasks = []
            turn_idx = 0

            async def fake_sse(*a, **kw):
                nonlocal turn_idx
                turn_idx += 1
                seen_tasks.append(str(kw["payload"]["messages"][-1]["content"]))
                kw["timing"].mark_headers()
                if turn_idx == 1:
                    # Queue an appended goal mid-flight (must NOT interrupt Turn 1!)
                    steer.write_text(json.dumps({"mode": "append", "text": "然后聚焦输入框开始听写"}, ensure_ascii=False) + "\n", encoding="utf-8")
                    await asyncio.sleep(0.08)
                    yield {"choices": [{"delta": {"content": 'press ctrl+t\ndone "已开标签页"\n'}}]}
                else:
                    yield {"choices": [{"delta": {"content": "enter_dictation\n"}}]}

            b = brain.Brain(
                provider=OpenAICompatibleProvider("qwen4-35b-a3b", "k", MOCK_API_BASE),
                decider=None,
                ring=ring,
                executor=Executor(DryRunBackend(), clock, ks, live=False),
                clock=clock,
                killswitch=ks,
                gate=SafetyGate(None, live=False, platform="windows", mode="off", confirmations=False),
                tasks=tasks,
                telemetry=Telemetry(ROOT / "runs", clock, enabled=False),
                config=BrainConfig(dry_run=True, coordinate_space="pixels", max_turns=4),
            )
            try:
                with patch.dict(os.environ, {"TITAN_VOICE_STOP": str(stop), "TITAN_DYNAMIC_THINK": "1"}), \
                     patch.object(compat, "sse_json", fake_sse):
                    res = await b.run("新建一个标签页")
            finally:
                tasks.close()

            self.assertEqual(res.status, "done")
            self.assertEqual(res.turns, 2)
            self.assertEqual(stop.with_name("handover").read_text(encoding="ascii").strip(), "dictation")
            self.assertIn("然后聚焦输入框开始听写", seen_tasks[1])

    @unittest.skipUnless(sys.platform == "win32" and hb.HUD_EXE.is_file(), "Requires compiled Windows FreefallHUD.exe")
    async def test_7_hud_dictating_state_4window_wda_and_mss_zero_leak(self):
        import mss

        bridge = hb.HudBridge()
        await bridge.start(launch_hud=False)
        env = dict(os.environ, FF_HUD_TOKEN=bridge.token)
        proc = subprocess.Popen(
            [str(hb.HUD_EXE), "--port", str(bridge.port), "--selftest"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        try:
            self.assertTrue(await bridge.wait_hud_ready(timeout=6.0))
            meta = bridge.hud_meta
            self.assertTrue(meta.get("affinity_ok"))
            self.assertEqual(meta.get("affinity"), 0x11)
            await bridge.emit_state("dictating", "听写直通 · 记事本", subtitle="边说边打中", mode="live", route="dictating")
            await bridge.emit({"type": "answer_stream", "text": "正在流式生成回答内容..."})
            await asyncio.sleep(0.25)

            sx = float(meta.get("dpi_scale_x") or 1.0)
            sy = float(meta.get("dpi_scale_y") or 1.0)
            region = {"left": int(round(125 * sx)), "top": int(round(125 * sy)), "width": max(20, int(round(90 * sx))), "height": max(20, int(round(90 * sy)))}
            with mss.MSS() as sct:
                raw = sct.grab(region).raw
            leaked = sum(1 for i in range(0, len(raw), 4) if raw[i + 2] >= 245 and raw[i + 1] <= 10 and raw[i] >= 245)
            self.assertEqual(leaked, 0)
            print("[HUD-Dictating自检] phase=dictating + answer_stream | 4_win_WDA=0x11 | mss_leaked_px=0", flush=True)
        finally:
            await bridge.aclose()
            try:
                rc = proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                rc = proc.wait(timeout=2.0)
            self.assertEqual(rc, 0)

    @unittest.skipUnless(sys.platform == "win32" and hb.HUD_EXE.is_file(), "Requires compiled Windows FreefallHUD.exe")
    async def test_8_hud_tray_icon_visible_bounds_and_crash_watchdog_recovery(self):
        bridge = hb.HudBridge()
        launched = await bridge.start(launch_hud=True)
        self.assertTrue(launched)
        try:
            self.assertTrue(await bridge.wait_hud_ready(timeout=5.0))
            meta = bridge.hud_meta
            self.assertTrue(meta.get("tray_ok"), f"Expected tray_ok=True in normal HUD launch, got {meta}")
            self.assertTrue(meta.get("affinity_ok"))
            self.assertEqual(meta.get("affinity"), 0x11)
            self.assertTrue(bridge.is_hud_alive())

            # Exercise connecting -> show(expand=True) -> ready without crashing
            await bridge.emit_state("connecting", "正在连接 Titan 双 3090…", mode="preview")
            await bridge.emit({"type": "show", "expand": True})
            await asyncio.sleep(0.25)
            self.assertTrue(bridge.is_hud_alive())

            # Simulate unexpected HUD crash -> watchdog restart_hud() must cleanly relaunch & re-handshake
            old_pid = bridge._proc.pid
            bridge._proc.terminate()
            await asyncio.to_thread(bridge._proc.wait, 2.0)
            self.assertFalse(bridge.is_hud_alive())

            recovered = await bridge.restart_hud(timeout=5.0)
            self.assertTrue(recovered, "Expected restart_hud() to recover crashed FreefallHUD.exe")
            self.assertTrue(bridge.is_hud_alive())
            self.assertNotEqual(bridge._proc.pid, old_pid)
            self.assertTrue(bridge.hud_meta.get("tray_ok"))
            print(f"[HUD-Tray+Watchdog自检] tray_ok=True | crash_recovery_pid={old_pid}->{bridge._proc.pid} | WDA=0x11", flush=True)
        finally:
            await bridge.aclose()

        # Verify _run_interactive_with_hud aborts cleanly BEFORE calling lease() if HUD fails handshake
        lease_called = False
        def fake_lease(*a, **kw):
            nonlocal lease_called
            lease_called = True
            raise AssertionError("lease() must not be called when HUD handshake fails")

        class BrokenBridge:
            def __init__(self):
                self.commands = asyncio.Queue()
                self.closed = False
            async def start(self, **kw):
                return True
            async def wait_hud_ready(self, timeout=4.0):
                return False
            async def restart_hud(self, timeout=4.0):
                return False
            async def aclose(self):
                self.closed = True

        fake_args = type("Args", (), {"mode": "preview", "fast_tools": False, "windowless": True})()
        with patch.dict(os.environ, {"TITAN_NO_MSGBOX": "1"}), \
             patch.object(hb, "HudBridge", return_value=BrokenBridge()), \
             patch.object(vc, "lease", side_effect=fake_lease):
            await vc._run_interactive_with_hud(fake_args, {"front_steps": 10})
        self.assertFalse(lease_called)

    @unittest.skipUnless(sys.platform == "win32", "Windows named mutex single-instance test")
    def test_9_single_instance_mutex_blocks_duplicate_bat_launch(self):
        # 1) Direct mutex mutual exclusion & clean release
        test_name = f"Local\\FreefallTestMutex_{os.getpid()}"
        g1 = vc.SingleInstanceGuard(test_name)
        g2 = vc.SingleInstanceGuard(test_name)
        try:
            self.assertTrue(g1.acquire())
            self.assertFalse(g2.acquire())
            g1.release()
            self.assertTrue(g2.acquire())
        finally:
            g1.release()
            g2.release()

        # 2) Real duplicate launch of amphion_client.py preview --windowless exits rc=0 immediately without touching Titan
        holder = vc.SingleInstanceGuard()
        self.assertTrue(holder.acquire())
        try:
            env = dict(os.environ, TITAN_NO_MSGBOX="1", TEMP=str(ROOT), TMP=str(ROOT), TMPDIR=str(ROOT))
            proc = subprocess.run(
                [sys.executable, "-I", "-B", "-u", "-X", "utf8",
                 str(ROOT / "titan/amphion_client.py"), "preview", "--windowless", "--no-fast-tools"],
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            self.assertEqual(proc.returncode, 0, f"Duplicate launch failed: {proc.stdout}\n{proc.stderr}")
            self.assertIn("[单实例拦截]", proc.stdout)
        finally:
            holder.release()

    async def test_10_silent_room_4b_tool_calls_structurally_ignored_in_talk(self):
        """Step 2 structural proof: 4B tool_call / reply.done have ZERO routing authority in talk()."""
        import intent_router as ir

        router_calls = []
        class SpyRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                router_calls.append(utterance)
                return ir.RouteDecision("new_task", "act", "simple", utterance)

        dispatched = []
        class FakeSD:
            class RawInputStream:
                def __init__(self, *a, **kw): pass
                def __enter__(self): return self
                def __exit__(self, *a): return False

        class SilentStormWS:
            async def send(self, packet): pass
            def __aiter__(self):
                async def gen():
                    yield json.dumps({"type": "tool_call", "frame": 101, "name": "delegate", "arguments": {"kind": "task", "text": "帮我查一下，2023年全球智能手机出货量是多少？"}})
                    yield json.dumps({"type": "tool_call", "frame": 102, "name": "delegate", "arguments": {"kind": "task", "text": "好，我先看一下。"}})
                    yield json.dumps({"type": "reply.done", "text": "我确认一下刚才的回复。" * 10})
                    await asyncio.sleep(0.15)
                return gen()

        async def fake_execute(self_desk, text, origin=None, source="model", goal_spec=None):
            dispatched.append((source, text))

        with patch.object(vc, "audio_devices", return_value=FakeSD()), \
             patch.object(vc.Desktop, "execute", fake_execute):
            await vc.talk(SilentStormWS(), False, 10, hud=None, fast_tools=False, router=SpyRouter())

        self.assertEqual(router_calls, [], "Silent-room 4B hallucinations must NEVER invoke IntentRouter")
        self.assertEqual(dispatched, [], "Silent-room 4B hallucinations must NEVER spawn desktop jobs")

    def test_11_recipient_pid_tid_fuse_and_ime_composing_guard(self):
        state = {
            "snap": de.FocusSnapshot(
                hwnd=5001, focus_hwnd=5002, window_title="微信", class_name="Edit",
                editable=True, is_password=False, has_caret=True,
                pid=4242, tid=9001, ime_composing=False,
            )
        }
        inj = de.DryRunTextInjector()
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: state["snap"])
        self.assertTrue(ctrl.enter()[0])
        self.assertEqual((ctrl.locked_pid, ctrl.locked_tid), (4242, 9001))

        # 1) Active CJK IME composition pauses delta injection, final send, and retroactive Backspace
        state["snap"] = de.FocusSnapshot(
            hwnd=5001, focus_hwnd=5002, window_title="微信", class_name="Edit",
            editable=True, is_password=False, has_caret=True,
            pid=4242, tid=9001, ime_composing=True,
        )
        o_d = ctrl.on_delta("正在打拼音", now=1.0)
        self.assertEqual((o_d.kind, o_d.detail), ("ignored", "ime_composing"))
        self.assertEqual(inj.buffer, "")
        o_f = ctrl.on_final("发送消息", utterance_id=11)
        self.assertEqual((o_f.kind, o_f.detail), ("ignored", "ime_composing"))
        self.assertNotIn(("enter",), inj.events)
        o_r = ctrl.on_refined(11, "你好世界")
        self.assertEqual((o_r.kind, o_r.detail), ("ignored", "ime_composing"))

        # 2) Once IME commits (ime_composing=False), normal typing & refinement resume
        state["snap"] = de.FocusSnapshot(
            hwnd=5001, focus_hwnd=5002, window_title="微信", class_name="Edit",
            editable=True, is_password=False, has_caret=True,
            pid=4242, tid=9001, ime_composing=False,
        )
        o_ok = ctrl.on_final("你好世界。", utterance_id=12)
        self.assertEqual(o_ok.kind, "typed")
        self.assertEqual(inj.buffer, "你好世界。")

        # 3) Same hwnd reused with different pid/tid trips recipient fuse immediately
        state["snap"] = de.FocusSnapshot(
            hwnd=5001, focus_hwnd=5002, window_title="微信", class_name="Edit",
            editable=True, is_password=False, has_caret=True,
            pid=7777, tid=9001, ime_composing=False,
        )
        o_pid = ctrl.on_delta("危险字符", now=2.0)
        self.assertEqual(o_pid.kind, "fuse_tripped")
        self.assertIn("recipient_pid_changed", o_pid.detail)
        self.assertFalse(ctrl.active)
        self.assertEqual(inj.buffer, "你好世界。")

        # 4) Re-enter and check tid mismatch trips fuse as well
        state["snap"] = de.FocusSnapshot(
            hwnd=5001, focus_hwnd=5002, window_title="微信", class_name="Edit",
            editable=True, is_password=False, has_caret=True,
            pid=7777, tid=8888, ime_composing=False,
        )
        self.assertTrue(ctrl.enter()[0])
        state["snap"] = de.FocusSnapshot(
            hwnd=5001, focus_hwnd=5002, window_title="微信", class_name="Edit",
            editable=True, is_password=False, has_caret=True,
            pid=7777, tid=9999, ime_composing=False,
        )
        o_tid = ctrl.on_delta("线程变了", now=3.0)
        self.assertEqual(o_tid.kind, "fuse_tripped")
        self.assertIn("recipient_tid_changed", o_tid.detail)

        # 5) Real Win32 probe exposes pid/tid/ime_composing cleanly without crashing
        self.assertFalse(de.is_ime_composing(0))
        real = de.probe_focus_fast()
        self.assertIsInstance(real.pid, int)
        self.assertIsInstance(real.tid, int)
        self.assertIsInstance(real.ime_composing, bool)


if __name__ == "__main__":
    unittest.main(verbosity=2)
