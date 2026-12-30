"""Tests for Persistent Hot FocusBrain Worker, in-memory stop/steer, crash fallback, and focus_window parse fix."""
from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import amphion_client as vc
import hud_bridge as hb
import titan_freefall_frontend as fe
import titan_freefall_runner as runner


class _MockOpenAIServer:
    """Local loopback mock OpenAI-compatible streaming server for real hot_brain_worker.py subprocess tests."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.responses: list[list[str]] = []
        self.delay_s: float = 0.0
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.port: int = 0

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
                    "usage": {"prompt_tokens": 2000, "prompt_tokens_details": {"cached_tokens": 1200}},
                }
                self.wfile.write(("data: " + json.dumps(done_ev) + "\n\n").encode("utf-8"))
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self.port

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


class HotWorkerTest(unittest.IsolatedAsyncioTestCase):
    def test_1_focus_window_concatenated_same_line_parse_fix(self):
        import freefall.commands as ff_commands
        from freefall.commands import Command

        fe.install(runner.auto_allow)
        cases = [
            ('focus_window "Chrome"', "Chrome"),
            ('focus_window "Chrome"point "Click the Chrome icon"', "Chrome"),
            ('focus_window "Chrome"point 441 21', "Chrome"),
            ("switch_window 'PDFgear'done \"ok\"", "PDFgear"),
            ('focus_window "生图 - Google Gemini"', "生图 - Google Gemini"),
        ]
        for raw, expected in cases:
            cmd = ff_commands.parse_line(raw)
            self.assertIsInstance(cmd, Command, f"Failed to parse {raw!r}")
            self.assertEqual(cmd.verb, "focus_window")
            self.assertEqual(cmd.args["query"], expected, f"Dirty keyword from {raw!r}: {cmd.args}")

    async def test_2_real_hot_worker_reuses_pid_streams_hud_and_isolates_tasks(self):
        mock_srv = _MockOpenAIServer()
        port = mock_srv.start()
        mock_srv.responses = [
            ['box 100 120 200 150 "面板" keep\n', 'done "已标注面板"\n'],
            ['answer "这是第二轮的', '独立流式回答内容，', '没有任何上一轮残留。"\n'],
        ]
        bridge = hb.HudBridge()
        await bridge.start(launch_hud=False)
        hud_r, hud_w = await asyncio.open_connection("127.0.0.1", bridge.port)
        hud_w.write((json.dumps({"type": "hello", "role": "hud", "token": bridge.token}) + "\n").encode("utf-8"))
        await hud_w.drain()

        received = []

        async def collect():
            while True:
                ln = await hud_r.readline()
                if not ln:
                    break
                received.append(json.loads(ln.decode("utf-8", "replace")))

        collector = asyncio.create_task(collect())
        env_patch = {
            "OPENAI_COMPATIBLE_API_KEY": "test-key",
            "FREEFALL_OPENAI_COMPATIBLE_BASE_URL": f"http://127.0.0.1:{port}/v1",
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "FREEFALL_POINTER": "off",
            "TITAN_DYNAMIC_THINK": "1",
        }
        client = vc.HotBrainClient(hud=bridge)
        try:
            with patch.dict(os.environ, env_patch):
                ok = await client.start(wait_ready=True, ready_timeout=10.0)
                self.assertTrue(ok, f"HotBrainClient did not become ready: {client.ready_meta}")
                pid1 = client.ready_meta.get("pid")
                self.assertTrue(client.ready_meta.get("hud_ok"))

                # Task 1: box + done
                r1 = await client.run_task(text="把面板圈起来", live=False, max_turns=2, source="qwen_asr", abort=asyncio.Event())
                self.assertEqual(r1["status"], "done")
                self.assertEqual(r1["turns"], 1)
                self.assertEqual(client.proc.pid, pid1)

                # Task 2 on the EXACT same warm worker PID: streaming answer auto-done in 1 turn
                r2 = await client.run_task(text="告诉我这一页在讲什么", live=False, max_turns=2, source="typed", abort=asyncio.Event())
                self.assertEqual(r2["status"], "done")
                self.assertEqual(r2["turns"], 1)
                self.assertEqual(client.proc.pid, pid1)
                # Ensure Task 2 prompt does NOT contain Task 1's task string (no cross-task contamination)
                t2_user_msg = str(mock_srv.requests[1]["messages"][-1]["content"])
                self.assertNotIn("把面板圈起来", t2_user_msg)
                self.assertIn("告诉我这一页在讲什么", t2_user_msg)
                await asyncio.sleep(0.15)
        finally:
            await client.aclose()
            hud_w.close()
            collector.cancel()
            await asyncio.gather(collector, return_exceptions=True)
            await bridge.aclose()
            mock_srv.stop()

        self.assertFalse(client.is_alive())
        self.assertTrue(any(e.get("type") == "draw" and e.get("verb") == "box" for e in received), f"Missing box event: {received}")
        self.assertTrue(any(e.get("type") == "answer_stream" for e in received), f"Missing answer_stream: {received}")
        self.assertTrue(any(e.get("type") == "answer" and "独立流式回答内容" in e.get("text", "") for e in received), f"Missing answer: {received}")

    async def test_3_in_memory_steer_stop_and_automatic_cold_fallback_on_crash(self):
        # Part A: In-memory stop & steer via real hot worker
        mock_srv = _MockOpenAIServer()
        port = mock_srv.start()
        mock_srv.delay_s = 0.25
        mock_srv.responses = [
            ['press ctrl+t\n', 'wait 400\n', 'done "should_be_stopped"\n'],
            ['press ctrl+t\n', 'done "step1"\n'],
            ['enter_dictation\n'],
        ]
        env_patch = {
            "OPENAI_COMPATIBLE_API_KEY": "test-key",
            "FREEFALL_OPENAI_COMPATIBLE_BASE_URL": f"http://127.0.0.1:{port}/v1",
            "NO_PROXY": "127.0.0.1,localhost,::1",
            "FREEFALL_POINTER": "off",
            "TITAN_DYNAMIC_THINK": "1",
        }
        client = vc.HotBrainClient(hud=None)
        try:
            with patch.dict(os.environ, env_patch):
                self.assertTrue(await client.start(wait_ready=True, ready_timeout=10.0))

                # 1) Instant in-memory stop
                abort_ev = asyncio.Event()
                t_stop = asyncio.create_task(
                    client.run_task(text="打开标签页", live=False, max_turns=3, source="typed", abort=abort_ev)
                )
                await asyncio.sleep(0.12)
                abort_ev.set()
                res_stop = await asyncio.wait_for(t_stop, timeout=5.0)
                self.assertEqual(res_stop["status"], "stopped")

                # 2) Instant in-memory append steer -> seamless handover to enter_dictation
                mock_srv.requests.clear()
                mock_srv.responses = [
                    ['press ctrl+t\n', 'done "step1"\n'],
                    ['enter_dictation\n'],
                ]
                mock_srv.delay_s = 0.15
                t_app = asyncio.create_task(
                    client.run_task(text="打开新标签页", live=False, max_turns=4, source="typed", abort=asyncio.Event())
                )
                await asyncio.sleep(0.08)
                self.assertTrue(client.steer("顺便聚焦输入框进入听写", mode="append"))
                res_app = await asyncio.wait_for(t_app, timeout=6.0)
                self.assertEqual(res_app["status"], "done")
                self.assertEqual(res_app["handover"], "dictation")
        finally:
            await client.aclose()
            mock_srv.stop()

        # Part B: Crash/error in hot worker seamlessly falls back to Desktop._execute_cold() & triggers background restart
        class FailingHotWorker:
            def __init__(self):
                self.restarted = asyncio.Event()
            def is_ready(self):
                return True
            def has_active_job(self):
                return False
            async def run_task(self, **kw):
                raise vc.HotWorkerError("simulated worker crash")
            async def restart(self):
                self.restarted.set()
                return True

        ws_msgs = []
        class FakeWS:
            async def send(self, packet):
                ws_msgs.append(json.loads(packet))

        hw = FailingHotWorker()
        desk = vc.Desktop(FakeWS(), False, 10, fast_tools=False, hot_worker=hw)
        cold_calls = []

        async def fake_cold(text, source, *, prev_task="", goal_spec=None):
            cold_calls.append((text, source))
            return 0, "done", "冷通道兜底完成", ""

        desk.abort = asyncio.Event()
        with patch.object(desk, "_execute_cold", side_effect=fake_cold):
            await desk.execute("测试崩溃自动回退", origin=77, source="qwen_asr")
            await asyncio.wait_for(hw.restarted.wait(), timeout=2.0)

        self.assertEqual(cold_calls, [("测试崩溃自动回退", "qwen_asr")])
        self.assertTrue(any("冷通道兜底完成" in m.get("text", "") for m in ws_msgs))


if __name__ == "__main__":
    unittest.main(verbosity=2)
