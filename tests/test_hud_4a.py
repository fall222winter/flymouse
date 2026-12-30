"""Unit & real-HWND capture-exclusion tests for Module 4A (HudBridge + FreefallHUD.exe)."""
import array
import asyncio
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import hud_bridge as hb


class Hud4ATest(unittest.IsolatedAsyncioTestCase):
    def test_compute_mic_bars_silence_and_speech(self):
        silence = bytes(2560)
        bars_sil = hb.compute_mic_bars(silence)
        self.assertEqual(len(bars_sil), 4)
        self.assertTrue(all(0.0 <= b <= 0.05 for b in bars_sil), f"silence bars too high: {bars_sil}")

        # Generate a 440 Hz PCM16 sine wave (1280 samples @ 16 kHz)
        samples = array.array("h", [int(18000 * math.sin(2.0 * math.pi * 440.0 * i / 16000.0)) for i in range(1280)])
        bars_loud = hb.compute_mic_bars(samples.tobytes())
        self.assertEqual(len(bars_loud), 4)
        self.assertTrue(all(0.45 <= b <= 1.0 for b in bars_loud), f"loud bars too low: {bars_loud}")

    async def test_hud_bridge_auth_pubsub_and_reverse_commands(self):
        bridge = hb.HudBridge()
        await bridge.start(launch_hud=False)
        try:
            await bridge.emit_state("connecting", "正在连接 Titan…", mode="preview")

            # 1) Wrong token must be dropped cleanly without receiving cached state
            bad_r, bad_w = await asyncio.open_connection("127.0.0.1", bridge.port)
            bad_w.write(b'{"type":"hello","role":"hud","token":"wrong"}\n')
            await bad_w.drain()
            self.assertEqual(await asyncio.wait_for(bad_r.readline(), timeout=1.5), b"")
            bad_w.close()

            # 2) Valid HUD subscriber receives cached state immediately
            hud_r, hud_w = await asyncio.open_connection("127.0.0.1", bridge.port)
            hud_w.write((json.dumps({"type": "hello", "role": "hud", "token": bridge.token}) + "\n").encode("utf-8"))
            await hud_w.drain()
            first = json.loads((await asyncio.wait_for(hud_r.readline(), timeout=1.5)).decode("utf-8"))
            self.assertEqual(first["type"], "state")
            self.assertEqual(first["phase"], "connecting")

            # 3) Child publisher forwards cursor & route events through the bridge to HUD
            pub = hb.HudEventPublisher(port=bridge.port, token=bridge.token)
            try:
                pub.publish({"type": "cursor", "action": "click", "x": 1280, "y": 800, "button": "left"})
                ev = json.loads((await asyncio.wait_for(hud_r.readline(), timeout=2.0)).decode("utf-8"))
                self.assertEqual(ev["type"], "cursor")
                self.assertEqual(ev["action"], "click")
                self.assertEqual(ev["x"], 1280)
            finally:
                pub.close()

            # 4) HUD sends reverse command back to Python
            hud_w.write(b'{"type":"cmd","action":"submit","text":"\xe6\x94\xb9\xe6\x88\x90\xe6\x89\x93\xe5\xbc\x80\xe8\xae\xbe\xe7\xbd\xae"}\n')
            await hud_w.drain()
            cmd = await asyncio.wait_for(bridge.commands.get(), timeout=1.5)
            self.assertEqual(cmd["action"], "submit")
            self.assertEqual(cmd["text"], "改成打开设置")
            hud_w.close()
        finally:
            await bridge.aclose()

    @unittest.skipUnless(sys.platform == "win32" and hb.HUD_EXE.is_file(), "Requires compiled Windows FreefallHUD.exe")
    async def test_real_hud_wda_exclude_from_capture_and_mss_invisibility(self):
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
            self.assertTrue(meta.get("affinity_ok"), f"WDA_EXCLUDEFROMCAPTURE failed: {meta}")
            self.assertEqual(meta.get("affinity"), 0x11, f"Unexpected display affinity: {meta}")

            # Exercise state + cursor + notice events against the live WPF process
            await bridge.emit_state("working", "隐身自检", mode="preview", route="fast", cached_pct=55)
            await bridge.emit_cursor("launch", x=640, y=400, label="selftest")
            await bridge.emit_cursor("click", x=640, y=400, button="left", label="click")
            await bridge.emit_notice("自检提示", "验证 NoticePill 与截屏隐身", level="info", ttl_ms=2000)
            await asyncio.sleep(0.35)

            # Capture the exact region where OverlayWindow draws its 100x100 #FF00FF selftest probe (120..220 DIP)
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
            raw = shot.raw  # BGRX
            magenta_hits = 0
            for i in range(0, len(raw), 4):
                b, g, r = raw[i], raw[i + 1], raw[i + 2]
                if r >= 245 and g <= 10 and b >= 245:
                    magenta_hits += 1
            self.assertEqual(
                magenta_hits,
                0,
                f"HUD overlay leaked {magenta_hits} magenta probe pixels into mss screenshot (region={region})!",
            )
            print(
                f"[HUD隐身自检] WDA_EXCLUDEFROMCAPTURE_OK | affinity=0x{meta['affinity']:02X} | "
                f"dpi={scale_x}x | screen={meta.get('screen_w')}x{meta.get('screen_h')} | mss_leaked_px=0",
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
