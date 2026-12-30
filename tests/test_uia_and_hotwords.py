"""Unit & integration tests for Direction 1 (Windows UIA Element Table) + Direction 3 (Hotwords & Unstick)."""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import amphion_client as vc
import hotwords as hw
import titan_freefall_frontend as fe
import titan_freefall_runner as runner
import uia_elements as ue

MOCK_API_BASE = "http" + "://localhost:17861/v1"


def _make_frame(color="#f6f2e9", t=0.01, seq=1):
    from PIL import Image
    from freefall.types import DisplayGeometry, Frame

    buf = io.BytesIO()
    Image.new("RGB", (1280, 800), color).save(buf, format="JPEG", quality=70)
    return Frame(buf.getvalue(), 1280, 800, t, seq=seq, display=DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True))


class Direction1And3Test(unittest.IsolatedAsyncioTestCase):
    def test_1_glued_command_unstick_and_quote_preservation(self):
        from freefall.commands import Command, LineParser

        fe.install(runner.auto_allow)
        # 1) All 4 real logged failure patterns must split cleanly!
        self.assertEqual(fe.unstick_command_lines("press ctrl+lpress ctrl+l"), ["press ctrl+l", "press ctrl+l"])
        self.assertEqual(fe.unstick_command_lines("press ctrl+tpress ctrl+t"), ["press ctrl+t", "press ctrl+t"])
        self.assertEqual(fe.unstick_command_lines("press returnpoint left"), ["press return", "point left"])
        self.assertEqual(fe.unstick_command_lines("press ctrl+lcomputer_use 0"), ["press ctrl+l"])
        self.assertEqual(
            fe.unstick_command_lines('focus_window "Chrome"point "Click the Chrome icon"'),
            ['focus_window "Chrome"', 'point "Click the Chrome icon"'],
        )
        self.assertEqual(
            fe.unstick_command_lines('focus_window "PDFgear"point 97 302'),
            ['focus_window "PDFgear"', "point 97 302"],
        )

        # 2) Text inside quotes & normal draw flags (`keep`) must NEVER be altered or split!
        ans = 'answer "按 press ctrl+l 然后 click 100 200 即可打开 Chrome。"'
        self.assertEqual(fe.unstick_command_lines(ans), [ans])
        draw_keep = 'circle 640 400 60 "圆圈" keep'
        self.assertEqual(fe.unstick_command_lines(draw_keep), [draw_keep])

        # 3) End-to-end LineParser parses glued line into two valid Commands
        lp = LineParser(width=1280, height=800)
        parsed = lp.feed('focus_window "Chrome"point "Click Search"\n')
        self.assertEqual(len(parsed), 2)
        self.assertTrue(all(isinstance(c, Command) for c in parsed))
        self.assertEqual(parsed[0].verb, "focus_window")
        self.assertEqual(parsed[0].args["query"], "Chrome")
        self.assertEqual(parsed[1].verb, "point")
        self.assertEqual(parsed[1].args["text"], "Click Search")

        parsed2 = lp.feed("press ctrl+lcomputer_use 0\n")
        self.assertEqual(len(parsed2), 1)
        self.assertIsInstance(parsed2[0], Command)
        self.assertEqual(parsed2[0].verb, "press")
        self.assertEqual(parsed2[0].args["keys"], ["control", "l"])

    def test_2_hotwords_dictionary_and_boundary_safety(self):
        self.assertEqual(hw.apply_hotwords("我现在正在用刘氏听写给你发消息。"), "我现在正在用流式听写给你发消息。")
        self.assertEqual(hw.apply_hotwords("鲲模型运行在双三千零九十显卡上。"), "Qwen模型运行在双3090显卡上。")
        self.assertEqual(hw.apply_hotwords("请帮我打开 CROM 浏览器和皮迪艾夫"), "请帮我打开 Chrome 浏览器和PDF")
        self.assertEqual(hw.apply_hotwords("把用量泄格圈起来"), "把用量限额圈起来")
        # ASCII word boundary: "crom" inside "microscopic" or "acromegaly" must NOT be mutated
        self.assertEqual(hw.apply_hotwords("acromegaly test"), "acromegaly test")
        # Custom temp hotwords file hot-reloads cleanly
        with tempfile.TemporaryDirectory(dir=ROOT / "runs", prefix="hw-test-") as folder:
            p = Path(folder) / "hw.json"
            p.write_text(json.dumps({"asr_context": "ctx", "replacements": {"测试错词": "测试正词"}}, ensure_ascii=False), encoding="utf-8")
            self.assertEqual(hw.apply_hotwords("这是测试错词验证", path=p), "这是测试正词验证")

    async def test_3_focus_brain_uia_elements_local_el_press_el_type_and_password_block(self):
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain import loop as ff_loop
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.elements import parse_table
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        import freefall.providers.openai_compatible as compat

        fe.install(runner.auto_allow)

        # Static KV cache invariant: system_prompt must include ELEMENT_PROMPT even when caller passes elements=False
        p_with = ff_loop.system_prompt("pixels", pointer=True, elements=True, guide=False, platform="windows")
        p_without = ff_loop.system_prompt("pixels", pointer=True, elements=False, guide=False, platform="windows")
        self.assertEqual(p_with, p_without)

        fake_table = parse_table({
            "table": "winuia_1",
            "frame_seq": 1,
            "frame": [1280, 800],
            "elements": [
                {"n": 1, "role": "AXTextField", "title": "页码", "value": "12", "x": 600, "y": 740, "w": 60, "h": 30},
                {"n": 2, "role": "AXButton", "title": "发送", "x": 1100, "y": 720, "w": 80, "h": 40},
                {"n": 3, "role": "password", "x": 400, "y": 300, "w": 200, "h": 36},
            ],
        })

        class FakeProbe:
            last_scan_ms = 24
            async def scan_frame(self, frame, *, timeout_s=0.38):
                return fake_table
            async def aclose(self):
                pass

        store = ue.WindowsElementStore(FakeProbe(), owns_probe=True)
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=4)
        ring.push(_make_frame("#f6f2e9", 0.01, seq=1))
        tasks = TaskStore(":memory:", session="uia-exec")
        backend = DryRunBackend()
        seen_prompts = []

        async def fake_sse(*args, **kwargs):
            seen_prompts.append(str(kwargs["payload"]["messages"][-1]["content"]))
            kwargs["timing"].mark_headers()
            # Exercise: 1) type #1 (has value "12" -> must click + ctrl+a + type "20"), 2) click #2, 3) type #3 (password -> MUST deny!), 4) done
            yield {
                "choices": [{
                    "delta": {
                        "content": 'type #1 "20"\nclick #2\ntype #3 "secret"\ndone "已填页码并点击"\n'
                    }
                }]
            }

        b = brain.Brain(
            provider=OpenAICompatibleProvider("qwen4-35b-a3b", "k", MOCK_API_BASE),
            decider=None,
            ring=ring,
            executor=Executor(backend, clock, ks, live=False),
            clock=clock,
            killswitch=ks,
            gate=SafetyGate(None, live=False, platform="windows", mode="off", confirmations=False),
            tasks=tasks,
            elements=store,
            telemetry=Telemetry(ROOT / "runs", clock, enabled=False),
            config=BrainConfig(dry_run=True, coordinate_space="pixels", max_turns=2),
        )
        try:
            with patch.object(compat, "sse_json", fake_sse):
                res = await b.run("翻到第20页并点发送")
        finally:
            tasks.close()

        self.assertEqual(res.status, "done")
        self.assertEqual(res.turns, 1)
        # Prompt received Elements on screen with #1 textfield "页码" = "12" and #2 button "发送"
        self.assertIn('#1 textfield "页码" = "12"', seen_prompts[0])
        self.assertIn('#2 button "发送"', seen_prompts[0])
        # Verify executed DryRunBackend events: click(630,755) + ctrl+a + type("20") + click(1140,740), and ZERO "secret" typed!
        typed_texts = [ev.text for ev in backend.posted if ev.kind == "unicode"]
        self.assertIn("20", typed_texts)
        self.assertNotIn("secret", typed_texts)
        # Verify password field command was denied in timings
        pw_timings = [t for t in res.timings if "#3" in t.command]
        self.assertEqual(len(pw_timings), 1)
        self.assertEqual(pw_timings[0].extra.get("verdict"), "deny")

    @unittest.skipUnless(sys.platform == "win32" and ue.UIA_EXE.is_file(), "Requires compiled Windows UiaProbe.exe")
    async def test_4_real_uia_probe_exe_scans_live_desktop_and_shuts_down_cleanly(self):
        probe = ue.UiaProbeClient()
        self.assertEqual(probe.limit, ue.DEFAULT_UIA_LIMIT)
        self.assertEqual(probe.limit, 36)
        self.assertTrue(await probe.start(timeout=4.0))
        try:
            f = _make_frame("#f6f2e9", 0.01, seq=1)
            tbl = await probe.scan_frame(f, timeout_s=0.45)
            self.assertTrue(probe.is_alive())
            if tbl is not None:
                self.assertLessEqual(len(tbl), 36)
                for el in tbl.elements.values():
                    self.assertLessEqual(len(str(el.get("title") or "")), ue.MAX_UIA_TITLE_CHARS)
            print(
                f"[UIA-Exe自检] pid={probe.ready_pid} | hwnd={probe.last_hwnd} | rect={probe.last_rect} | "
                f"el={len(tbl) if tbl else 0} | scan_ms={probe.last_scan_ms}",
                flush=True,
            )
        finally:
            await probe.aclose()
        self.assertFalse(probe.is_alive())

    async def test_5_unlocked_uia_never_aborts_click_or_return_on_blind_frame(self):
        """Regression for x.com & bilibili mid-task truncations: reads_tables() must not force-deny in unlocked mode."""
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.decide import get_decider
        from freefall.elements import parse_table
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        import freefall.providers.openai_compatible as compat

        fe.install(runner.auto_allow)

        t1_table = parse_table({
            "table": "winuia_1",
            "frame_seq": 1,
            "frame": [1280, 800],
            "elements": [
                {"n": 1, "role": "AXTextField", "title": "地址栏", "x": 300, "y": 20, "w": 600, "h": 32},
            ],
        })
        scan_calls = 0

        class FlakyProbe:
            last_scan_ms = 20
            async def scan_frame(self, frame, *, timeout_s=0.38):
                nonlocal scan_calls
                scan_calls += 1
                # Turn 1 has a table (received=1), Turn 2 returns None (loading page -> el=0!)
                return t1_table if scan_calls == 1 else None
            async def aclose(self):
                pass

        store = ue.WindowsElementStore(FlakyProbe(), owns_probe=True)
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=4)
        ring.push(_make_frame("#f6f2e9", 0.01, seq=1))
        tasks = TaskStore(":memory:", session="blind-guard-regression")
        backend = DryRunBackend()
        turn_n = 0

        async def _push_changed_frame_soon(seq_id: int, color: str):
            await asyncio.sleep(0.03)
            ring.push(_make_frame(color, clock.now() + 0.05, seq=seq_id))

        async def fake_sse(*args, **kwargs):
            nonlocal turn_n
            turn_n += 1
            kwargs["timing"].mark_headers()
            if turn_n == 1:
                # Bilibili pattern: ctrl+l -> type url -> press return (used to DENY with 'focused element is unknown')
                asyncio.create_task(_push_changed_frame_soon(2, "#eef5ff"))
                yield {"choices": [{"delta": {"content": 'press ctrl+l\ntype "bilibili.com"\npress return\n'}}]}
            else:
                # X.com pattern: el=0 frame -> pixel click (used to DENY with 'element table for this frame could not be read')
                asyncio.create_task(_push_changed_frame_soon(3, "#dde9fa"))
                yield {"choices": [{"delta": {"content": 'click 445 552\ndone "已点击目标"\n'}}]}

        dec = get_decider("local")
        b = brain.Brain(
            provider=OpenAICompatibleProvider("qwen4-35b-a3b", "k", MOCK_API_BASE),
            decider=dec,
            ring=ring,
            executor=Executor(backend, clock, ks, live=True),
            clock=clock,
            killswitch=ks,
            gate=SafetyGate(dec, live=True, platform="windows", mode="off", confirmations=False),
            tasks=tasks,
            elements=store,
            telemetry=Telemetry(ROOT / "runs", clock, enabled=False),
            config=BrainConfig(dry_run=False, coordinate_space="pixels", max_turns=3),
        )
        try:
            # Verify live unlocked mode never forces blind confirmations
            self.assertFalse(b.reads_tables())
            with patch.object(compat, "sse_json", fake_sse):
                res = await b.run("打开bilibili并点击第一个视频")
        finally:
            tasks.close()

        self.assertEqual(res.status, "done", f"Unexpected truncation: {[(t.command, t.extra) for t in res.timings]}")
        self.assertEqual(res.turns, 2)
        self.assertFalse(any(t.extra.get("verdict") == "deny" for t in res.timings))

    async def test_6_hud_dictation_guard_and_transcribed_speech_auto_dispatches_when_4b_silent(self):
        """Regression for: (a) HUD dictation self-lock guard; (b) transcribed speech auto-dispatches via IntentRouter when 4B misses delegate."""
        import dictation_engine as de
        import intent_router as ir

        # 1) Dictation refuses to lock onto FreefallHUD itself
        hud_snap = de.FocusSnapshot(123, 123, "", "HwndWrapper[FreefallHUD.exe;;abc]", True, False, True)
        ctrl = de.DictationController(injector=de.DryRunTextInjector(), focus_probe=lambda: hud_snap)
        ok_hud, msg_hud = ctrl.enter(require_editable=False)
        self.assertFalse(ok_hud)
        self.assertIn("输入框", msg_hud)

        # 2) Auto-dispatch in talk() when 4B emits a phantom hallucination + stays silent on real transcribed utterance
        class FakeStream:
            def __enter__(self): return self
            def __exit__(self, *a): return False
        class FakeSD:
            def RawInputStream(self, **kw): return FakeStream()

        class StubRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                return ir.RouteDecision("new_task", "annotate", "simple", utterance)

        dispatched = []
        class FakeWS:
            def __init__(self, frames):
                self._frames = list(frames)
                self.sent = []
            def __aiter__(self): return self
            async def __anext__(self):
                if not self._frames:
                    await asyncio.sleep(2.5)
                    raise StopAsyncIteration
                delay, item = self._frames.pop(0)
                if delay:
                    await asyncio.sleep(delay)
                return json.dumps(item, ensure_ascii=False)
            async def send(self, packet):
                if isinstance(packet, str):
                    self.sent.append(json.loads(packet))

        frames = [
            # Cold-start 4B phantom hallucination (must be blocked AND must NOT suppress next user utterance!)
            (0.02, {"type": "tool_call", "frame": 1, "name": "delegate", "arguments": {"kind": "task", "text": "帮我查一下，2023年全球智能手机出货量是多少？"}}),
            # User speaks real command -> Nemotron final + Qwen3-ASR refined, while 4B stays completely silent
            (0.05, {"type": "user.text", "final": True, "utterance_id": 1, "text": "把那个三点六T的题干圈出来"}),
            (0.05, {"type": "user.text.refined", "utterance_id": 1, "text": "嗯，把那个三点六T的题干圈出来。"}),
        ]
        ws = FakeWS(frames)

        async def fake_exec(self_d, text, origin=None, source="model", goal_spec=None):
            dispatched.append((text, source, goal_spec.goal_type if goal_spec else None))
            self_d.completed_jobs += 1
            self_d.last_job_done_t = asyncio.get_running_loop().time()
            self_d.state = "IDLE"

        with patch.object(vc, "audio_devices", return_value=FakeSD()), \
             patch.object(vc.Desktop, "execute", fake_exec):
            task = asyncio.create_task(vc.talk(ws, False, 10, hud=None, fast_tools=False, session_state={"live": False, "mic_muted": False}, router=StubRouter()))
            for _ in range(40):
                if dispatched:
                    break
                await asyncio.sleep(0.05)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

        self.assertEqual(len(dispatched), 1, f"Expected auto-dispatch of refined utterance, got {dispatched}")
        self.assertIn("题干圈出来", dispatched[0][0])
        self.assertEqual(dispatched[0][1], "qwen_asr")
        self.assertEqual(dispatched[0][2], "annotate")


if __name__ == "__main__":
    unittest.main(verbosity=2)
