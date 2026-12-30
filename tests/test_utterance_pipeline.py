"""Unit & integration tests for Step 2: Monotonic `utterance_id` UtterancePipeline (Event-Driven, Zero 4B Routing Authority).

Verifies:
  1) Strict per-uid idempotency across `user.text(final)` -> `user.text.refined` / `user.text.refine_skipped` (no double dispatch, no drops);
  2) Pure silence with 4B phantom `tool_call` / `reply.done` storms produces ZERO IntentRouter calls and ZERO desktop jobs;
  3) 10-turn mixed continuous stream (idle chatter, new task, mid-flight approval, mid-flight append, mid-flight redirect,
     cancel, dictation entry, streaming dictation + refined in-place fix + exit, and refine_skipped fallback) executes
     with 0 drops, 0 duplicates, 0 reconnects, and zero dictation leakage into IntentRouter.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import amphion_client as vc
import dictation_engine as de
import intent_router as ir


class _FakeWS:
    def __init__(self, events=None):
        self._events = list(events or [])
        self.sent: list[dict] = []

    async def send(self, packet):
        if isinstance(packet, str):
            self.sent.append(json.loads(packet))

    def __aiter__(self):
        async def gen():
            for delay, item in self._events:
                if delay:
                    await asyncio.sleep(delay)
                yield json.dumps(item, ensure_ascii=False)
        return gen()


class _FakeSD:
    class RawInputStream:
        def __init__(self, *a, **kw):
            pass
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False


class Step2UtterancePipelineTest(unittest.IsolatedAsyncioTestCase):
    async def test_1_strict_idempotency_across_refined_and_refine_skipped(self):
        routed = []

        class SpyRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                routed.append((utterance, state))
                return ir.RouteDecision("new_task", "act", "simple", utterance)

        dispatched = []
        d = vc.Desktop(_FakeWS(), False, 10, fast_tools=False, router=SpyRouter())

        async def fake_exec(text, origin=None, source="model", goal_spec=None):
            dispatched.append((source, text))
            d.state = "IDLE"

        pipe = vc.UtterancePipeline(d)
        with patch.object(d, "execute", fake_exec):
            # uid=1: final -> refined (qwen_asr), then duplicate refined & refine_skipped must be ignored
            self.assertEqual(await pipe.on_final("打开 CROM", utterance_id=1), "pending_terminal")
            self.assertEqual(dispatched, [])
            self.assertEqual(await pipe.on_refined(1, "打开 Chrome"), "routed_refined")
            await asyncio.sleep(0)
            self.assertEqual(await pipe.on_refined(1, "打开 Chrome"), "duplicate")
            self.assertEqual(await pipe.on_refine_skipped(1, caption="打开 CROM", reason="late"), "duplicate")
            self.assertEqual(await pipe.on_final("打开 CROM", utterance_id=1), "duplicate")

            # uid=2: final -> refine_skipped (uses hotword-normalized caption immediately with source="user_asr")
            self.assertEqual(await pipe.on_final("切到 PDFgear", utterance_id=2), "pending_terminal")
            self.assertEqual(await pipe.on_refine_skipped(2, caption="切到 PDFgear", reason="audio_short"), "routed_skipped")
            await asyncio.sleep(0)
            self.assertEqual(await pipe.on_refined(2, "迟到的精听"), "duplicate")

            # uid=None (server without DelegationASR): final dispatches directly
            self.assertEqual(await pipe.on_final("打开记事本", utterance_id=None), "routed_direct")
            await asyncio.sleep(0)

        self.assertEqual(dispatched, [
            ("qwen_asr", "打开 Chrome"),
            ("user_asr", "切到 PDFgear"),
            ("user_asr", "打开记事本"),
        ])
        self.assertEqual(len(routed), 3)

    async def test_2_silent_room_4b_storm_triggers_zero_router_calls_and_zero_jobs(self):
        router_calls = []

        class SpyRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                router_calls.append(utterance)
                return ir.RouteDecision("new_task", "act", "simple", utterance)

        events = []
        for i in range(1, 11):
            events.append((0.005, {"type": "tool_call", "frame": i, "name": "delegate", "arguments": {"kind": "task", "text": f"静音幻觉任务{i}"}}))
            events.append((0.005, {"type": "reply.done", "text": f"我确认一下刚才的回复，第{i}次自言自语。" * 6}))
        events.append((0.05, {"type": "stats", "idle_paused": True}))

        dispatched = []
        async def fake_exec(self_d, text, origin=None, source="model", goal_spec=None):
            dispatched.append((source, text))

        with patch.object(vc, "audio_devices", return_value=_FakeSD()), \
             patch.object(vc.Desktop, "execute", fake_exec):
            reason = await vc.talk(_FakeWS(events), False, 10, hud=None, fast_tools=False, router=SpyRouter())

        self.assertEqual(router_calls, [])
        self.assertEqual(dispatched, [])
        self.assertNotEqual(reason, "reset_voice")

    async def test_3_ten_turn_mixed_stream_zero_drops_zero_dups_zero_dictation_leak(self):
        router_seen = []

        class ScriptedRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                router_seen.append((utterance, state))
                if "看着不错" in utterance or "破网" in utterance:
                    return ir.RouteDecision("ignore", "act", "simple", "")
                if "顺便" in utterance:
                    return ir.RouteDecision("append", "annotate", "simple", utterance)
                if "换去开计算器" in utterance:
                    return ir.RouteDecision("redirect", "act", "simple", utterance)
                if "停一下" in utterance:
                    return ir.RouteDecision("cancel", "act", "simple", "")
                if "进入听写" in utterance:
                    return ir.RouteDecision("enter_dictation", "dictate", "simple", "")
                return ir.RouteDecision("new_task", "act", "simple", utterance)

        inj = de.DryRunTextInjector()
        snap = de.FocusSnapshot(777, 777, "记事本", "Edit", True, False, True)
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: snap)

        with tempfile.TemporaryDirectory(dir=ROOT / "runs", prefix="pipe10-") as folder:
            steer_path = Path(folder) / "steer.jsonl"
            started_jobs = []
            stopped_jobs = []

            async def fake_exec(self_d, text, origin=None, source="model", goal_spec=None):
                started_jobs.append((source, text))
                self_d.steer_file = steer_path
                try:
                    # First job stays open until cancelled; last job finishes immediately
                    if "打开浏览器" in text:
                        await self_d.abort.wait()
                        stopped_jobs.append(text)
                    else:
                        await asyncio.sleep(0.01)
                finally:
                    self_d.steer_file = None
                    self_d.active_task_text = ""
                    self_d.state = "IDLE"

            events = [
                # Turn 1: Idle chatter -> ignored
                (0.01, {"type": "user.text", "final": True, "utterance_id": 1, "text": "这破网真卡"}),
                (0.01, {"type": "user.text.refined", "utterance_id": 1, "text": "这破网真卡。"}),
                # Turn 2: New task -> starts long job
                (0.01, {"type": "user.text", "final": True, "utterance_id": 2, "text": "帮我打开浏览器"}),
                (0.01, {"type": "user.text.refined", "utterance_id": 2, "text": "帮我打开浏览器"}),
                # Interleaved 4B noise -> must be completely ignored
                (0.01, {"type": "tool_call", "frame": 99, "name": "delegate", "arguments": {"kind": "task", "text": "4B乱插嘴"}}),
                # Turn 3: Mid-flight approval -> ignored, job keeps running
                (0.01, {"type": "user.text", "final": True, "utterance_id": 3, "text": "嗯看着不错"}),
                (0.01, {"type": "user.text.refined", "utterance_id": 3, "text": "嗯看着不错"}),
                # Turn 4: Mid-flight append -> written to steer.jsonl (mode=append)
                (0.01, {"type": "user.text", "final": True, "utterance_id": 4, "text": "顺便圈出右上角"}),
                (0.01, {"type": "user.text.refined", "utterance_id": 4, "text": "顺便圈出右上角"}),
                # Turn 5: Mid-flight redirect -> written to steer.jsonl (mode=interrupt)
                (0.01, {"type": "user.text", "final": True, "utterance_id": 5, "text": "换去开计算器"}),
                (0.01, {"type": "user.text.refined", "utterance_id": 5, "text": "换去开计算器"}),
                # Turn 6: Cancel -> stops job cleanly
                (0.01, {"type": "user.text", "final": True, "utterance_id": 6, "text": "停一下"}),
                (0.01, {"type": "user.text.refine_skipped", "utterance_id": 6, "caption": "停一下", "reason": "audio_short"}),
                # Turn 7: Enter dictation -> locks onto focused editable box
                (0.01, {"type": "user.text", "final": True, "utterance_id": 7, "text": "进入听写模式"}),
                (0.01, {"type": "user.text.refined", "utterance_id": 7, "text": "进入听写模式"}),
                # Turn 8: Dictation sentence (streaming + refined LCP fix) -> MUST NOT enter IntentRouter!
                (0.01, {"type": "user.text", "final": False, "delta": "今天测刘氏听写"}),
                (0.01, {"type": "user.text", "final": True, "utterance_id": 8, "text": "今天测刘氏听写"}),
                (0.01, {"type": "user.text.refined", "utterance_id": 8, "text": "今天测流式听写"}),
                # Turn 9: Exit dictation + late refined for uid=9 must NOT leak to IntentRouter!
                (0.01, {"type": "user.text", "final": True, "utterance_id": 9, "text": "退出听写"}),
                (0.01, {"type": "user.text.refined", "utterance_id": 9, "text": "退出听写。"}),
                # Turn 10: Fresh task via refine_skipped -> dispatches with source="user_asr"
                (0.01, {"type": "user.text", "final": True, "utterance_id": 10, "text": "打开记事本"}),
                (0.01, {"type": "user.text.refine_skipped", "utterance_id": 10, "caption": "打开记事本", "reason": "timeout"}),
                (0.08, {"type": "stats", "idle_paused": False}),
            ]

            orig_desktop_cls = vc.Desktop
            def _make_desktop(*a, **kw):
                kw["dictation"] = ctrl
                return orig_desktop_cls(*a, **kw)

            with patch.object(vc, "audio_devices", return_value=_FakeSD()), \
                 patch.object(vc, "Desktop", side_effect=_make_desktop), \
                 patch.object(orig_desktop_cls, "execute", fake_exec):
                await vc.talk(_FakeWS(events), False, 10, hud=None, fast_tools=False, router=ScriptedRouter())

            self.assertEqual(started_jobs, [("qwen_asr", "帮我打开浏览器"), ("user_asr", "打开记事本")])
            self.assertEqual(stopped_jobs, ["帮我打开浏览器"])
            self.assertEqual(inj.buffer, "今天测流式听写")
            # Dictation utterances (uid 8 & 9) MUST NEVER leak into IntentRouter!
            routed_texts = [t for t, _ in router_seen]
            self.assertNotIn("今天测流式听写", routed_texts)
            self.assertNotIn("退出听写。", routed_texts)
            self.assertNotIn("4B乱插嘴", routed_texts)
            rows = [json.loads(ln) for ln in steer_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual([(r["mode"], r["text"]) for r in rows], [
                ("append", "顺便圈出右上角"),
                ("interrupt", "换去开计算器"),
            ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
