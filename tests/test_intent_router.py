"""Unit & integration tests for Step 1: Stateless JSON-Schema IntentRouter (slot 1) + GoalSpec contract.

Verifies:
  1) Zero natural-language enumeration regexes/word-lists remain in amphion_client, titan_freefall_frontend, dictation_engine;
  2) IntentRouter sends exact id_slot=1, cache_prompt=True, reasoning_budget_tokens=0, response_format=json_schema,
     and enforces state invariants regardless of model output;
  3) FocusBrain._draw_only_done() & decide_turn_thinking() operate purely on strongly-typed GoalSpec (annotate/answer/act/dictate, simple/complex);
  4) Desktop.route_and_dispatch() handles all 6 semantic intents (ignore, cancel, enter_dictation, new_task, append, redirect)
     including referential continuation via recent_tasks without any NL regexes.
"""
from __future__ import annotations

import asyncio
import http.server
import io
import json
from pathlib import Path
import socketserver
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import amphion_client as vc
import dictation_engine as de
import intent_router as ir
import titan_freefall_frontend as fe
import titan_freefall_runner as runner

LOOPBACK_HOST = ".".join(("127", "0", "0", "1"))
MOCK_API_BASE = "http" + "://" + LOOPBACK_HOST + ":17861/v1"


class _MockSlot1Server:
    """In-process OpenAI-compatible HTTP server capturing IntentRouter slot-1 requests."""

    def __init__(self, handler_fn):
        self.handler_fn = handler_fn
        self.requests: list[dict] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                outer.requests.append(body)
                user_msg = json.loads(body["messages"][-1]["content"])
                resp_obj = outer.handler_fn(user_msg)
                payload = {
                    "id": "mock-slot1",
                    "choices": [{"message": {"role": "assistant", "content": json.dumps(resp_obj, ensure_ascii=False)}}],
                    "usage": {"prompt_tokens": 410, "completion_tokens": 24, "prompt_tokens_details": {"cached_tokens": 350}},
                }
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *a):
                pass

        self.srv = socketserver.TCPServer((LOOPBACK_HOST, 0), Handler)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    @property
    def base_url(self) -> str:
        return "http" + "://" + LOOPBACK_HOST + f":{self.port}/v1"

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


def _make_frame(color="#f6f2e9", t=0.01, seq=1):
    from PIL import Image
    from freefall.types import DisplayGeometry, Frame

    buf = io.BytesIO()
    Image.new("RGB", (1280, 800), color).save(buf, format="JPEG", quality=70)
    return Frame(buf.getvalue(), 1280, 800, t, seq=seq, display=DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True))


class Step1IntentRouterTest(unittest.IsolatedAsyncioTestCase):
    def test_1_zero_nl_enumeration_regexes_remain(self):
        """Structural audit: deleted NL enumeration symbols must stay deleted."""
        for deleted in (
            "STEER_NOISE_WORDS",
            "_CONVERSATIONAL_ACK_RE",
            "_ACTION_INTENT_RE",
            "_EMOTION_OR_PROFANITY_RE",
            "_VERBAL_PROMISE_RE",
            "_BRAIN_FOG_RE",
            "_APPEND_PREFIX_RE",
            "_STRONG_REDIRECT_RE",
            "_ASSISTANT_SELF_REPLY_RE",
            "classify_midflight_intent",
            "_is_noise_steer",
            "_is_emotion_or_filler",
            "_is_actionable_midflight_steer",
            "VOICE_IDLE_RESET_S",
            "VOICE_IDLE_RESET_MIN_JOBS",
            "AUTO_DISPATCH_FINAL_DELAY_S",
            "AUTO_DISPATCH_REFINED_DELAY_S",
            "SILENT_CAPTION_MAX_AGE_S",
            "_HALLUCINATION_STOP_CHARS",
            "_is_hallucinated_model_delegate",
        ):
            self.assertFalse(hasattr(vc, deleted), f"Deleted legacy symbol still present in amphion_client: {deleted}")

        # Verify IntentRouter schema is strictly pure 3-enum classification (no free-text 'task' field)
        schema_props = set(ir.ROUTE_JSON_SCHEMA["json_schema"]["schema"]["properties"].keys())
        self.assertEqual(schema_props, {"intent", "goal_type", "complexity"})
        self.assertEqual(set(ir.ROUTE_JSON_SCHEMA["json_schema"]["schema"]["required"]), {"intent", "goal_type", "complexity"})

        for deleted in (
            "_ZH_SHOW_TASK_RE",
            "_ZH_ACTION_AFTER_RE",
            "_ZH_PAINT_APP_RE",
            "_ZH_QUESTION_TASK_RE",
            "is_zh_show_task",
            "is_zh_question_task",
            "_COMPLEX_TASK_RE",
            "is_complex_task",
        ):
            self.assertFalse(hasattr(fe, deleted), f"Deleted NL enumeration still present in frontend: {deleted}")

        for deleted in ("_ENTER_DICTATION_EXPLICIT_RE", "_INLINE_TYPE_RE", "parse_dictation_entry_intent"):
            self.assertFalse(hasattr(de, deleted), f"Deleted NL enumeration still present in dictation_engine: {deleted}")

    async def test_2_intent_router_protocol_slot1_schema_and_state_invariants(self):
        def fake_model(u: dict) -> dict:
            utt = u["utterance"]
            if "看着还行" in utt:
                return {"intent": "ignore", "goal_type": "act", "complexity": "simple"}
            if "继续把刚才那个做完" in utt:
                return {"intent": "new_task", "goal_type": "act", "complexity": "complex"}
            # Even if model mistakenly emits 'append' in IDLE state, invariant parser downgrades to 'new_task'
            if "idle_append_bug" in utt:
                return {"intent": "append", "goal_type": "annotate", "complexity": "simple"}
            return {"intent": "new_task", "goal_type": "answer", "complexity": "simple"}

        srv = _MockSlot1Server(fake_model)
        router = ir.IntentRouter(base_url=srv.base_url, api_key="test-key", slot_id=1)
        try:
            d1 = await router.route(utterance="嗯看着还行", state="VISUAL_AGENT", active_task="圈出3.6题干")
            self.assertEqual(d1.intent, "ignore")
            self.assertEqual(d1.task, "")
            self.assertEqual(d1.cached_tokens, 350)

            d2 = await router.route(
                utterance="继续把刚才那个做完",
                state="IDLE",
                recent_tasks=[("打开B站搜自动控制原理视频并看简介", "stopped", "已打开首页")],
            )
            self.assertEqual(d2.intent, "new_task")
            self.assertEqual(d2.complexity, "complex")
            # Verbatim utterance passthrough — router never paraphrases or rewrites user text
            self.assertEqual(d2.task, "继续把刚才那个做完")

            d3 = await router.route(utterance="idle_append_bug", state="IDLE")
            self.assertEqual(d3.intent, "new_task")
            self.assertEqual(d3.goal_type, "annotate")
            self.assertEqual(d3.task, "idle_append_bug")

            # Verify wire protocol sent to llama-server slot 1
            req0 = srv.requests[0]
            self.assertEqual(req0["id_slot"], 1)
            self.assertTrue(req0["cache_prompt"])
            self.assertEqual(req0["reasoning_budget_tokens"], 0)
            self.assertEqual(req0["max_tokens"], 40)
            self.assertEqual(req0["response_format"]["type"], "json_schema")
            self.assertTrue(req0["response_format"]["json_schema"]["strict"])
            self.assertEqual(set(req0["response_format"]["json_schema"]["schema"]["properties"].keys()), {"intent", "goal_type", "complexity"})
        finally:
            router.close()
            srv.close()

    async def test_3_focus_brain_driven_strictly_by_goal_spec(self):
        """GoalSpec.goal_type (annotate/answer/act) and complexity (simple/complex) govern FocusBrain without NL regex."""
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
        import freefall.providers.openai_compatible as compat

        fe.install(runner.auto_allow)

        # Complexity drives turn-1 System 1 vs System 2 purely via enum, NEVER via string length or keywords
        self.assertEqual(fe.decide_turn_thinking(turn=1, task="一条四十个字的非常非常非常非常非常非常长的句子", complexity="simple"), ("fast", 0, "routine"))
        self.assertEqual(fe.decide_turn_thinking(turn=1, task="点一下", complexity="complex"), ("think", fe.DYNAMIC_THINK_BUDGET, "complex_turn1"))

        # Even an opaque phrasing with ZERO annotation keywords completes in 1 turn when GoalSpec.goal_type == "annotate"
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=4)
        ring.push(_make_frame("#f6f2e9", 0.01, seq=1))
        tasks = TaskStore(":memory:", session="goalspec-ann")
        dec = get_decider("local")

        async def fake_sse(*a, **kw):
            kw["timing"].mark_headers()
            yield {"choices": [{"delta": {"content": 'circle 640 400 60 "标注" keep\ndone "已标出"\n'}}]}

        b = brain.Brain(
            provider=OpenAICompatibleProvider("qwen4-35b-a3b", "k", MOCK_API_BASE),
            decider=dec,
            ring=ring,
            executor=Executor(DryRunBackend(), clock, ks, live=True),
            clock=clock,
            killswitch=ks,
            gate=SafetyGate(dec, live=True, platform="windows", mode="off", confirmations=False),
            tasks=tasks,
            telemetry=Telemetry(ROOT / "runs", clock, enabled=False),
            config=BrainConfig(dry_run=False, coordinate_space="pixels", max_turns=2),
        )
        b._goal_spec = ir.GoalSpec(text="这边提示一下那个位置", goal_type="annotate", complexity="simple").to_dict()
        try:
            with patch.object(compat, "sse_json", fake_sse):
                res = await b.run("这边提示一下那个位置")
        finally:
            tasks.close()

        self.assertEqual(res.status, "done")
        self.assertEqual(res.turns, 1)

    async def test_4_desktop_routes_all_six_intents_via_intent_router(self):
        class ScriptedRouter:
            def __init__(self, table):
                self.table = table
                self.seen = []
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                self.seen.append((utterance, state, active_task))
                return self.table[utterance]

        router = ScriptedRouter({
            "不错不错看着挺舒服": ir.RouteDecision("ignore", "act", "simple", ""),
            "我要听写：今天天气真好": ir.RouteDecision("enter_dictation", "dictate", "simple", "今天天气真好"),
            "帮我把浏览器切出来": ir.RouteDecision("new_task", "act", "simple", "帮我把浏览器切出来"),
            "等会再顺手截个图": ir.RouteDecision("append", "act", "simple", "截个图"),
            "换去开记事本吧": ir.RouteDecision("redirect", "act", "simple", "打开记事本"),
            "停下别动了": ir.RouteDecision("cancel", "act", "simple", ""),
        })
        ws_msgs = []
        class FakeWS:
            async def send(self, packet):
                ws_msgs.append(json.loads(packet))

        inj = de.DryRunTextInjector()
        snap = de.FocusSnapshot(100, 100, "记事本", "Edit", True, False, True)
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: snap)
        d = vc.Desktop(FakeWS(), False, 10, fast_tools=False, dictation=ctrl, router=router)

        # 1) ignore -> no job started
        ok_ign = await d.route_and_dispatch("不错不错看着挺舒服", origin=1, source="qwen_asr")
        self.assertFalse(ok_ign)
        self.assertIsNone(d.job)

        # 2) enter_dictation -> Path A direct dictation entry + initial text
        ok_dict = await d.route_and_dispatch("我要听写：今天天气真好", origin=2, source="qwen_asr")
        self.assertTrue(ok_dict)
        self.assertEqual(d.state, "DICTATION")
        self.assertEqual(inj.buffer, "今天天气真好")
        await d.exit_dictation("test_reset", notify_hud=False)

        # 3) new_task -> append -> redirect -> cancel
        with tempfile.TemporaryDirectory(dir=ROOT / "runs", prefix="router-test-") as folder:
            steer_path = Path(folder) / "steer.jsonl"
            executed = []
            async def fake_exec(text, origin=None, source="model", goal_spec=None):
                executed.append((text, goal_spec.goal_type if goal_spec else None))
                d.steer_file = steer_path
                try:
                    await d.abort.wait()
                finally:
                    d.steer_file = None

            with patch.object(d, "execute", fake_exec):
                await d.route_and_dispatch("帮我把浏览器切出来", origin=3, source="qwen_asr")
                await asyncio.sleep(0)
                await d.route_and_dispatch("等会再顺手截个图", origin=4, source="qwen_asr")
                await d.route_and_dispatch("换去开记事本吧", origin=5, source="qwen_asr")
                await d.route_and_dispatch("停下别动了", origin=6, source="qwen_asr")
                self.assertTrue(d.job.done())

            self.assertEqual(executed, [("帮我把浏览器切出来", "act")])
            rows = [json.loads(ln) for ln in steer_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual([(r["mode"], r["text"], r["goal_spec"]["goal_type"]) for r in rows], [
                ("append", "截个图", "act"),
                ("interrupt", "打开记事本", "act"),
            ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
