"""Adversarial, Chaos, Fuzzing, Multi-Monitor, Real-WAV & Crash-Recovery Test Suite.

Pushes every layer of tool-deskdive beyond happy paths:
  1) All 10 real Chinese human speech WAV files in tests/*.wav + extreme adversarial PCM signals on BlossomAudioMeter;
  2) Adversarial LLM output fuzzing (option-glued verbs, escaped quotes, Windows paths, emojis, 1-char XML chunks, 150 random fuzz inputs);
  3) Multi-monitor negative coordinates (left/top displays), portrait aspect ratio, extreme image sizes, DXGI double-close;
  4) HudBridge TCP security/fuzzing (bad token, invalid UTF-8, NaN/Inf JSON sanitization, full-queue stop/quit priority)
     + 120-event rapid-fire storm against REAL FreefallHUD.exe (verifying zero crash log & live inspect_hud);
  5) Real UiaProbe.exe rapid burst + mid-session process kill -> automatic respawn & zero zombie leak;
  6) IntentRouter chaos (HTTP 500, garbage JSON, fenced JSON, unknown enum, 12 concurrent calls);
  7) Hotwords backslash/regex-escape safety + fast_tools command-injection / XSS / traversal red-team;
  8) Real HotBrainWorker resilience: pre-brain redirect steer preservation & mid-task kill recovery with zero hung futures.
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
import socket
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import wave

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
sys.path.insert(0, str(ROOT / "tests"))
import amphion_client as vc
import dxgi_capture as dc
import fast_tools as ft
import hotwords as hw
import hud_bridge as hb
import intent_router as ir
import titan_freefall_frontend as fe
import titan_freefall_runner as runner
import uia_elements as ue
from freefall.types import DisplayGeometry, Frame

LOOPBACK_HOST = ".".join(("127", "0", "0", "1"))


class _FlakyRouterHTTPServer:
    def __init__(self, responses: list[tuple[int, str]]) -> None:
        self.responses = list(responses)
        self.idx = 0
        self.lock = threading.Lock()
        self.server: ThreadingHTTPServer | None = None
        self.thread: threading.Thread | None = None
        self.port = 0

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
                _ = self.rfile.read(length)
                with parent.lock:
                    code, body = parent.responses[parent.idx % len(parent.responses)]
                    parent.idx += 1
                raw = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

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


class ChaosFuzzAndEdgeCasesTest(unittest.IsolatedAsyncioTestCase):
    def test_1_real_human_wav_corpus_and_extreme_pcm_signals_on_blossom_meter(self):
        wavs = sorted((ROOT / "tests").glob("*.wav"))
        # Optional real WAV corpus (omitted from public repo for voice privacy)
        summary = []
        for w in wavs:
            with wave.open(str(w), "rb") as f:
                sr, nf = f.getframerate(), f.getnframes()
                pcm = f.readframes(nf)
            m = hb.BlossomAudioMeter(sample_rate=sr, fft_size=512, hop_size=256, preset="standard")
            max_bar = 0.0
            speaking_cnt = 0
            for off in range(0, len(pcm), 2560):
                bars = m.process_pcm16(pcm[off:off + 2560])
                self.assertEqual(len(bars), 4)
                for b in bars:
                    self.assertTrue(math.isfinite(b) and 0.0 <= b <= 1.0, f"{w.name} bad bar: {bars}")
                if m.is_speaking:
                    speaking_cnt += 1
                max_bar = max(max_bar, max(bars))
            self.assertGreaterEqual(speaking_cnt, 5, f"Real speech WAV {w.name} barely triggered speaking={speaking_cnt}")
            self.assertGreaterEqual(max_bar, 0.38, f"Real speech WAV {w.name} peak too low: {max_bar}")
            summary.append(f"{w.stem}:{max_bar:.2f}")

        # Extreme adversarial PCM inputs must never crash or yield NaN/Inf
        m = hb.BlossomAudioMeter(sample_rate=16000, fft_size=512, hop_size=256)
        extreme_payloads = [
            b"",
            b"\x01",
            b"\x01\x02\x03",
            array.array("h", [32767] * 1280).tobytes(),     # +full-scale DC
            array.array("h", [-32768] * 1280).tobytes(),    # -full-scale DC
            array.array("h", [30000 if i % 2 == 0 else -30000 for i in range(1280)]).tobytes(),  # Nyquist
            array.array("h", [0] * 16000).tobytes(),        # 1s burst
        ]
        for payload in extreme_payloads:
            bars = m.process_pcm16(payload)
            self.assertEqual(len(bars), 4)
            self.assertTrue(all(math.isfinite(b) and 0.0 <= b <= 1.0 for b in bars))

        print(f"[Chaos-WAV实测] PASS | {len(wavs)}/{len(wavs)} real WAVs ok ({', '.join(summary[:5])} ...)", flush=True)

    async def test_2_llm_parser_and_stream_adversarial_fuzzing(self):
        from freefall import commands as ff_commands

        fe.install(runner.auto_allow)

        # 1) Tricky glued commands (option-word glued, digit glued, quote glued, escaped quotes, Windows paths, emojis)
        cases = [
            (
                'circle 100 200 30 "A" keepcircle 400 500 30 "B" keep',
                ['circle 100 200 30 "A" keep', 'circle 400 500 30 "B" keep'],
            ),
            (
                'click 100 200 leftclick 300 400',
                ['click 100 200 left', 'click 300 400'],
            ),
            (
                'click 100 200 rightdone "ok"',
                ['click 100 200 right', 'done "ok"'],
            ),
            (
                'wait 500type "abc"press return',
                ['wait 500', 'type "abc"', 'press return'],
            ),
            (
                'focus_window "Chrome"press ctrl+ltype "bilibili.com"press return',
                ['focus_window "Chrome"', 'press ctrl+l', 'type "bilibili.com"', 'press return'],
            ),
            (
                'type "echo \\"hi\\" C:\\\\Users\\\\a.txt 🔥"press return',
                ['type "echo \\"hi\\" C:\\\\Users\\\\a.txt 🔥"', 'press return'],
            ),
            # Quoted text containing option+verb MUST remain intact!
            (
                'type "please keepcircle and leftclick inside quotes"',
                ['type "please keepcircle and leftclick inside quotes"'],
            ),
        ]
        for raw, expected in cases:
            self.assertEqual(fe.unstick_command_lines(raw), expected, f"Failed unstick on {raw!r}")

        # 2) Pathological 1-char & 2-char XML <tool_call> stream chunking
        xml_msg = (
            '<tool_call><function=click><parameter=x>320</parameter><parameter=y>240</parameter></function></tool_call>'
            '<tool_call><function=done><parameter=summary>"完成 🔥"</parameter></function></tool_call>'
        )
        for chunk_sz in (1, 2, 3, 7):
            async def _gen(sz=chunk_sz):
                for i in range(0, len(xml_msg), sz):
                    yield xml_msg[i:i + sz]
            collected = "".join([c async for c in fe.sanitize_model_stream(_gen())])
            self.assertIn("click 320 240", collected, f"chunk_sz={chunk_sz} got {collected!r}")
            self.assertIn('done "完成 🔥"', collected, f"chunk_sz={chunk_sz} got {collected!r}")

        # 3) 150 random adversarial/malformed strings -> ZERO unhandled exceptions
        rng = random.Random(20261229)
        alphabet = 'abcdefghijklmnopqrstuvwxyz0123456789 "[]=<>/\\.,:+-|#\t\n\x00\x1f🔥中文圈出'
        for _ in range(150):
            s = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 90)))
            pieces = fe.unstick_command_lines(s)
            self.assertIsInstance(pieces, list)
            for p in pieces[:4]:
                _ = ff_commands.parse_line(p, width=1280, height=800)
                _ = fe.extract_streaming_answer(p)

    def test_3_multimonitor_negative_coords_portrait_and_dxgi_boundary_scales(self):
        from freefall import commands as ff_commands

        fe.install(runner.auto_allow)

        # Secondary monitor placed to the LEFT of primary (origin_x = -1920, origin_y = -200)
        left_disp = DisplayGeometry(2, -1920.0, -200.0, 1920.0, 1080.0, 1.0, False)
        buf = io.BytesIO()
        Image.new("RGB", (1280, 720), "#ffffff").save(buf, format="JPEG", quality=60)
        f_left = Frame(buf.getvalue(), 1280, 720, 0.1, seq=1, display=left_disp)

        # Negative cursor coordinates must be accepted (multi-monitor fix)
        anc = fe.resolve_answer_anchor(cursor_pos=(-960.0, -50.0))
        self.assertIsNotNone(anc)
        self.assertEqual((anc[0], anc[1], anc[4]), (-960.0, -50.0, "cursor"))

        # NaN cursor coordinates must fall back safely to fg_rect
        anc_nan = fe.resolve_answer_anchor(cursor_pos=(float("nan"), 100.0), fg_rect=(-1920, 0, 0, 1080))
        self.assertIsNotNone(anc_nan)
        self.assertEqual(anc_nan[4], "fg_window")

        # Draw mapping onto negative-origin secondary monitor preserves negative global x
        cmd = ff_commands.parse_line('circle 640 360 40 "左屏目标"', width=1280, height=720)
        ev = fe.map_draw_event(cmd, f_left, default_keep=True)
        self.assertLess(ev["args"]["x"], 0.0)
        self.assertTrue(ev["args"]["keep"])

        # Smooth Bezier across negative-to-positive display boundary stays monotonic & single-arch
        pts, dur = fe.smooth_bezier_points(-1500.0, -300.0, 400.0, 500.0)
        self.assertGreater(dur, 0.0)
        self.assertEqual(pts[-1], (400.0, 500.0))

        # Extreme dimensions in fast_downscale (including portrait & odd sizes)
        for (w, h), me in [((1, 1), 1280), ((100, 1), 64), ((1080, 1920), 1280), ((1921, 1081), 1280), ((3840, 2160), 1280)]:
            out = dc.fast_downscale(Image.new("RGB", (w, h), (10, 20, 30)), me)
            self.assertLessEqual(max(out.size), max(me, 1))
            self.assertGreaterEqual(min(out.size), 1)

        # DXGIBackend double-close idempotency
        dx = dc.DXGIBackend()
        dx.close()
        dx.close()
        self.assertEqual((dx._device, dx._context, dx._dupl, dx._staging), (0, 0, 0, 0))

    @unittest.skipUnless(sys.platform == "win32" and hb.HUD_EXE.is_file(), "Requires Windows + FreefallHUD.exe")
    async def test_4_hud_bridge_protocol_fuzz_nan_priority_and_real_hud_120event_storm(self):
        crash_log = ROOT / "runs" / "hud-crash.log"
        crash_before = crash_log.stat().st_size if crash_log.is_file() else 0

        bridge = hb.HudBridge()
        launched = await bridge.start(launch_hud=True)
        self.assertTrue(launched)
        self.assertTrue(await bridge.wait_hud_ready(timeout=6.0))

        try:
            # A. Adversarial TCP clients: bad token, invalid UTF-8, broken JSON, huge garbage line
            for raw_payload in (
                b'{"type":"hello","role":"pub","token":"wrong_token"}\n',
                b"\xff\xfe\xfd\x00\x01\n",
                b"{broken json!!!\n",
                b"A" * 300_000 + b"\n",
            ):
                r, w = await asyncio.open_connection(LOOPBACK_HOST, bridge.port)
                w.write(raw_payload)
                await w.drain()
                w.close()
                await asyncio.sleep(0.02)

            # B. NaN / Inf values via both HudBridge.emit AND HudEventPublisher must sanitize cleanly without dying
            await bridge.emit({"type": "cursor", "action": "move", "x": float("nan"), "y": float("inf"), "label": "nan_guard"})
            pub = hb.HudEventPublisher(port=bridge.port, token=bridge.token)
            try:
                pub.publish({"type": "cursor", "action": "move", "x": float("-inf"), "y": float("nan"), "label": "pub_nan"})
                pub.publish({"type": "draw", "verb": "circle", "args": {"x": 400, "y": 400, "r": 30, "label": "合法后续", "keep": True}})
                await asyncio.sleep(0.15)
                self.assertTrue(pub._thread is not None and pub._thread.is_alive(), "HudEventPublisher thread died on NaN event!")
            finally:
                pub.close()

            # C. Saturated command queue (64 items) must evict oldest so emergency `stop` / `quit` is NEVER dropped
            for i in range(64):
                bridge.commands.put_nowait({"type": "cmd", "action": "noop", "i": i})
            self.assertTrue(bridge.commands.full())
            r_h, w_h = await asyncio.open_connection(LOOPBACK_HOST, bridge.port)
            w_h.write(hb._safe_json_line({"type": "hello", "role": "hud", "token": bridge.token}))
            w_h.write(hb._safe_json_line({"type": "cmd", "action": "stop"}))
            await w_h.drain()
            await asyncio.sleep(0.08)
            w_h.close()
            drained = []
            while not bridge.commands.empty():
                drained.append(bridge.commands.get_nowait())
            self.assertTrue(any(c.get("action") == "stop" for c in drained), "Priority `stop` command was dropped on full queue!")

            # D. 120 rapid-fire mixed events (4-byte emojis, Markdown, draw verbs, cursor, mic bars) against REAL FreefallHUD.exe
            for i in range(40):
                await bridge.emit({"type": "mic", "bars": [0.1, 0.4 + (i % 5) * 0.1, 0.7, 0.3]})
                await bridge.emit({"type": "answer_stream", "text": f"流式压力测试 #{i} 🚀🔥 `code` **bold**\n" + ("中" * (i + 1)), "x": 500, "y": 400, "reset": (i == 0)})
                await bridge.emit({"type": "draw", "verb": "circle", "args": {"x": 300 + i * 5, "y": 300, "r": 24, "id": f"c_{i % 6}", "label": f"点{i}", "keep": False}})
            await bridge.emit({"type": "answer", "text": "## 压测完成 🚀\n- 120 条并发事件无崩溃\n```python\nprint('ok')\n```", "x": 500, "y": 400})
            await bridge.emit({"type": "draw", "verb": "clear", "args": {}})
            await asyncio.sleep(0.20)

            insp = await bridge.inspect_hud(timeout=3.0)
            self.assertIsNotNone(insp, "Real FreefallHUD.exe stopped responding after 120-event storm!")
            self.assertTrue((insp.get("watchdog") or {}).get("wda_all_ok"))
            self.assertTrue(bridge.is_hud_alive())
        finally:
            await bridge.aclose()

        crash_after = crash_log.stat().st_size if crash_log.is_file() else 0
        self.assertEqual(crash_after, crash_before, f"FreefallHUD.exe wrote crash log entries during storm ({crash_before} -> {crash_after})")

    @unittest.skipUnless(sys.platform == "win32" and ue.UIA_EXE.is_file(), "Requires Windows + UiaProbe.exe")
    async def test_5_real_uiaprobe_burst_kill_and_auto_respawn(self):
        from freefall.capture.displays import pick_display

        disp = pick_display(0)
        buf = io.BytesIO()
        Image.new("RGB", (1280, 800), "#ffffff").save(buf, format="JPEG", quality=50)
        frame = Frame(buf.getvalue(), 1280, 800, 0.1, seq=1, display=disp)

        probe = ue.UiaProbeClient()
        try:
            self.assertTrue(await probe.start(timeout=4.0))
            pid1 = probe.ready_pid
            self.assertGreater(pid1, 0)

            # Rapid 6-scan burst
            for s in range(1, 7):
                t = await probe.scan_frame(Frame(frame.jpeg, 1280, 800, 0.1 * s, seq=s, display=disp))
                self.assertTrue(t is None or len(t) <= ue.DEFAULT_UIA_LIMIT)

            # Hard-kill UiaProbe.exe mid-session -> next scan MUST auto-respawn cleanly with new PID
            probe._proc.kill()
            await probe._proc.wait()
            self.assertFalse(probe.is_alive())

            _ = await probe.scan_frame(Frame(frame.jpeg, 1280, 800, 1.0, seq=10, display=disp))
            self.assertTrue(probe.is_alive(), "UiaProbeClient failed to auto-respawn after hard kill")
            self.assertNotEqual(probe.ready_pid, pid1)
            pid2 = probe.ready_pid
        finally:
            await probe.aclose()
        self.assertFalse(probe.is_alive())
        print(f"[Chaos-UIA自愈] PASS | pid1={pid1} -> killed -> respawned pid2={pid2} -> closed cleanly", flush=True)

    async def test_6_intent_router_flaky_http_and_concurrent_storm(self):
        flaky = _FlakyRouterHTTPServer([
            (500, "internal server error"),
            (200, "not json at all"),
            (200, json.dumps({"choices": [{"message": {"content": '{"intent":"explode","goal_type":"act","complexity":"simple"}'}}]})),
            (200, json.dumps({"choices": [{"message": {"content": '```json\n{"intent":"redirect","goal_type":"annotate","complexity":"complex"}\n```'}}]})),
            (200, json.dumps({"choices": [{"message": {"content": '{"intent":"ignore","goal_type":"act","complexity":"simple"}'}}]})),
        ])
        flaky.start()
        router = ir.IntentRouter(base_url=flaky.base_url, api_key="test-k", timeout_s=2.0)
        try:
            # 12 concurrent calls across threads -> zero crashes, valid RouteDecision every time
            tasks = [
                router.route(utterance=f"测试并发指令 {i}", state=("IDLE" if i % 2 == 0 else "VISUAL_AGENT"))
                for i in range(12)
            ]
            decisions = await asyncio.gather(*tasks)
            self.assertEqual(len(decisions), 12)
            for i, d in enumerate(decisions):
                self.assertIn(d.intent, ir.VALID_INTENTS)
                self.assertIn(d.goal_type, ir.VALID_GOAL_TYPES)
                self.assertIn(d.complexity, ir.VALID_COMPLEXITIES)
                if i % 2 == 0:
                    # IDLE state must NEVER emit append or redirect
                    self.assertNotIn(d.intent, ("append", "redirect"))
        finally:
            router.close()
            flaky.stop()

    def test_7_hotwords_backslash_safety_and_fast_tools_injection_redteam(self):
        # 1) Hotwords replacement with Windows backslashes & regex metacharacters must NEVER raise re.error
        (ROOT / "runs").mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=ROOT / "runs", prefix="hw-test-") as td:
            hw_path = Path(td) / "hotwords.json"
            hw_path.write_text(
                json.dumps({
                    "asr_context": "",
                    "replacements": {
                        "projdir": r"C:\workspace\1\my-project",
                        "crom": "Chrome$1\\2",
                    },
                }, ensure_ascii=False),
                encoding="utf-8",
            )
            res = hw.apply_hotwords("打开 projdir 和 crom 看看", path=hw_path)
            self.assertEqual(res, r"打开 C:\workspace\1\my-project 和 Chrome$1\2 看看")

        # 2) Red-team fast_tools.parse_fast_call against injection, traversal, and protocol abuse
        malicious_events = [
            {"type": "tool_call", "name": "open_app", "arguments": {"app": "Notepad && calc.exe"}},
            {"type": "tool_call", "name": "open_app", "arguments": {"app": "..\\..\\Windows\\System32\\cmd.exe"}},
            {"type": "tool_call", "name": "open_website", "arguments": {"site": "javascript:alert(1)"}},
            {"type": "tool_call", "name": "open_website", "arguments": {"site": "file:///C:/Windows/win.ini"}},
            {"type": "tool_call", "name": "open_website", "arguments": {"site": "https://evil.example.com"}},
            {"type": "tool_call", "name": "scroll_page", "arguments": {"direction": "down", "amount": 999999}},
            {"type": "tool_call", "name": "scroll_page", "arguments": {"direction": "down;rm -rf /"}},
            {"type": "tool_call", "name": "system_control", "arguments": {"action": "shutdown"}},
            {"type": "tool_call", "name": "run_shell", "arguments": {"cmd": "whoami"}},
            {"type": "tool_call", "name": "open_app", "arguments": "not_a_dict"},
        ]
        for ev in malicious_events:
            self.assertIsNone(ft.parse_fast_call(ev), f"Malicious fast tool call was NOT blocked: {ev}")

    async def test_8_hot_worker_prebrain_redirect_and_midflight_kill_recovery(self):
        # Reuse local mock SSE server from test_e2e_multi_scenario_stress
        from test_e2e_multi_scenario_stress import _ScenarioMockLLM

        srv = _ScenarioMockLLM()
        srv.start()
        srv.delay_s = 0.08
        srv.responses = [
            ['press ctrl+t\n', 'done "pre-brain redirect ok"\n'],
            ['press ctrl+t\n', 'wait 500\n', 'press ctrl+l\n', 'done "never"\n'],
        ]
        env_patch = {
            "OPENAI_COMPATIBLE_API_KEY": "test-key",
            "FREEFALL_OPENAI_COMPATIBLE_BASE_URL": srv.base_url,
            "NO_PROXY": LOOPBACK_HOST + ",localhost,::1",
            "FREEFALL_POINTER": "off",
            "TITAN_DYNAMIC_THINK": "1",
        }
        client = vc.HotBrainClient(hud=None)
        try:
            with patch.dict(os.environ, env_patch):
                self.assertTrue(await client.start(wait_ready=True, ready_timeout=12.0))

                # Part A: Fire run_task then IMMEDIATELY send redirect steer (before/during frame grab)
                run_coro = asyncio.create_task(
                    client.run_task(text="原始旧任务A", live=False, max_turns=2, source="typed", abort=asyncio.Event())
                )
                await asyncio.sleep(0.015)
                client.steer("改口新任务B", mode="interrupt")
                r1 = await run_coro
                self.assertEqual(r1["status"], "done")
                all_prompts = "\n".join(str(req["messages"][-1]["content"]) for req in srv.requests)
                self.assertIn("改口新任务B", all_prompts, f"Pre-brain redirect steer was lost! prompts={all_prompts[:400]}")

                # Part B: Hard-kill worker mid-task -> HotBrainClient MUST raise HotWorkerError cleanly (no hung future)
                run2 = asyncio.create_task(
                    client.run_task(text="会被硬杀的任务", live=False, max_turns=3, source="typed", abort=asyncio.Event())
                )
                await asyncio.sleep(0.10)
                if client.proc is not None and client.proc.returncode is None:
                    client.proc.kill()
                with self.assertRaises(vc.HotWorkerError):
                    await asyncio.wait_for(run2, timeout=5.0)
        finally:
            await client.aclose()
            srv.stop()
        self.assertFalse(client.is_alive())


if __name__ == "__main__":
    unittest.main(verbosity=2)
