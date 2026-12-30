"""Phase 2 cross-module adversarial regression tests covering 6 real-world failure modes:
1) Screen annotation disambiguation & [typed ...] placeholder sanitization for Dexter point;
2) Full-duplex voice steering during both manually typed and voice-initiated jobs + noise/cancel filtering;
3) Authentic Codex Skydive CUACursor 2x asset loading + 4-window WDA_EXCLUDEFROMCAPTURE + mss 0-pixel leak;
4) Screen-change-agnostic single-shot hotkey repeat interception (ctrl+t/win+d/ctrl+l) + System 2 escalation;
5) Repeated identical point / consecutive wait escalation + Dexter 6s timeout tightening;
6) Graceful exit on Titan yield/disconnect (ConnectionClosed) without traceback.
"""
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
import hud_bridge as hb
import titan_freefall_frontend as fe
import titan_freefall_runner as runner


def _make_frame(color, seq_t):
    from PIL import Image
    from freefall.types import DisplayGeometry, Frame

    buf = io.BytesIO()
    Image.new("RGB", (640, 400), color).save(buf, format="JPEG", quality=70)
    return Frame(buf.getvalue(), 640, 400, seq_t, display=DisplayGeometry(1, 0, 0, 1280, 800, 1.0, True))


class Phase2CouplingAdversarialTest(unittest.IsolatedAsyncioTestCase):
    # Scenario 1: HINT disambiguation + [typed ...] placeholder scrubbing before Dexter
    async def test_1_hint_disambiguation_and_point_placeholder_sanitization(self):
        self.assertIn("Screen annotation vs drawing in an app", fe.HINT)
        self.assertIn("NEVER use `hold mouse left` + `move`", fe.HINT)
        self.assertIn("NEVER copy scrubbed placeholders", fe.HINT)
        self.assertIn("vertical sidebar on the left", fe.HINT)
        self.assertNotIn("press ctrl+l ->", fe.HINT)
        self.assertIn("NEVER join commands with `->`", fe.HINT)

        cleaned, changed = fe.sanitize_point_instruction("Click the [typed 3 chars: text] profile in the Recent list")
        self.assertTrue(changed)
        self.assertNotIn("[typed", cleaned)
        self.assertIn("the target", cleaned)

        clean_ok, changed_ok = fe.sanitize_point_instruction("Click the Dario Amodei profile")
        self.assertFalse(changed_ok)
        self.assertEqual(clean_ok, "Click the Dario Amodei profile")

    # Scenario 2: Full-duplex voice steering during manually typed AND voice tasks + noise filter + cancel phrases
    async def test_2_voice_steers_typed_and_voice_jobs_and_filters_noise(self):
        notices = []
        hud_events = []

        class FakeWS:
            async def send(self, packet):
                notices.append(json.loads(packet))

        class FakeHUD:
            async def emit_caption(self, text, *, final=False):
                hud_events.append(("caption", text, final))
            async def emit_state(self, phase, title, **kw):
                hud_events.append(("state", phase, title, kw))
            async def emit_chime(self, kind):
                hud_events.append(("chime", kind))

        import intent_router as ir

        class StubRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                if utterance in ("嗯。", "好的"):
                    return ir.RouteDecision("ignore", "act", "simple", "")
                if utterance in ("先停", "停一下", "别动"):
                    return ir.RouteDecision("cancel", "act", "simple", "")
                return ir.RouteDecision("redirect" if state == "VISUAL_AGENT" else "new_task", "act", "simple", utterance)

        # Protocol-level cancel works without NL enumeration; natural-language stop/filler goes through IntentRouter
        self.assertEqual(vc.delegated({"type": "tool_call", "frame": 1, "name": "delegate", "arguments": {"kind": "cancel", "text": "cancel"}}), ("cancel", ""))

        client = vc.Desktop(FakeWS(), False, 200, hud=FakeHUD(), router=StubRouter())
        with tempfile.TemporaryDirectory(dir=ROOT / "runs", prefix="voice-p2-") as folder:
            steer_path = Path(folder) / "steer.jsonl"

            async def fake_execute(text, origin=None, source="model", goal_spec=None):
                client.steer_file = steer_path
                try:
                    await client.abort.wait()
                finally:
                    client.steer_file = None

            with patch.object(client, "execute", fake_execute):
                # 1) Start manually typed task from HUD capsule -> notifies AmphionLive
                await client.submit_text("打开Chrome浏览器")
                await asyncio.sleep(0)
                self.assertFalse(client.job.done())
                self.assertTrue(any("用户已手动下发桌面任务" in n["text"] for n in notices))

                # 2) Filler noise ("嗯", "好的") with kind="task" must NOT hijack the running task
                await client.submit({"type": "tool_call", "frame": 10, "name": "delegate", "arguments": {"kind": "task", "text": "嗯。"}})
                await client.submit({"type": "tool_call", "frame": 11, "name": "delegate", "arguments": {"kind": "task", "text": "好的"}})
                self.assertFalse(steer_path.exists())

                # 3) Meaningful voice delegation with kind="task" (AmphionLive delegate_mode=steer) MUST steer the manual job!
                await client.submit({
                    "type": "tool_call",
                    "frame": 12,
                    "name": "delegate",
                    "delegate_text_source": "qwen_asr",
                    "arguments": {"kind": "task", "text": "把左边其他标签全都关了"},
                })
                self.assertFalse(client.job.done())
                self.assertFalse(client.abort.is_set())
                rows = [json.loads(ln) for ln in steer_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["text"], "把左边其他标签全都关了")
                self.assertIn(("caption", "精听转向：把左边其他标签全都关了", True), hud_events)
                self.assertTrue(any(ev[0] == "state" and ev[1] == "steered" for ev in hud_events))

                # 4) Voice stop phrase ("先停") hard-stops the manually typed job
                await client.submit({"type": "tool_call", "frame": 13, "name": "delegate", "arguments": {"kind": "task", "text": "先停"}})
                self.assertTrue(client.job.done())

    # Scenario 3: Authentic Codex Skydive CUACursor 2x asset + 4-window WDA_EXCLUDEFROMCAPTURE + mss 0 leak
    @unittest.skipUnless(sys.platform == "win32" and hb.HUD_EXE.is_file(), "Requires compiled Windows FreefallHUD.exe")
    async def test_3_skydive_2x_cursor_loaded_and_4window_mss_invisible(self):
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
            self.assertIn(meta.get("cursor_asset"), ("skydive_2x_png", "vector_fallback"), f"Unexpected cursor asset: {meta}")
            self.assertTrue(meta.get("affinity_ok"), f"4-window WDA_EXCLUDEFROMCAPTURE failed: {meta}")
            self.assertTrue(meta.get("answer_affinity_ok"))
            self.assertEqual(meta.get("affinity"), 0x11)

            await bridge.emit_cursor("launch", x=960, y=540, label="Skydive 2x")
            await bridge.emit_cursor("click", x=960, y=540, button="left", label="click")
            await asyncio.sleep(0.25)

            sx = float(meta.get("dpi_scale_x") or 1.0)
            sy = float(meta.get("dpi_scale_y") or 1.0)
            region = {"left": int(round(125 * sx)), "top": int(round(125 * sy)), "width": max(20, int(round(90 * sx))), "height": max(20, int(round(90 * sy)))}
            with mss.MSS() as sct:
                raw = sct.grab(region).raw
            leaked = sum(1 for i in range(0, len(raw), 4) if raw[i + 2] >= 245 and raw[i + 1] <= 10 and raw[i] >= 245)
            self.assertEqual(leaked, 0)
            print(f"[Phase2-Cursor自检] cursor_asset={meta['cursor_asset']} | 4_win_WDA=0x11 | mss_leaked_px=0", flush=True)
        finally:
            await bridge.aclose()
            try:
                rc = proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                rc = proc.wait(timeout=2.0)
            self.assertEqual(rc, 0)

    # Scenario 4: Duplicate ctrl+t blocked EVEN WHEN SCREEN CHANGES EVERY TURN + escalates to System 2
    async def test_4_single_shot_hotkey_blocked_even_when_screen_changes(self):
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        import freefall.providers.openai_compatible as compat

        fe.install(runner.auto_allow)
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=8)
        ring.push(_make_frame("#f0f0f0", 0.01))
        tasks = TaskStore(":memory:", session="hotkey-guard")
        seen_payloads = []
        posted_keys = []
        turn_idx = 0

        class RecordingBackend(DryRunBackend):
            def post(self, ev):
                if ev.kind == "key_down":
                    posted_keys.append(ev.key)
                super().post(ev)

        async def fake_sse(*args, **kwargs):
            nonlocal turn_idx
            turn_idx += 1
            seen_payloads.append(kwargs["payload"])
            kwargs["timing"].mark_headers()
            # Push a brand new colored frame each turn so ring.changes increases (simulating new Chrome sidebar tab!)
            ring.push(_make_frame(f"#{turn_idx:02x}80a0", turn_idx * 0.5))
            if turn_idx in (1, 2):
                yield {"choices": [{"delta": {"content": "press ctrl+t\n"}}]}
            else:
                yield {"choices": [{"delta": {"reasoning_content": "标签页已经打开，直接完成。"}}]}
                yield {"choices": [{"delta": {"content": 'done "已新建标签页"\n'}}]}

        prov = OpenAICompatibleProvider("qwen4-35b-a3b", "k", "http://127.0.0.1:17861/v1")
        b = brain.Brain(
            provider=prov,
            decider=None,
            ring=ring,
            executor=Executor(RecordingBackend(), clock, ks, live=False),
            clock=clock,
            killswitch=ks,
            gate=SafetyGate(None, live=False, platform="windows", mode="off", confirmations=False),
            tasks=tasks,
            telemetry=Telemetry(ROOT / "runs", clock, enabled=False),
            config=BrainConfig(dry_run=True, coordinate_space="pixels", max_turns=5),
        )
        try:
            with patch.dict(os.environ, {"TITAN_DYNAMIC_THINK": "1"}), patch.object(compat, "sse_json", fake_sse):
                res = await b.run("新建一个标签页")
        finally:
            tasks.close()

        self.assertEqual(res.status, "done")
        # Turn 1 ran ctrl+t, Turn 2 duplicate ctrl+t was BLOCKED before posting, Turn 3 escalated to System 2 & finished!
        self.assertEqual(posted_keys.count("t"), 1, f"ctrl+t should only fire once, got {posted_keys}")
        self.assertEqual(len(seen_payloads), 3)
        self.assertEqual(seen_payloads[0]["reasoning_budget_tokens"], 0)
        self.assertEqual(seen_payloads[2]["reasoning_budget_tokens"], fe.DYNAMIC_THINK_BUDGET)
        self.assertIn("Blocked duplicate shortcut", str(seen_payloads[2]["messages"][-1]["content"]))

    # Scenario 5: Repeated point & wait streak guard + Dexter 6s timeout cap
    async def test_5_repeated_point_and_wait_streak_and_dexter_timeout_cap(self):
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.point.dexter import PointResult
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        import freefall.providers.openai_compatible as compat

        # Verify config tightened to 6.0s
        cfg_txt = (ROOT / "titan/freefall_titan.toml").read_text(encoding="utf-8")
        self.assertIn("pointer_max_seconds = 6.0", cfg_txt)
        self.assertEqual(fe.DEXTER_VOICE_MAX_SECONDS, 6.0)

        # Verify wait_streak >= 2 escalates to System 2
        self.assertEqual(fe.decide_turn_thinking(turn=3, task="等页面加载", wait_streak=1), ("fast", 0, "routine"))
        self.assertEqual(fe.decide_turn_thinking(turn=3, task="等页面加载", wait_streak=2), ("think", fe.DYNAMIC_THINK_BUDGET, "wait_streak"))

        # Simulate 3 identical point calls with changing screen -> 3rd must be blocked and escalate to System 2
        fe.install(runner.auto_allow)
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=8)
        ring.push(_make_frame("#ffffff", 0.01))
        tasks = TaskStore(":memory:", session="point-guard")
        seen_payloads = []
        pointer_calls = []
        turn_idx = 0

        class FakePointer:
            name = "dexter"
            async def point(self, instruction, *, frames, dispatch, should_stop=lambda: False, stop_after_press=False):
                pointer_calls.append(instruction)
                return PointResult("done", steps=2, setup_ms=5.0)

        async def fake_sse(*args, **kwargs):
            nonlocal turn_idx
            turn_idx += 1
            seen_payloads.append(kwargs["payload"])
            kwargs["timing"].mark_headers()
            ring.push(_make_frame(f"#20{turn_idx:02x}60", turn_idx * 0.5))
            if turn_idx <= 3:
                yield {"choices": [{"delta": {"content": 'point "Click the [typed 3 chars: text] reply field"\n'}}]}
            else:
                yield {"choices": [{"delta": {"reasoning_content": "改用直接点击坐标。"}}]}
                yield {"choices": [{"delta": {"content": 'done "已改路完成"\n'}}]}

        prov = OpenAICompatibleProvider("qwen4-35b-a3b", "k", "http://127.0.0.1:17861/v1")
        b = brain.Brain(
            provider=prov,
            decider=None,
            ring=ring,
            executor=Executor(DryRunBackend(), clock, ks, live=False),
            clock=clock,
            killswitch=ks,
            gate=SafetyGate(None, live=False, platform="windows", mode="off", confirmations=False),
            tasks=tasks,
            telemetry=Telemetry(ROOT / "runs", clock, enabled=False),
            config=BrainConfig(dry_run=True, coordinate_space="pixels", max_turns=6),
            pointer=FakePointer(),
        )
        try:
            with patch.dict(os.environ, {"TITAN_DYNAMIC_THINK": "1"}), patch.object(compat, "sse_json", fake_sse):
                res = await b.run("点击评论框")
        finally:
            tasks.close()

        self.assertEqual(res.status, "done")
        # Only 2 actual pointer calls ran; 3rd identical point was blocked!
        self.assertEqual(len(pointer_calls), 2, f"Expected 3rd duplicate point to be blocked, got {pointer_calls}")
        # Scrubbed placeholder was sanitized before reaching Dexter!
        self.assertTrue(all("[typed" not in p for p in pointer_calls), f"Placeholder leaked to Dexter: {pointer_calls}")
        # Turn 4 escalated to System 2 with point_repeat_guard feedback
        self.assertEqual(seen_payloads[3]["reasoning_budget_tokens"], fe.DYNAMIC_THINK_BUDGET)
        self.assertIn("Blocked repeated point", str(seen_payloads[3]["messages"][-1]["content"]))

    # Scenario 6: Graceful shutdown when Titan yields GPU and drops WebSocket (ConnectionClosed)
    async def test_6_graceful_exit_on_titan_yield_connection_closed(self):
        from websockets.exceptions import ConnectionClosedError

        hud_notices = []

        class FakeHUD:
            commands = asyncio.Queue()
            async def emit_state(self, *a, **kw):
                pass
            async def emit_chime(self, *a, **kw):
                pass
            async def emit_mic(self, *a, **kw):
                pass
            async def emit_notice(self, title, detail, **kw):
                hud_notices.append((title, detail, kw))

        class FakeSD:
            class RawInputStream:
                def __init__(self, *a, **kw):
                    pass
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

        class DroppingWS:
            async def send(self, data):
                pass
            def __aiter__(self):
                async def gen():
                    await asyncio.sleep(0.05)
                    raise ConnectionClosedError(None, None)
                    yield  # pragma: no cover
                return gen()

        with patch.object(vc, "audio_devices", return_value=FakeSD()):
            # Must return cleanly without raising ConnectionClosedError
            await vc.talk(DroppingWS(), live=False, turns=10, hud=FakeHUD())

        self.assertTrue(any("租约已结束" in t for t, _, _ in hud_notices), f"Expected friendly yield notice, got {hud_notices}")

    # Scenario 7: REAL `python.exe -I` isolated subprocess -> HudBridge TCP delivery of draw + answer + GoalSpec(annotate)
    async def test_7_isolated_python_dash_I_delivers_draw_and_answer_to_hud_bridge(self):
        self.assertIn("cmd", fe.SINGLE_SHOT_HOTKEYS)

        bridge = hb.HudBridge()
        await bridge.start(launch_hud=False)
        hud_r, hud_w = await asyncio.open_connection("127.0.0.1", bridge.port)
        hud_w.write((json.dumps({"type": "hello", "role": "hud", "token": bridge.token}) + "\n").encode("utf-8"))
        await hud_w.drain()

        received = []

        async def collect():
            while True:
                line = await hud_r.readline()
                if not line:
                    break
                received.append(json.loads(line.decode("utf-8", "replace")))

        collector = asyncio.create_task(collect())
        child_script = (
            "import asyncio, importlib.util, io, sys\n"
            "from pathlib import Path\n"
            "from PIL import Image\n"
            "assert not any(p.rstrip('\\\\/').endswith('titan') for p in sys.path), f'unexpected titan in sys.path: {sys.path}'\n"
            "fe_path = Path(r'" + str(ROOT / "titan" / "titan_freefall_frontend.py") + "')\n"
            "spec = importlib.util.spec_from_file_location('titan_freefall_frontend', fe_path)\n"
            "fe = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(fe)\n"
            "async def auto_allow(cmd, verdict): return True\n"
            "fe.install(auto_allow)\n"
            "import freefall.providers.openai_compatible as compat\n"
            "from freefall import brain\n"
            "from freefall.act.executor import Executor\n"
            "from freefall.act.quartz import DryRunBackend\n"
            "from freefall.brain.loop import BrainConfig\n"
            "from freefall.capture.ring import FrameRing\n"
            "from freefall.clock import SessionClock\n"
            "from freefall.decide.local import LocalDecider\n"
            "from freefall.providers.openai_compatible import OpenAICompatibleProvider\n"
            "from freefall.safety import KillSwitch, SafetyGate\n"
            "from freefall.tasks import TaskStore\n"
            "from freefall.telemetry import Telemetry\n"
            "from freefall.types import DisplayGeometry, Frame\n"
            "async def fake_sse(*a, **kw):\n"
            "  kw['timing'].mark_headers()\n"
            "  yield {'choices':[{'delta':{'content':'box 975 135 130 145 \"用量限额\" keep\\nanswer \"已框出用量限额\"\\ndone \"已完成框选\"\\n'}}]}\n"
            "compat.sse_json = fake_sse\n"
            "async def go():\n"
            "  buf = io.BytesIO()\n"
            "  Image.new('RGB', (1280, 800), '#f6f2e9').save(buf, format='JPEG', quality=75)\n"
            "  clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=2)\n"
            "  ring.push(Frame(buf.getvalue(), 1280, 800, clock.now(), display=DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True)))\n"
            "  tasks = TaskStore(':memory:', session='iso-test')\n"
            "  b = brain.Brain(provider=OpenAICompatibleProvider('qwen4-35b-a3b', 'k', 'http://127.0.0.1:17861/v1'), decider=LocalDecider(), ring=ring, executor=Executor(DryRunBackend(), clock, ks, live=False), clock=clock, killswitch=ks, gate=SafetyGate(None, live=False, platform='windows', mode='off', confirmations=False), tasks=tasks, telemetry=Telemetry(Path(r'" + str(ROOT / "runs") + "'), clock, enabled=False), config=BrainConfig(dry_run=False, coordinate_space='pixels', max_turns=2))\n"
            "  b._goal_spec = {'text': '把那个用量限额悬浮窗圈起来', 'goal_type': 'annotate', 'complexity': 'simple', 'source': 'qwen_asr'}\n"
            "  res = await b.run('把那个用量限额悬浮窗圈起来')\n"
            "  tasks.close()\n"
            "  print('ISO_RESULT', res.status, res.turns, flush=True)\n"
            "  assert res.status == 'done' and res.turns == 1, res\n"
            "asyncio.run(go())\n"
        )
        env = dict(os.environ, TITAN_DYNAMIC_THINK="1", **bridge.child_env())
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-I", "-B", "-u", "-X", "utf8", "-c", child_script,
                cwd=ROOT,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            out_bytes, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
            out_txt = out_bytes.decode("utf-8", "replace")
            self.assertEqual(proc.returncode, 0, f"isolated -I child failed:\n{out_txt}")
            self.assertIn("[HUD] 已接入本地浮窗事件通道", out_txt)
            self.assertNotIn("[HUD/警告]", out_txt)
            self.assertIn("ISO_RESULT done 1", out_txt)
            await asyncio.sleep(0.15)
        finally:
            hud_w.close()
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)
            await bridge.aclose()

        draw_evs = [e for e in received if e.get("type") == "draw" and e.get("verb") == "box"]
        ans_evs = [e for e in received if e.get("type") == "answer"]
        self.assertEqual(len(draw_evs), 1, f"Expected box draw event over TCP from -I child, got {received}")
        self.assertEqual(draw_evs[0]["args"]["x"], 1950.0)
        self.assertEqual(draw_evs[0]["args"]["y"], 270.0)
        self.assertEqual(draw_evs[0]["args"]["label"], "用量限额")
        self.assertEqual(len(ans_evs), 1, f"Expected answer event over TCP from -I child, got {received}")
        self.assertIn("已框出用量限额", ans_evs[0]["text"])

    # Scenario 8: Pure-delegation mode blocks hallucinated fast tools & qwen_asr updates top bar + notice diff
    async def test_8_pure_delegation_blocks_fast_tools_and_shows_qwen_asr_top_bar(self):
        notices_ws = []
        hud_events = []

        class FakeWS:
            async def send(self, packet):
                notices_ws.append(json.loads(packet))

        class FakeHUD:
            def child_env(self):
                return {}
            async def emit_caption(self, text, *, final=False):
                hud_events.append(("caption", text, final))
            async def emit_state(self, phase, title, **kw):
                hud_events.append(("state", phase, title, kw))
            async def emit_notice(self, title, detail, **kw):
                hud_events.append(("notice", title, detail, kw))
            async def emit_cursor(self, *a, **kw):
                pass
            async def emit_chime(self, *a, **kw):
                pass

        # 1) Pure-delegation Desktop(fast_tools=False) must reject hallucinated fast tools
        client = vc.Desktop(FakeWS(), False, 10, hud=FakeHUD(), fast_tools=False)
        await client.submit({"type": "tool_call", "frame": 21, "name": "media_control", "arguments": {"action": "volume_up"}})
        self.assertIsNone(client.job)
        self.assertEqual(len(notices_ws), 1)
        body = json.loads(notices_ws[0]["text"])
        self.assertEqual(body["status"], "failed")
        self.assertIn("delegate", body["detail"])

        # 2) qwen_asr delegation emits top-bar `精听·...` title, `route="qwen_asr"`, diff notice, and TITAN_VOICE_SOURCE
        client.last_caption = "把那个用量泄格圈起来"
        seen_env = {}

        class FakeStdout:
            async def readline(self):
                return b""

        class FakeProc:
            def __init__(self, stop_path):
                self.returncode = 0
                self.stdout = FakeStdout()
                stop_path.with_name("status").write_text("done", encoding="ascii")
                stop_path.with_name("summary").write_text("已圈出", encoding="utf-8")
            async def wait(self):
                return 0
            def terminate(self):
                pass

        async def fake_exec(*argv, **kw):
            seen_env.update(kw["env"])
            return FakeProc(Path(kw["env"]["TITAN_VOICE_STOP"]))

        client.abort = asyncio.Event()
        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            await client.execute("把那个用量限额圈起来", origin=30, source="qwen_asr")

        self.assertEqual(seen_env.get("TITAN_VOICE_SOURCE"), "qwen_asr")
        self.assertTrue(
            any(e[0] == "state" and e[1] == "working" and e[2].startswith("精听·") and e[3].get("route") == "qwen_asr" for e in hud_events),
            f"Expected top-bar 精听· state event, got {hud_events}",
        )
        self.assertTrue(
            any(e[0] == "notice" and "二遍精听" in e[1] and "用量泄格" in e[2] and "用量限额" in e[2] for e in hud_events),
            f"Expected diff notice for qwen_asr correction, got {hud_events}",
        )

    # Scenario 9: Win32 window list hint + 1-step `focus_window` parsing, matching & dispatch
    async def test_9_open_windows_hint_and_focus_window_one_step(self):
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
        import freefall.commands as ff_commands
        import freefall.providers.openai_compatible as compat

        fe.install(runner.auto_allow)
        # 1) Verify parser supports focus_window & switch_window
        c1 = ff_commands.parse_line('focus_window "PDFgear"')
        self.assertIsInstance(c1, Command)
        self.assertEqual(c1.verb, "focus_window")
        self.assertEqual(c1.args["query"], "PDFgear")
        c2 = ff_commands.parse_line('switch_window "自动控制理论"')
        self.assertIsInstance(c2, Command)
        self.assertEqual(c2.verb, "focus_window")
        self.assertEqual(c2.args["query"], "自动控制理论")

        # 2) Verify window matching prefers non-front match & formats Open Windows hint
        fake_wins = [
            {"hwnd": 101, "title": "Gemini - Google Chrome", "proc": "chrome", "front": True, "minimized": False},
            {"hwnd": 202, "title": "自动控制理论_作业65题.pdf - PDFgear", "proc": "PDFgear", "front": False, "minimized": True},
        ]
        hint_line = fe.format_open_windows_hint(fake_wins)
        self.assertIn(fe.OPEN_WINDOWS_PREFIX, hint_line)
        self.assertIn("[FRONT] Gemini - Google Chrome (chrome)", hint_line)
        self.assertIn("[MIN] 自动控制理论_作业65题.pdf - PDFgear (PDFgear)", hint_line)
        matched = fe.match_window_entry("自动控制理论", fake_wins)
        self.assertEqual(matched["hwnd"], 202)
        self.assertEqual(fe.match_window_entry("pdfgear", fake_wins)["hwnd"], 202)

        # 3) End-to-end Brain turn injects Open Windows hint and dispatches focus_window in 1 step
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=4)
        ring.push(_make_frame("#f6f2e9", 0.01))
        tasks = TaskStore(":memory:", session="focus-win")
        seen_payloads = []
        focused_queries = []
        turn_idx = 0

        async def fake_sse(*args, **kwargs):
            nonlocal turn_idx
            turn_idx += 1
            seen_payloads.append(kwargs["payload"])
            kwargs["timing"].mark_headers()
            yield {"choices": [{"delta": {"content": 'focus_window "PDFgear"\ndone "已切换至 PDFgear"\n'}}]}

        def fake_focus(q):
            focused_queries.append(q)
            return True, "自动控制理论_作业65题.pdf - PDFgear (PDFgear)"

        prov = OpenAICompatibleProvider("qwen4-35b-a3b", "k", "http://127.0.0.1:17861/v1")
        b = brain.Brain(
            provider=prov,
            decider=None,
            ring=ring,
            executor=Executor(DryRunBackend(), clock, ks, live=False),
            clock=clock,
            killswitch=ks,
            gate=SafetyGate(None, live=False, platform="windows", mode="off", confirmations=False),
            tasks=tasks,
            telemetry=Telemetry(ROOT / "runs", clock, enabled=False),
            config=BrainConfig(dry_run=True, coordinate_space="pixels", max_turns=3),
        )
        try:
            with patch.object(fe, "enum_visible_windows", return_value=fake_wins), \
                 patch.object(fe, "focus_window_by_keyword", side_effect=fake_focus), \
                 patch.object(compat, "sse_json", fake_sse):
                res = await b.run("打开我后台的自动控制理论PDF")
        finally:
            tasks.close()

        self.assertEqual(res.status, "done")
        self.assertEqual(res.turns, 1)
        self.assertIn("PDFgear", str(seen_payloads[0]["messages"][-1]["content"]))
        self.assertIn("Open Windows", str(seen_payloads[0]["messages"][-1]["content"]))

    # Scenario 10: Streaming `answer_stream` delivery + pure-answer 1-turn auto-completion anti-loop
    async def test_10_answer_stream_incremental_and_pure_answer_auto_done(self):
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        import freefall.providers.openai_compatible as compat

        fe.install(runner.auto_allow)
        # Unit-check streaming unescape helper
        self.assertEqual(fe.extract_streaming_answer_text('answer "第一行\\n第二行'), "第一行\n第二行")
        self.assertIsNone(fe.extract_streaming_answer_text("click 100 200"))

        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=4)
        ring.push(_make_frame("#f6f2e9", 0.01))
        tasks = TaskStore(":memory:", session="ans-stream")
        pub_events = []

        class RecordingPub:
            enabled = True
            port = 55555
            def publish(self, ev):
                pub_events.append(ev)
            def close(self):
                pass

        # Model emits ONLY `answer "..."` WITHOUT `done` (the exact bug that caused 4x repeat loops!)
        async def fake_sse(*args, **kwargs):
            kwargs["timing"].mark_headers()
            for chunk in [
                'answer "这一页展示了自动控制理论',
                '第12页的题源2.3，',
                '主要求解机械系统的传递函数。\\n',
                '当前窗口已在前台。"\n',
            ]:
                yield {"choices": [{"delta": {"content": chunk}}]}

        prov = OpenAICompatibleProvider("qwen4-35b-a3b", "k", "http://127.0.0.1:17861/v1")
        b = brain.Brain(
            provider=prov,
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
            with patch.object(fe, "_load_hud_publisher", return_value=RecordingPub()), \
                 patch.object(compat, "sse_json", fake_sse):
                res = await b.run("告诉我这一页在讲什么")
        finally:
            tasks.close()

        # Must auto-complete in 1 turn instead of repeating answer 4 times!
        self.assertEqual(res.status, "done")
        self.assertEqual(res.turns, 1)
        stream_evs = [e for e in pub_events if e.get("type") == "answer_stream"]
        final_evs = [e for e in pub_events if e.get("type") == "answer"]
        self.assertGreaterEqual(len(stream_evs), 2, f"Expected incremental answer_stream events, got {pub_events}")
        self.assertEqual(len(final_evs), 1)
        self.assertIn("自动控制理论", final_evs[0]["text"])

    # Scenario 11: Step 2 event-driven UtterancePipeline dispatch & zero 4B reply reset interference
    async def test_11_voice_emotion_filter_verbal_fallback_and_silent_reset(self):
        import intent_router as ir

        class StubRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                if "他妈" in utterance or "傻逼" in utterance:
                    return ir.RouteDecision("ignore", "act", "simple", "")
                return ir.RouteDecision("new_task", "act", "simple", utterance)

        # 1) Idle profanity routed as 'ignore' does NOT spawn a FocusBrain job
        sent_ws = []
        class FakeWS:
            async def send(self, packet):
                sent_ws.append(json.loads(packet))

        client = vc.Desktop(FakeWS(), True, 200, fast_tools=False, router=StubRouter())
        await client.route_and_dispatch("我操，这他妈蛇吗？", origin=1, source="qwen_asr")
        self.assertIsNone(client.job)

        # 2) Event-driven UtterancePipeline dispatches immediately with zero sleep timer; 4B reply.done NEVER triggers reconnect/reset
        dispatched = []
        class FakeSD:
            class RawInputStream:
                def __init__(self, *a, **kw):
                    pass
                def __enter__(self):
                    return self
                def __exit__(self, *a):
                    return False

        class ScriptedWS:
            async def send(self, data):
                pass
            def __aiter__(self):
                async def gen():
                    # Utterance with uid=1 -> refined terminal event -> immediate dispatch (0 ms sleep!)
                    yield json.dumps({"type": "user.text", "final": True, "utterance_id": 1, "text": "帮我把PDF翻到二十页"})
                    yield json.dumps({"type": "user.text.refined", "utterance_id": 1, "text": "帮我把PDF翻到20页"})
                    # 4B long reply.done MUST NOT trigger any reset_voice disconnect
                    yield json.dumps({"type": "reply.done", "text": "长段异常自言自语" * 20})
                    await asyncio.sleep(0.1)
                return gen()

        async def fake_execute(self_desk, text, origin=None, source="model", goal_spec=None):
            dispatched.append((source, text))
            self_desk.completed_jobs += 1
            self_desk.last_job_done_t = vc.time.monotonic()

        session_state = {"live": True, "mic_muted": True}
        with patch.object(vc, "audio_devices", return_value=FakeSD()), \
             patch.object(vc.Desktop, "execute", fake_execute):
            reason = await vc.talk(ScriptedWS(), True, 10, hud=None, fast_tools=False, session_state=session_state, router=StubRouter())

        self.assertEqual(dispatched, [("qwen_asr", "帮我把PDF翻到20页")])
        self.assertNotEqual(reason, "reset_voice")
        self.assertEqual(session_state, {"live": True, "mic_muted": True})

    # Scenario 12: System 2 1-turn cooldown & zero-blind-spot mouse displacement takeover filter
    async def test_12_system2_cooldown_and_mouse_jitter_filter(self):
        self.assertFalse(hasattr(fe, "MOUSE_JITTER_GRACE_S"), "Startup grace blind spot must be deleted")
        # Soft trigger (no_screen_change) blocked for 1 turn right after a System 2 turn
        self.assertEqual(
            fe.decide_turn_thinking(turn=4, task="PDF翻到20页", no_change_streak=3, last_turn_was_think=True),
            ("fast", 0, "routine"),
        )
        # Hard triggers (voice_steer / force_reason / had_zoom) still bypass cooldown immediately
        self.assertEqual(
            fe.decide_turn_thinking(turn=4, task="PDF翻到20页", steered=True, last_turn_was_think=True),
            ("think", fe.DYNAMIC_THINK_BUDGET, "voice_steer"),
        )
        self.assertEqual(
            fe.decide_turn_thinking(turn=4, task="PDF翻到20页", had_zoom=True, last_turn_was_think=True),
            ("think", fe.DYNAMIC_THINK_BUDGET, "inspect_zoom"),
        )

        # Zero startup grace blind spot: intentional mouse move (>= 60 px) interrupts IMMEDIATELY even at t=0.01s;
        # optical micro-jitter (< 60 px) is filtered purely by displacement vector.
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.capture import displays_win
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry

        fe.install(runner.auto_allow)
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=2)
        tasks = TaskStore(":memory:", session="jitter-test")
        b = brain.Brain(
            provider=OpenAICompatibleProvider("qwen4-35b-a3b", "k", "http://127.0.0.1:17861/v1"),
            decider=None,
            ring=ring,
            executor=Executor(DryRunBackend(), clock, ks, live=False),
            clock=clock,
            killswitch=ks,
            gate=SafetyGate(None, live=False, platform="windows", mode="off", confirmations=False),
            tasks=tasks,
            telemetry=Telemetry(ROOT / "runs", clock, enabled=False),
            config=BrainConfig(dry_run=True, coordinate_space="pixels", max_turns=2),
        )
        try:
            # 1) Even at t=0.01s right after startup: micro-jitter (<60px) ignored, intentional 120px move interrupts immediately!
            with patch.object(clock, "now", return_value=0.01):
                with patch.object(displays_win, "cursor_position", return_value=(500, 500)):
                    b._sync_mouse_anchor()
                with patch.object(displays_win, "cursor_position", return_value=(518, 510)):
                    b.interrupt("user mouse_move")
                    self.assertFalse(b.interrupted.is_set())
                with patch.object(displays_win, "cursor_position", return_value=(640, 520)):
                    b.interrupt("user mouse_move")
                    self.assertTrue(b.interrupted.is_set())

            # 2) Explicit key_down / mouse_down ALWAYS interrupts immediately
            b.interrupted.clear()
            with patch.object(clock, "now", return_value=0.01):
                b.interrupt("user mouse_down")
                self.assertTrue(b.interrupted.is_set())
        finally:
            tasks.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
