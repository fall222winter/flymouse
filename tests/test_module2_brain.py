"""Offline unit tests for Module 2: System 1/2 router, KV prefix payload, and mid-flight voice steering."""
import asyncio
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
import titan_freefall_frontend as fe
import titan_freefall_runner as runner


class Module2RouterAndSteerTest(unittest.IsolatedAsyncioTestCase):
    def test_decide_turn_thinking_option1_rules(self):
        # Routine simple turn 1 and turn 2+ stay System 1 (budget=0)
        self.assertEqual(fe.decide_turn_thinking(turn=1, task="打开记事本", complexity="simple"), ("fast", 0, "routine"))
        self.assertEqual(fe.decide_turn_thinking(turn=2, task="先打开浏览器然后搜索天气", complexity="complex"), ("fast", 0, "routine"))
        # Complex multi-step turn 1 triggers System 2 via strongly-typed GoalSpec.complexity (zero NL regexes)
        self.assertEqual(
            fe.decide_turn_thinking(turn=1, task="打开bilibili搜索视频然后点开评论区", complexity="complex"),
            ("think", fe.DYNAMIC_THINK_BUDGET, "complex_turn1"),
        )
        self.assertEqual(
            fe.decide_turn_thinking(turn=1, task="任何一句话只要语义路由器标为complex", complexity="complex"),
            ("think", fe.DYNAMIC_THINK_BUDGET, "complex_turn1"),
        )
        # Priority triggers: steer > repeat > refusal > no_change >= 2 > zoom
        self.assertEqual(
            fe.decide_turn_thinking(turn=3, task="点按钮", steered=True),
            ("think", fe.DYNAMIC_THINK_BUDGET, "voice_steer"),
        )
        self.assertEqual(
            fe.decide_turn_thinking(turn=3, task="点按钮", repeat_streak=1),
            ("think", fe.DYNAMIC_THINK_BUDGET, "repeat_recovery"),
        )
        self.assertEqual(
            fe.decide_turn_thinking(turn=3, task="点按钮", last_turn_refused=True),
            ("think", fe.DYNAMIC_THINK_BUDGET, "refusal_recovery"),
        )
        self.assertEqual(
            fe.decide_turn_thinking(turn=3, task="点按钮", no_change_streak=1),
            ("fast", 0, "routine"),
        )
        self.assertEqual(
            fe.decide_turn_thinking(turn=3, task="点按钮", no_change_streak=2),
            ("think", fe.DYNAMIC_THINK_BUDGET, "no_screen_change"),
        )
        self.assertEqual(
            fe.decide_turn_thinking(turn=3, task="点按钮", had_zoom=True),
            ("think", fe.DYNAMIC_THINK_BUDGET, "inspect_zoom"),
        )

    def test_payload_injects_kv_and_dynamic_budget_only_when_enabled(self):
        from freefall.providers.base import Message
        from freefall.providers.openai_compatible import OpenAICompatibleProvider

        fe.install(runner.auto_allow)
        prov = OpenAICompatibleProvider("qwen4-35b-a3b", "k", "http://127.0.0.1:17861/v1")
        msgs = [Message("system", "sys"), Message("user", "usr")]

        with patch.dict(os.environ, {"TITAN_DYNAMIC_THINK": "0"}, clear=False):
            p_off = prov.payload(msgs, (), 200)
            self.assertNotIn("reasoning_budget_tokens", p_off)
            self.assertNotIn("cache_prompt", p_off)

        with patch.dict(os.environ, {"TITAN_DYNAMIC_THINK": "1"}, clear=False):
            prov._titan_turn_route = ("fast", 0, "routine")
            p_fast = prov.payload(msgs, (), 200)
            self.assertTrue(p_fast["cache_prompt"])
            self.assertEqual(p_fast["id_slot"], 0)
            self.assertEqual(p_fast["reasoning_budget_tokens"], 0)
            self.assertNotIn("reasoning_budget_message", p_fast)

            prov._titan_turn_route = ("think", 96, "repeat_recovery")
            p_think = prov.payload(msgs, (), 200)
            self.assertEqual(p_think["reasoning_budget_tokens"], 96)
            self.assertEqual(p_think["reasoning_budget_message"], fe.DYNAMIC_THINK_STOP_MSG)

    async def test_desktop_interrupt_steers_without_killing_active_job(self):
        notices = []
        calls = []

        class Socket:
            async def send(self, packet):
                notices.append(json.loads(packet))

        client = vc.Desktop(Socket(), False, 200)
        with tempfile.TemporaryDirectory(dir=ROOT / "runs", prefix="voice-test-") as folder:
            steer_path = Path(folder) / "steer.jsonl"

            async def fake_execute(text, origin=None, source="model", goal_spec=None):
                calls.append((text, origin, source))
                client.steer_file = steer_path
                try:
                    await client.abort.wait()
                finally:
                    client.steer_file = None

            with patch.object(client, "execute", fake_execute):
                await client.submit(
                    {"type": "tool_call", "frame": 1, "name": "delegate", "arguments": {"kind": "task", "text": "打开记事本"}}
                )
                await asyncio.sleep(0)
                self.assertFalse(client.job.done())
                # Interrupt while running must steer in-place via steer.jsonl, NOT kill job
                await client.submit(
                    {
                        "type": "tool_call",
                        "frame": 5,
                        "name": "delegate",
                        "arguments": {"kind": "interrupt", "text": "改成打开计算器"},
                    }
                )
                self.assertFalse(client.job.done())
                self.assertFalse(client.abort.is_set())
                rows = [json.loads(ln) for ln in steer_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["text"], "改成打开计算器")
                self.assertEqual(rows[0]["frame"], 5)
                self.assertEqual(notices[-1]["tool_call_frame"], 5)
                self.assertIn("已实时转向新要求", notices[-1]["text"])
                # Cancel must still hard-stop the active job
                await client.submit(
                    {"type": "tool_call", "frame": 6, "name": "delegate", "arguments": {"kind": "cancel", "text": "cancel"}}
                )
                self.assertTrue(client.job.done())
                self.assertEqual(len(calls), 1)

    async def test_focus_brain_live_steer_preserves_milestones_and_routes_think(self):
        import io
        from PIL import Image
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
        from freefall.types import DisplayGeometry, Frame
        import freefall.providers.openai_compatible as compat

        fe.install(runner.auto_allow)
        buf = io.BytesIO()
        Image.new("RGB", (640, 400), "#ffffff").save(buf, format="JPEG", quality=70)
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=4)
        ring.push(Frame(buf.getvalue(), 640, 400, clock.now(), display=DisplayGeometry(1, 0, 0, 1280, 800, 1.0, True)))
        tasks = TaskStore(":memory:", session="steer-unit")
        seen_payloads = []
        turn_idx = 0

        with tempfile.TemporaryDirectory(dir=ROOT / "runs", prefix="voice-unit-") as folder:
            stop = Path(folder) / "stop"
            steer = stop.with_name("steer.jsonl")

            async def fake_sse(*args, **kwargs):
                nonlocal turn_idx
                turn_idx += 1
                seen_payloads.append(kwargs["payload"])
                timing = kwargs["timing"]
                timing.mark_headers()
                if turn_idx == 1:
                    # Emit one command, then write steer.jsonl during turn 1 so watch_stop picks it up
                    yield {"choices": [{"delta": {"content": "press ctrl+t\n"}}]}
                    steer.write_text(json.dumps({"text": "改去打开设置", "frame": 20}, ensure_ascii=False) + "\n", encoding="utf-8")
                    await asyncio.sleep(0.09)
                    yield {
                        "choices": [{"delta": {"content": "wait 100\n"}}],
                        "usage": {"prompt_tokens": 1000, "completion_tokens": 10, "prompt_tokens_details": {"cached_tokens": 0}},
                    }
                else:
                    yield {"choices": [{"delta": {"reasoning_content": "用户改口了，直接完成。"}}]}
                    yield {
                        "choices": [{"delta": {"content": 'done "已转向设置"\n'}}],
                        "usage": {"prompt_tokens": 1020, "completion_tokens": 15, "prompt_tokens_details": {"cached_tokens": 700}},
                    }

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
                with patch.dict(os.environ, {"TITAN_VOICE_STOP": str(stop), "TITAN_DYNAMIC_THINK": "1"}), \
                     patch.object(compat, "sse_json", fake_sse):
                    res = await b.run("打开浏览器")
            finally:
                tasks.close()

            self.assertEqual(res.status, "done")
            self.assertEqual(len(seen_payloads), 2)
            # Turn 1: simple task -> System 1 (budget=0)
            self.assertEqual(seen_payloads[0]["reasoning_budget_tokens"], 0)
            # Turn 2: steered mid-flight -> System 2 (budget=96) and preserves Turn 1 milestone
            self.assertEqual(seen_payloads[1]["reasoning_budget_tokens"], fe.DYNAMIC_THINK_BUDGET)
            turn2_user = str(seen_payloads[1]["messages"][-1]["content"])
            self.assertIn("改去打开设置", turn2_user)
            self.assertIn("opened new browser tab (ctrl+t)", turn2_user)
            self.assertEqual(stop.with_name("status").read_text(encoding="ascii"), "done")
            self.assertIn("已转向设置", stop.with_name("summary").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
