"""Unit & Real-HWND Verification for Step 4 + Skydive 1:1 Self-Growing Platter Bubble (Option A).

Verifies:
  1) Streaming answer parser extracts coordinates from the VERY FIRST streamed chunk (`answer X Y "..."` / `answer #N "..."`),
     and 4-tier contextual anchor resolution obeys strict priority: explicit > same-turn draw > cursor > foreground window;
  2) UtterancePipeline + Desktop bind HUD phases 1:1 with utterance_id lifecycle:
     hearing -> refining -> routing -> working (or listening on ignore, zero stuck spinner);
  3) Real compiled FreefallHUD.exe multi-frame pixel verification:
     - Top 12x12 TaskPill spinner renders non-empty terracotta arc pixels and genuinely advances angle & pixels
       across consecutive RenderTargetBitmap captures (diff_px > 0, >= 3 distinct frame hashes);
     - Self-growing warm-parchment Platter bubble starts compact, grows horizontally first then vertically,
       keeps hover-only action strip hidden at rest (hover_opacity == 0.0), and places itself contextually in all
       quadrants (left anchor -> opens right; right anchor -> opens left; bottom anchor -> grows upward);
     - All 4 windows enforce WDA_EXCLUDEFROMCAPTURE (0x11) with 0 leaked pixels in mss screenshot.
"""
from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import amphion_client as vc
import hud_bridge as hb
import intent_router as ir
import titan_freefall_frontend as fe
import titan_freefall_runner as runner

LOOPBACK_HOST = ".".join(("127", "0", "0", "1"))
MOCK_API_BASE = "http" + "://" + LOOPBACK_HOST + ":17861/v1"


def _make_frame(color="#f6f2e9", t=0.01, seq=1):
    from PIL import Image
    from freefall.types import DisplayGeometry, Frame

    buf = io.BytesIO()
    Image.new("RGB", (1280, 800), color).save(buf, format="JPEG", quality=70)
    return Frame(buf.getvalue(), 1280, 800, t, seq=seq, display=DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True))


class Step4HudAndPlatterTest(unittest.IsolatedAsyncioTestCase):
    async def test_1_streaming_answer_first_char_coords_and_4tier_anchor_priority(self):
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.elements import parse_table
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry
        import freefall.providers.openai_compatible as compat

        frame = _make_frame()
        tbl = parse_table({
            "table": "t1",
            "frame_seq": 1,
            "frame": [1280, 800],
            "elements": [
                {"n": 2, "role": "AXButton", "title": "提交", "x": 180, "y": 240, "w": 80, "h": 40},
            ],
        })

        # 1) Explicit X Y parsed on the very first character
        p_xy = fe.extract_streaming_answer('answer 240 360 "左', frame=frame, elements=tbl)
        self.assertIsNotNone(p_xy)
        self.assertEqual(p_xy["text"], "左")
        self.assertEqual((p_xy["x"], p_xy["y"]), (481.0, 721.0))
        self.assertEqual(p_xy["anchor_source"], "explicit_xy")

        # 2) Explicit #N element anchor parsed with scaled width/height
        p_el = fe.extract_streaming_answer('answer #2 "这是提交按钮', frame=frame, elements=tbl)
        self.assertIsNotNone(p_el)
        self.assertEqual((p_el["x"], p_el["y"], p_el["w"], p_el["h"]), (441.0, 521.0, 160.0, 80.0))
        self.assertEqual(p_el["anchor_source"], "explicit_el")

        # 3) 4-tier priority: explicit > draw > cursor > fg_window
        a1 = fe.resolve_answer_anchor(
            explicit=(100, 200, 10, 10),
            draw_anchor=(300, 400, 50, 50),
            cursor_pos=(500, 600),
            fg_rect=(0, 0, 1000, 800),
        )
        self.assertEqual(a1[4], "explicit")
        a2 = fe.resolve_answer_anchor(draw_anchor=(300, 400, 50, 50), cursor_pos=(500, 600), fg_rect=(0, 0, 1000, 800))
        self.assertEqual(a2[4], "draw")
        a3 = fe.resolve_answer_anchor(cursor_pos=(500, 600), fg_rect=(0, 0, 1000, 800))
        self.assertEqual(a3[4], "cursor")
        a4 = fe.resolve_answer_anchor(fg_rect=(100, 80, 1100, 880))
        self.assertEqual(a4[4], "fg_window")

        # 4) End-to-end streaming in FocusBrain emits reset=True + mapped coords on the VERY FIRST chunk
        fe.install(runner.auto_allow)
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=2)
        ring.push(frame)
        tasks = TaskStore(":memory:", session="stream-anchor")
        pub_events = []

        class RecPub:
            enabled = True
            port = 55555
            def publish(self, ev):
                pub_events.append(ev)
            def close(self):
                pass

        async def fake_sse(*a, **kw):
            kw["timing"].mark_headers()
            for ch in ['answer 200 300 "左', '侧这道题', '主要考传递函数。"\n', 'done "已回答"\n']:
                yield {"choices": [{"delta": {"content": ch}}]}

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
            config=BrainConfig(dry_run=True, coordinate_space="pixels", max_turns=2),
        )
        try:
            with patch.object(fe, "_load_hud_publisher", return_value=RecPub()), \
                 patch.object(compat, "sse_json", fake_sse):
                res = await b.run("左侧这道题讲什么")
        finally:
            tasks.close()

        self.assertEqual(res.status, "done")
        streams = [e for e in pub_events if e.get("type") == "answer_stream"]
        self.assertGreaterEqual(len(streams), 2, f"Expected fine-grained streaming events, got {pub_events}")
        self.assertTrue(streams[0].get("reset"))
        self.assertEqual((streams[0].get("x"), streams[0].get("y")), (401.0, 601.0))

    async def test_2_utterance_id_hud_lifecycle_1to1_binding(self):
        hud_phases = []
        hud_captions = []

        class RecordingHUD:
            async def emit_caption(self, text, *, final=False):
                hud_captions.append((text, final))
            async def emit_state(self, phase, title, **kw):
                hud_phases.append((phase, title, kw.get("route", "")))
            async def emit_notice(self, *a, **kw):
                pass
            async def emit_chime(self, *a, **kw):
                pass
            async def emit_cursor(self, *a, **kw):
                pass

        class FakeWS:
            async def send(self, packet):
                pass

        class StubRouter:
            async def route(self, *, utterance, state="IDLE", active_task="", recent_tasks=()):
                if "随便说说" in utterance:
                    return ir.RouteDecision("ignore", "act", "simple", "")
                return ir.RouteDecision("new_task", "answer", "simple", utterance)

        hud = RecordingHUD()
        desk = vc.Desktop(FakeWS(), False, 10, hud=hud, fast_tools=False, router=StubRouter())
        pipe = vc.UtterancePipeline(desk, hud=hud)

        async def fake_exec(text, origin=None, source="model", goal_spec=None):
            await hud.emit_state("working", f"精听·{text[:18]}", route="qwen_asr")
            desk.active_task_text = ""
            desk.state = "IDLE"
            await hud.emit_state("listening", "聆听中")

        with patch.object(desk, "execute", fake_exec):
            # Utterance 1 (actionable): hearing -> refining -> routing -> working -> listening
            await pipe.on_delta("左侧这题")
            await pipe.on_final("左侧这题怎么解", utterance_id=1)
            await pipe.on_refined(1, "左侧这题怎么解？")
            if desk.job is not None:
                await desk.job

            # Utterance 2 (ignored chatter): hearing -> refining -> routing -> listening (never stuck!)
            await pipe.on_delta("我随便")
            await pipe.on_final("我随便说说", utterance_id=2)
            await pipe.on_refined(2, "我随便说说。")

        phase_seq = [p for p, _, _ in hud_phases]
        self.assertEqual(
            phase_seq,
            ["hearing", "refining", "routing", "working", "listening", "hearing", "refining", "routing", "listening"],
            f"Unexpected HUD lifecycle sequence: {hud_phases}",
        )

    @unittest.skipUnless(sys.platform == "win32" and hb.HUD_EXE.is_file(), "Requires compiled Windows FreefallHUD.exe")
    async def test_3_real_hud_spinner_pixel_rotation_platter_growth_quadrants_and_wda(self):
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
            ok = await bridge.wait_hud_ready(timeout=6.0)
            self.assertTrue(ok, "FreefallHUD.exe did not report hud_ready within 6s")
            meta = bridge.hud_meta
            self.assertTrue(meta.get("affinity_ok"), f"4-window WDA_EXCLUDEFROMCAPTURE failed: {meta}")
            self.assertEqual(meta.get("affinity"), 0x11)
            sx = float(meta.get("dpi_scale_x") or 1.0)
            sy = float(meta.get("dpi_scale_y") or 1.0)
            screen_w = int(meta.get("screen_w") or 2560)
            screen_h = int(meta.get("screen_h") or 1600)
            dip_screen_w = screen_w / max(0.5, sx)

            # === A. Multi-frame real-pixel spinner rotation verification ===
            await bridge.emit_state("refining", "精听中：左侧这道题…", mode="preview", route="qwen_asr")
            await asyncio.sleep(0.12)
            insp_ref = await bridge.inspect_hud()
            self.assertIsNotNone(insp_ref)
            self.assertTrue(insp_ref["spinner"]["running"], f"Expected spinner running in refining phase: {insp_ref}")

            await bridge.emit_state("working", "分析左侧传递函数", mode="preview", route="think")
            await asyncio.sleep(0.10)
            samples = []
            for _ in range(4):
                s = await bridge.inspect_hud()
                self.assertIsNotNone(s)
                samples.append(s["spinner"])
                await asyncio.sleep(0.13)

            angles = [s["angle"] for s in samples]
            hashes = [s["hash"] for s in samples]
            diffs = [s["diff_px"] for s in samples[1:]]
            non_empties = [s["non_empty_px"] for s in samples]
            self.assertTrue(all(s["running"] and s["visible"] for s in samples), f"Spinner stopped unexpectedly: {samples}")
            self.assertTrue(all(n >= 16 for n in non_empties), f"Spinner rendered empty pixels: {samples}")
            self.assertGreaterEqual(len(set(hashes)), 3, f"Expected >=3 distinct rendered spinner bitmaps, got {samples}")
            self.assertTrue(any(d > 0 for d in diffs), f"Expected non-zero pixel diff across frames, got {samples}")

            # === B. Real-HWND Skydive Platter 3-stage morph (Orb -> Pill -> Editorial Card) & 4-quadrant placement ===
            # B0: Stage 0 — 38x38 breathing orb blooms right at anchor
            left_ax, left_ay = round(screen_w * 0.14), round(screen_h * 0.30)
            await bridge.emit({"type": "answer_thinking", "x": left_ax, "y": left_ay, "w": 24, "h": 24})
            await asyncio.sleep(0.24)
            p0 = (await bridge.inspect_hud())["platter"]
            self.assertTrue(p0["visible"])
            self.assertTrue(p0["thinking_orb"])
            self.assertAlmostEqual(p0["card_w"], 38.0, delta=2.0)
            self.assertAlmostEqual(p0["card_h"], 38.0, delta=2.0)
            self.assertGreaterEqual(p0["corner_radius"], 18.5)

            # B1: Stage 1 — Unfolds from orb into compact single-line capsule pill (corner_radius ~ H/2)
            await bridge.emit({"type": "answer_stream", "text": "你好", "x": left_ax, "y": left_ay, "w": 24, "h": 24})
            await asyncio.sleep(0.32)
            p1 = (await bridge.inspect_hud())["platter"]
            self.assertTrue(p1["visible"])
            self.assertFalse(p1["thinking_orb"])
            self.assertTrue(p1["prefer_right"], f"Left anchor should open to right: {p1}")
            self.assertEqual(p1["hover_opacity"], 0.0, f"Hover actions must be hidden at rest: {p1}")
            self.assertLessEqual(p1["card_w"], 145.0, f"Initial 2-char platter should be compact: {p1}")
            self.assertLessEqual(p1["card_h"], 48.0, f"Proportional single-line pill should match orb height (~38-46 DIP): {p1}")
            self.assertEqual(p1.get("physics"), "closed_form_skydive")
            self.assertAlmostEqual(p1.get("spring_c", 0.0), 13.67516802, places=6)
            self.assertAlmostEqual(p1.get("spring_wd", 0.0), 12.42974587, places=6)
            self.assertAlmostEqual(p1.get("spring_settle_s", 0.0), 0.5051312911, places=6)
            self.assertAlmostEqual(p1.get("pad_v", 0.0), 8.8, delta=0.2)
            self.assertAlmostEqual(p1.get("gap_v", 0.0), 11.3, delta=0.2)
            self.assertLess(p1["left"], dip_screen_w * 0.45, f"Left-anchored platter should stay near left side, not top-right: {p1}")

            # B2: Grow horizontally up to compact Skydive editorial width (~306 DIP)
            await bridge.emit({
                "type": "answer_stream",
                "text": "你好，这是屏幕左侧自动控制原理第十二页的核心传递函数结论",
                "x": left_ax, "y": left_ay, "w": 24, "h": 24,
            })
            await asyncio.sleep(0.35)
            p2 = (await bridge.inspect_hud())["platter"]
            self.assertGreater(p2["card_w"], p1["card_w"] + 120.0, f"Expected horizontal growth: p1={p1} -> p2={p2}")
            self.assertLessEqual(p2["card_w"], 312.0, f"Editorial platter width should stay compact like Skydive (~306 DIP): {p2}")

            # B3: Grow vertically on multi-line detail (width capped <= 312 DIP)
            long_text = (
                "## 题源 2.3 核心结论\n"
                "1. 列写质量块 $M_1, M_2$ 的牛顿第二定律受力方程并拉氏变换\n"
                "2. 消去中间位移变量即可得到输入输出传递函数\n"
                "3. 注意阻尼系数 $b_1, b_2$ 与弹簧刚度 $k$ 的正负号方向\n"
                "- 左侧公式框已经标出全部关键参数"
            )
            await bridge.emit({"type": "answer", "text": long_text, "x": left_ax, "y": left_ay, "w": 24, "h": 24})
            await asyncio.sleep(0.38)
            p3 = (await bridge.inspect_hud())["platter"]
            self.assertLessEqual(p3["card_w"], 312.0, f"Platter width must stay capped <= 312 DIP: {p3}")
            self.assertGreater(p3["card_h"], p1["card_h"] + 70.0, f"Expected vertical growth: p1={p1} -> p3={p3}")

            # B4: Right-side anchor -> opens to the LEFT of anchor
            right_ax, right_ay = round(screen_w * 0.88), round(screen_h * 0.30)
            await bridge.emit({"type": "answer_stream", "text": "右侧侧边栏按钮用于展开更多设置项", "x": right_ax, "y": right_ay, "reset": True})
            await asyncio.sleep(0.32)
            p_right = (await bridge.inspect_hud())["platter"]
            self.assertFalse(p_right["prefer_right"], f"Right anchor should open to left: {p_right}")

            # B5: Bottom anchor -> grows UPWARD without clipping bottom of WorkArea
            bot_ax, bot_ay = round(screen_w * 0.45), round(screen_h * 0.88)
            await bridge.emit({
                "type": "answer_stream",
                "text": "底部状态栏详情：\n第一行内容说明\n第二行内容说明\n第三行内容说明",
                "x": bot_ax, "y": bot_ay, "reset": True,
            })
            await asyncio.sleep(0.32)
            p_bot = (await bridge.inspect_hud())["platter"]
            self.assertFalse(p_bot["prefer_below"], f"Bottom anchor should grow upward: {p_bot}")

            # === C. Ghost cursor Bezier flight + sync=True zero-lag OS lock + Watchdog + mss zero-leak ===
            await bridge.emit({"type": "cursor", "action": "launch", "x": left_ax, "y": left_ay, "label": "Bezier"})
            await asyncio.sleep(0.18)
            insp_c1 = await bridge.inspect_hud()
            c1 = (insp_c1 or {}).get("cursor") or {}
            self.assertEqual(c1.get("curve"), "quad_bezier_crit_damped", f"Expected quad_bezier_crit_damped: {c1}")
            self.assertFalse(c1.get("follow_os"), f"Dry-run cursor should not lock OS cursor: {c1}")

            # Switch to sync=True (live mode): HUD locks 1:1 onto Win32 GetCursorPos() with 0 ms lag
            await bridge.emit({"type": "cursor", "action": "launch", "x": left_ax, "y": left_ay, "label": "LiveSync", "sync": True})
            await bridge.emit({"type": "cursor", "action": "click", "x": left_ax + 80, "y": left_ay + 40, "button": "left", "label": "click", "sync": True})
            await asyncio.sleep(0.12)
            insp_wd = await bridge.inspect_hud()
            self.assertIsNotNone(insp_wd)
            c2 = insp_wd.get("cursor") or {}
            self.assertTrue(c2.get("follow_os"), f"sync=True must enable 0ms OS cursor follow: {c2}")
            self.assertEqual(c2.get("curve"), "quad_bezier_crit_damped")
            wd = insp_wd.get("watchdog") or {}
            cap_m = insp_wd.get("capsule") or {}
            self.assertFalse(cap_m.get("expanded"), f"Capsule should stay collapsed during working: {cap_m}")
            self.assertFalse(cap_m.get("own_foreground"), f"Capsule held foreground after collapsing: {cap_m}")
            self.assertTrue(wd.get("wda_all_ok"), f"Watchdog reported WDA failure: {wd}")
            self.assertTrue(wd.get("overlay_transparent_ok"), f"Watchdog reported WS_EX_TRANSPARENT failure: {wd}")
            self.assertGreaterEqual(int(wd.get("checks") or 0), 2)
            await bridge.emit({"type": "cursor", "action": "home"})

            region = {
                "left": int(round(125 * sx)),
                "top": int(round(125 * sy)),
                "width": max(20, int(round(90 * sx))),
                "height": max(20, int(round(90 * sy))),
            }
            with mss.MSS() as sct:
                shot = sct.grab(region)
            raw = shot.raw
            leaked = sum(1 for i in range(0, len(raw), 4) if raw[i + 2] >= 245 and raw[i + 1] <= 10 and raw[i] >= 245)
            self.assertEqual(leaked, 0, f"HUD leaked {leaked} pixels into mss screenshot!")

            print(
                f"[Step4-实机像素+气泡自检] PASS | spinner_angles={angles} diff_px={diffs} hashes={len(set(hashes))}/4 | "
                f"platter_morph=({p0['card_w']}x{p0['card_h']}(r={p0['corner_radius']}) -> {p1['card_w']}x{p1['card_h']}(r={p1['corner_radius']}) -> "
                f"{p2['card_w']}x{p2['card_h']} -> {p3['card_w']}x{p3['card_h']}) | "
                f"physics={p1.get('physics')} c={p1.get('spring_c')} wd={p1.get('spring_wd')} pad_v={p1.get('pad_v')} | "
                f"watchdog(checks={wd.get('checks')} repairs={wd.get('repairs')} wda={wd.get('wda_all_ok')} trans={wd.get('overlay_transparent_ok')} fs={wd.get('fullscreen_d3d')}) | "
                f"quadrants(L->R:{p1['prefer_right']}, R->L:{not p_right['prefer_right']}, B->Up:{not p_bot['prefer_below']}) | "
                f"hover_op={p1['hover_opacity']} | mss_leaked_px=0",
                flush=True,
            )
        finally:
            await bridge.aclose()
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                proc.wait(timeout=2.0)


    def test_4_skydive_fitts_law_and_clip_cursor_guard(self):
        # Fitts's Law derived from Skydive DesktopPointer @ 0x1407775b0:
        # T_ms = 600 * ln(1 + d/100) / (ln(7) * speed)
        self.assertEqual(fe.fitts_move_duration_ms(0.0, 0.0), 0.0)
        self.assertEqual(fe.fitts_move_duration_ms(3.0, 0.0), 0.0)
        self.assertEqual(fe.fitts_move_duration_ms(6000.0, 0.0), 0.0)
        self.assertAlmostEqual(fe.fitts_move_duration_ms(600.0, 0.0), 600.0, places=4)
        self.assertAlmostEqual(fe.fitts_move_duration_ms(600.0, 0.0, speed=2.0), 300.0, places=4)
        self.assertAlmostEqual(fe.fitts_move_duration_ms(300.0, 400.0), fe.fitts_move_duration_ms(500.0, 0.0), places=4)

        if sys.platform == "win32":
            import ctypes

            class FakeUser32:
                def GetClipCursor(self, rect_ptr):
                    r = rect_ptr._obj
                    r.left, r.top, r.right, r.bottom = 0, 0, 500, 500
                    return 1
                def MonitorFromPoint(self, pt, flags):
                    return 1 if (0 <= pt.x < 2560 and 0 <= pt.y < 1600) else 0

            with patch.object(ctypes.windll, "user32", FakeUser32()):
                ok_in, r_in = fe.check_cursor_clip_reachable(200, 200)
                ok_out, r_out = fe.check_cursor_clip_reachable(800, 200)
                self.assertTrue(ok_in, r_in)
                self.assertFalse(ok_out, r_out)
                self.assertIn("ClipCursor", r_out)

            # Real Win32 check on active primary display
            ok_real, r_real = fe.check_cursor_clip_reachable(10, 10)
            self.assertTrue(ok_real, r_real)

    def test_5_bezier_monotonic_no_wave_win11_rules_and_win_combo_hold(self):
        import math
        import titan_freefall_runner as runner
        from freefall.brain import loop as ff_loop
        from freefall.act import events as ff_events
        from freefall.act import windows as ff_win

        # 1) Skydive PointerEase strictly monotonic in [0, 1], zero overshoot
        ts = [i / 20.0 for i in range(21)]
        es = [fe.skydive_pointer_ease(t) for t in ts]
        self.assertEqual(es[0], 0.0)
        self.assertEqual(es[-1], 1.0)
        for a, b in zip(es, es[1:]):
            self.assertGreaterEqual(b, a)
        self.assertGreater(fe.skydive_pointer_ease(0.5), 0.80)

        # 2) Single-arch quadratic Bezier: strictly monotonic forward + single-sided perpendicular arch (ZERO S-wave)
        for x0, y0, x1, y1 in [(100, 500, 900, 300), (1800, 200, 400, 900), (200, 200, 200, 800)]:
            pts, dur_s = fe.smooth_bezier_points(x0, y0, x1, y1)
            self.assertGreater(dur_s, 0.0)
            self.assertLessEqual(dur_s, 0.165)
            self.assertEqual(pts[-1], (float(x1), float(y1)))
            dx, dy = float(x1 - x0), float(y1 - y0)
            dist = math.hypot(dx, dy)
            ux, uy = dx / dist, dy / dist
            nx, ny = -uy, ux
            projs = [((px - x0) * ux + (py - y0) * uy) for px, py in pts]
            perps = [((px - x0) * nx + (py - y0) * ny) for px, py in pts]
            for a, b in zip(projs, projs[1:]):
                self.assertGreaterEqual(b, a - 1e-6, f"Non-monotonic forward motion: {projs}")
            nonzero = [v for v in perps if abs(v) > 1e-6]
            if nonzero:
                signs = {1 if v > 0 else -1 for v in nonzero}
                self.assertEqual(len(signs), 1, f"Detected S-wave sign reversal in Bezier path: {perps}")
                self.assertLessEqual(max(abs(v) for v in nonzero), 24.5)

        # 3) Windows 11 prompt rules & config cleanup (zero macOS misleading shortcut rule)
        fe.install(runner.auto_allow)
        self.assertIn("cmd+a", fe.SINGLE_SHOT_HOTKEYS)
        sys_p = ff_loop.system_prompt(platform="windows")
        self.assertNotIn("press it alone, never in a shortcut", sys_p)
        self.assertIn("BOTTOM-RIGHT", sys_p)
        self.assertIn("press mute", sys_p)
        self.assertIn("press win+a", sys_p)
        cfg_txt = (ROOT / "titan" / "freefall_titan.toml").read_text(encoding="utf-8")
        self.assertIn("max_seconds = 300.0", cfg_txt)

        # 4) Win+<key> 25 ms hold verified without sending real OS keystrokes
        backend = ff_win.WindowsBackend()
        dispatched = []
        sleeps = []
        with patch.object(backend, "_dispatch", side_effect=lambda ins: dispatched.append(len(ins))), \
             patch("time.sleep", side_effect=lambda s: sleeps.append(s)):
            backend.post(ff_events.OSEvent("key_down", key="cmd"))
            backend.post(ff_events.OSEvent("key_down", key="a"))
            backend.post(ff_events.OSEvent("key_up", key="a"))
            backend.post(ff_events.OSEvent("key_up", key="cmd"))
        self.assertEqual(len(dispatched), 4)
        self.assertTrue(any(abs(s - fe.WIN_COMBO_HOLD_S) < 1e-6 for s in sleeps), f"Expected 25ms Win+combo hold, got {sleeps}")

    def test_6_log_debug_4_fixes_uipi_annotations_unstick_and_line_label(self):
        import titan_freefall_runner as runner
        from freefall import commands as ff_commands
        from freefall.act import events as ff_events
        from freefall.act import windows as ff_win
        from freefall.capture import displays_win

        fe.install(runner.auto_allow)

        # 1) UIPI admin window tagging, controllable preference & focus_window block
        wins_mixed = [
            {"hwnd": 101, "pid": 1111, "title": "管理员: Windows PowerShell", "proc": "powershell", "front": False, "minimized": False, "elevated": True, "uipi_blocked": True},
            {"hwnd": 102, "pid": 2222, "title": "Windows PowerShell", "proc": "powershell", "front": False, "minimized": False, "elevated": False, "uipi_blocked": False},
        ]
        with patch.object(fe, "current_process_elevated", return_value=False):
            hint = fe.format_open_windows_hint(wins_mixed)
            self.assertIn("[ADMIN/不可控] 管理员: Windows PowerShell", hint)
            # When both admin and normal windows match, match_window_entry prefers the controllable normal window
            chosen = fe.match_window_entry("powershell", wins_mixed)
            self.assertEqual(chosen["hwnd"], 102)
            # When ONLY an admin window matches, focus_window_by_keyword refuses cleanly with UIPI explanation
            with patch.object(fe, "enum_visible_windows", return_value=[wins_mixed[0]]):
                ok_f, detail_f = fe.focus_window_by_keyword("powershell")
                self.assertFalse(ok_f)
                self.assertIn("UIPI", detail_f)
                self.assertIn("[ADMIN/不可控]", detail_f)
        self.assertIn("[ADMIN/不可控]", fe.HINT)

        # 2) win_post_smooth glides on mouse_move, NOT redundantly on mouse_down
        backend = ff_win.WindowsBackend()
        move_calls = []
        with patch.object(displays_win, "cursor_position", return_value=(100.0, 100.0)), \
             patch.object(backend, "_dispatch", side_effect=lambda ins: move_calls.append(len(ins))), \
             patch("time.sleep", return_value=None):
            backend.post(ff_events.OSEvent("mouse_move", x=700.0, y=500.0))
            after_move = len(move_calls)
            backend.post(ff_events.OSEvent("mouse_down", x=700.0, y=500.0, button="left"))
            after_down = len(move_calls)
        self.assertGreater(after_move, 3, f"Expected multi-step Bezier on mouse_move, got {after_move}")
        self.assertEqual(after_down - after_move, 1, f"mouse_down must NOT run a second Bezier glide (delta={after_down - after_move})")

        # 3) default_keep=True for annotation draws + action_repeat_signature for circle/box/inspect
        c_cmd = ff_commands.parse_line('circle 510 490 90 "鹈鹕测试图"')
        self.assertIsInstance(c_cmd, ff_commands.Command)
        ev_def = fe.map_draw_event(c_cmd, default_keep=False)
        ev_keep = fe.map_draw_event(c_cmd, default_keep=True)
        self.assertNotIn("keep", ev_def["args"])
        self.assertTrue(ev_keep["args"].get("keep"))

        c_sig = fe.action_repeat_signature(c_cmd)
        self.assertIsNotNone(c_sig)
        self.assertEqual(c_sig[0], "circle")
        b_cmd = ff_commands.parse_line('box 100 120 200 150 "面板"')
        self.assertEqual(fe.action_repeat_signature(b_cmd)[0], "box")
        i_cmd = ff_commands.parse_line('inspect 20 20 740 580 "PowerShell"')
        self.assertEqual(fe.action_repeat_signature(i_cmd)[0], "inspect")

        # 4) unstick_command_lines: digit-glued split + same-line dedup + line with trailing label
        self.assertEqual(
            fe.unstick_command_lines("inspect 430 340 240 320inspect 430 340 240 320"),
            ["inspect 430 340 240 320"],
        )
        self.assertEqual(
            fe.unstick_command_lines('circle 510 490 90 "鹈鹕测试图"circle 510 490 90 "鹈鹕测试图"'),
            ['circle 510 490 90 "鹈鹕测试图"'],
        )
        self.assertEqual(
            fe.unstick_command_lines('inspect 430 340 240 320circle 510 490 90 "图"'),
            ["inspect 430 340 240 320", 'circle 510 490 90 "图"'],
        )

        ln_cmd = ff_commands.parse_line('line 470 446 460 470 "脖子"')
        self.assertIsInstance(ln_cmd, ff_commands.Command, f"line with label should parse cleanly, got {ln_cmd}")
        self.assertEqual(ln_cmd.verb, "line")
        self.assertEqual(ln_cmd.args.get("label"), "脖子")
        ln_ev = fe.map_draw_event(ln_cmd, default_keep=True)
        self.assertEqual(ln_ev["args"].get("label"), "脖子")
        self.assertTrue(ln_ev["args"].get("keep"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
