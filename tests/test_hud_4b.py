"""Unit & real-HWND tests for Module 4B: all 16 draw.py verbs, coordinate mapping, AnswerCardWindow, and mss invisibility."""
import asyncio
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import hud_bridge as hb
import titan_freefall_frontend as fe


class Hud4BTest(unittest.IsolatedAsyncioTestCase):
    def test_map_draw_event_covers_all_16_verbs_and_scales_to_2560x1600(self):
        from freefall.commands import Command, parse_line
        from freefall.types import DisplayGeometry, Frame

        frame = Frame(b"", 1280, 800, 0.1, display=DisplayGeometry(1, 0.0, 0.0, 2560.0, 1600.0, 1.0, True))
        lines = [
            'box 100 100 200 120 "按钮" @b1 color=orange width=4 keep',
            'highlight 50 50 100 80 "高亮"',
            'circle 640 400 50 "中心" color=red @c1',
            'ellipse 300 200 160 90 "椭圆" color=blue',
            'line 10 20 300 220 color=green width=3',
            'arrow 100 100 400 300 "看这里" color=red @a1',
            'arrow 100 100 400 300 straight',
            'stroke 10 10 50 40 90 20 color=purple width=5',
            'pen 200 200 20 10 30 -15 color=black width=3 speed=fast',
            'marker 150 300 120 0 80 10 color=yellow width=16',
            'step 1 640 400 "第一步" color=blue @s1',
            'label 300 150 "标签说明" color=teal',
            'card 400 250 "第一行\\n第二行" color=indigo',
            'text 500 120 "醒目标题" color=red',
            'erase @b1',
            'erase 100 100 200 120',
            'clear',
            'answer 600 300 "## 标题\\n1. 第一项\\n- **加粗** 和 `code`\\n```\\nclick 640 400\\n```" keep',
        ]
        seen_verbs = set()
        for raw in lines:
            cmd = parse_line(raw, width=1280, height=800)
            self.assertIsInstance(cmd, Command, f"parse_line failed for {raw!r}: {cmd}")
            ev = fe.map_draw_event(cmd, frame)
            self.assertIsNotNone(ev, f"map_draw_event returned None for {raw!r}")
            if ev["type"] == "answer":
                seen_verbs.add("answer")
                self.assertEqual(ev["x"], 1201.0)
                self.assertEqual(ev["y"], 601.0)
                self.assertIn("## 标题", ev["text"])
                self.assertTrue(ev.get("keep"))
            else:
                self.assertEqual(ev["type"], "draw")
                v = ev["verb"]
                seen_verbs.add(v)
                a = ev["args"]
                if v == "box":
                    self.assertEqual((a["x"], a["y"], a["w"], a["h"]), (200.0, 200.0, 400.0, 240.0))
                    self.assertEqual(a["id"], "b1")
                    self.assertTrue(a["keep"])
                elif v == "circle":
                    self.assertEqual((a["x"], a["y"], a["r"]), (1281.0, 801.0, 100.0))
                elif v in ("pen", "marker"):
                    self.assertGreaterEqual(len(a["pts"]), 3)
                    # Verify cumulative scaling on pen: (200,200) -> (220,210) -> (250,195)
                    if v == "pen":
                        self.assertEqual(a["pts"][0], [401.0, 401.0])
                        self.assertEqual(a["pts"][2], [501.0, 391.0])

        expected = {
            "box", "highlight", "circle", "ellipse", "line", "arrow",
            "stroke", "pen", "marker", "step", "label", "card", "text",
            "erase", "clear", "answer",
        }
        self.assertEqual(seen_verbs, expected)

        # Also verify element-anchored draw verb (el_box)
        el_cmd = Command("el_box", {"el": 3, "element": {"x": 100, "y": 200, "w": 80, "h": 40}, "label": "确认"}, "box #3", 0)
        el_ev = fe.map_draw_event(el_cmd, frame)
        self.assertEqual(el_ev["type"], "draw")
        self.assertEqual(el_ev["verb"], "box")
        self.assertEqual((el_ev["args"]["x"], el_ev["args"]["y"], el_ev["args"]["w"], el_ev["args"]["h"]), (200.0, 400.0, 160.0, 80.0))

    @unittest.skipUnless(sys.platform == "win32" and hb.HUD_EXE.is_file(), "Requires compiled Windows FreefallHUD.exe")
    async def test_real_hud_4b_draw_all_shapes_and_answer_card_invisibility(self):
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
            self.assertTrue(meta.get("answer_affinity_ok"), f"AnswerCardWindow affinity failed: {meta}")
            self.assertEqual(meta.get("affinity"), 0x11)

            # Blast all 16 draw verbs + Markdown AnswerCard to the live HUD process
            events = [
                {"type": "draw", "verb": "box", "args": {"x": 300, "y": 250, "w": 360, "h": 180, "label": "框选", "color": "orange", "id": "b1", "keep": True}},
                {"type": "draw", "verb": "highlight", "args": {"x": 700, "y": 250, "w": 240, "h": 120, "color": "yellow", "id": "h1"}},
                {"type": "draw", "verb": "circle", "args": {"x": 1280, "y": 800, "r": 120, "label": "圆圈", "color": "red", "id": "c1", "keep": True}},
                {"type": "draw", "verb": "ellipse", "args": {"x": 960, "y": 500, "w": 220, "h": 110, "color": "blue", "id": "e1"}},
                {"type": "draw", "verb": "line", "args": {"x1": 200, "y1": 200, "x2": 500, "y2": 400, "color": "green", "width": 3}},
                {"type": "draw", "verb": "arrow", "args": {"x1": 900, "y1": 650, "x2": 1200, "y2": 760, "label": "弯箭头", "color": "red", "id": "a1"}},
                {"type": "draw", "verb": "arrow", "args": {"x1": 900, "y1": 850, "x2": 1200, "y2": 850, "straight": True, "color": "teal"}},
                {"type": "draw", "verb": "stroke", "args": {"pts": [[300, 700], [420, 740], [540, 690], [660, 750]], "color": "purple", "width": 4}},
                {"type": "draw", "verb": "pen", "args": {"pts": [[320, 820], [380, 840], [440, 810]], "color": "black", "width": 3}},
                {"type": "draw", "verb": "marker", "args": {"pts": [[320, 900], [620, 900]], "color": "yellow", "width": 18}},
                {"type": "draw", "verb": "step", "args": {"n": 1, "x": 880, "y": 640, "label": "第一步", "color": "blue", "id": "s1", "keep": True}},
                {"type": "draw", "verb": "label", "args": {"x": 500, "y": 500, "text": "短标签", "color": "mint"}},
                {"type": "draw", "verb": "card", "args": {"x": 520, "y": 560, "text": "说明卡片\n支持换行", "color": "indigo"}},
                {"type": "draw", "verb": "text", "args": {"x": 600, "y": 200, "text": "光晕标题", "color": "#c96442"}},
                {
                    "type": "answer",
                    "title": "模块 4B 自检回答",
                    "x": 1400,
                    "y": 400,
                    "text": "## 检测摘要\n1. 已渲染 **16 种标注**\n- 支持 `Cascadia Code` 行内代码\n> 暖羊皮纸卡片同样启用截屏隐身\n```\ncircle 640 400 60\n```",
                },
            ]
            for ev in events:
                await bridge.emit(ev)
            await asyncio.sleep(0.35)

            # Verify mss sees ZERO magenta selftest probe pixels while all 4 windows & 15 drawings are visible
            scale_x = float(meta.get("dpi_scale_x") or 1.0)
            scale_y = float(meta.get("dpi_scale_y") or 1.0)
            region = {
                "left": int(round(125 * scale_x)),
                "top": int(round(125 * scale_y)),
                "width": max(20, int(round(90 * scale_x))),
                "height": max(20, int(round(90 * scale_y))),
            }
            with mss.MSS() as sct:
                shot = sct.grab(region)
            raw = shot.raw
            leaked = sum(1 for i in range(0, len(raw), 4) if raw[i + 2] >= 245 and raw[i + 1] <= 10 and raw[i] >= 245)
            self.assertEqual(leaked, 0, f"HUD 4B overlay leaked {leaked} pixels into mss screenshot!")

            # Exercise erase by @id, erase by rect, and clear
            await bridge.emit({"type": "draw", "verb": "erase", "args": {"id": "b1"}})
            await bridge.emit({"type": "draw", "verb": "erase", "args": {"x": 1200, "y": 720, "w": 160, "h": 160}})
            await bridge.emit({"type": "draw", "verb": "clear", "args": {}})
            await asyncio.sleep(0.15)
            print(
                f"[HUD-4B自检] 4_WINDOWS_WDA_OK | answer_affinity=True | 16_verbs_dispatched=OK | mss_leaked_px=0",
                flush=True,
            )
        finally:
            await bridge.aclose()
            try:
                rc = proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                rc = proc.wait(timeout=2.0)
            self.assertEqual(rc, 0, f"FreefallHUD.exe exited abnormally with rc={rc}")

    def test_root_windowless_launcher_exists_and_uses_pythonw(self):
        bat = ROOT / "启动Freefall_Skydive语音.bat"
        self.assertTrue(bat.is_file(), "Root windowless launcher .bat missing")
        txt = bat.read_text(encoding="ascii")
        self.assertIn("pythonw.exe", txt)
        self.assertIn("--windowless", txt)
        self.assertIn("--no-fast-tools", txt)
        self.assertIn("amphion_client.py", txt)
        # Guard against UTF-8/LF regressions across all root .bat entrypoints on GBK Windows cmd.exe
        for p in sorted(ROOT.glob("*.bat")):
            raw = p.read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{p.name} must not have UTF-8 BOM")
            self.assertTrue(all(b < 128 for b in raw), f"{p.name} must be pure ASCII for GBK cmd.exe safety")
            self.assertIn(b"\r\n", raw, f"{p.name} must use CRLF line endings")
            self.assertNotIn(b"\n", raw.replace(b"\r\n", b""), f"{p.name} contains bare LF line endings")

    async def test_desktop_execute_redirects_pipes_for_pythonw_and_shows_qwen_asr_caption(self):
        from unittest.mock import patch
        import amphion_client as vc

        sent = []
        hud_events = []

        class FakeWS:
            async def send(self, packet):
                sent.append(packet)

        class FakeHUD:
            def child_env(self):
                return {}
            async def emit_caption(self, text, *, final=False):
                hud_events.append(("caption", text, final))
            async def emit_state(self, *a, **kw):
                hud_events.append(("state", a, kw))
            async def emit_cursor(self, *a, **kw):
                hud_events.append(("cursor", a, kw))
            async def emit_notice(self, *a, **kw):
                hud_events.append(("notice", a, kw))
            async def emit_chime(self, *a, **kw):
                hud_events.append(("chime", a, kw))

        seen_kwargs = {}

        class FakeStdout:
            def __init__(self):
                self._lines = [b"turn 1 ok\n", b""]
            async def readline(self):
                return self._lines.pop(0) if self._lines else b""

        class FakeProc:
            def __init__(self, stop_path):
                self.returncode = 0
                self.stdout = FakeStdout()
                stop_path.with_name("status").write_text("done", encoding="ascii")
                stop_path.with_name("summary").write_text("已画圆", encoding="utf-8")
            async def wait(self):
                return 0
            def terminate(self):
                pass

        async def fake_exec(*argv, **kw):
            seen_kwargs.update(kw)
            stop_path = Path(kw["env"]["TITAN_VOICE_STOP"])
            return FakeProc(stop_path)

        client = vc.Desktop(FakeWS(), False, 10, hud=FakeHUD())
        client.abort = asyncio.Event()
        with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
            await client.execute("给屏幕中间画一个圆形", origin=7, source="qwen_asr")

        self.assertEqual(seen_kwargs.get("stdout"), subprocess.PIPE)
        self.assertEqual(seen_kwargs.get("stderr"), subprocess.STDOUT)
        self.assertEqual(seen_kwargs.get("creationflags"), getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertIn(("caption", "精听：给屏幕中间画一个圆形", True), hud_events)


if __name__ == "__main__":
    unittest.main(verbosity=2)
