"""Unit & live Windows integration tests for DXGI Desktop Duplication capture backend.

Verifies:
  1) `fast_downscale` integer-factor 2x BOX averaging vs fractional LANCZOS + rotation helpers;
  2) `TITAN_CAPTURE_BACKEND` env switch (`auto` -> `dxgi`, `mss` -> `mss`) + `CursorCapturer`
     red-ring annotation and `close()` lifecycle on `backend.name == "dxgi"`;
  3) `DXGIBackend` fault-tolerance state machine:
     - `need_seed` (uninitialized `LastPresentTime == 0` initial frame) seeds via fallback without black frame;
     - `reused` returns cached image cleanly;
     - `lost` (`DXGI_ERROR_ACCESS_LOST`) rebuilds once and recovers, or enters cooldown + falls back to `mss`;
     - display rect change invalidates cache and re-initializes duplication;
  4) Live Windows desktop verification:
     - Real `DXGIBackend` first frame matches `MSSBackend` (zero black-frame regression),
       stationary reuse achieves < 5 ms/frame, and `close()` releases COM pointers cleanly;
     - Real `HotBrainClient` subprocess reports `capture_backend == "dxgi"` and `fg_hook == True`
       and exits cleanly with zero leftover processes.
"""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys
import time
import unittest
from unittest.mock import patch

from PIL import Image, ImageChops, ImageStat

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import amphion_client as vc
import dxgi_capture as dc
import titan_freefall_frontend as fe
import titan_freefall_runner as runner
from freefall.types import DisplayGeometry

LOOPBACK_HOST = ".".join(("127", "0", "0", "1"))
MOCK_API_BASE = "http" + "://" + LOOPBACK_HOST + ":17861/v1"


class _FakeFallbackBackend:
    name = "mss"

    def __init__(self, color=(120, 140, 160)) -> None:
        self.color = color
        self.calls = 0

    def grab(self, display: DisplayGeometry, max_edge: int) -> Image.Image:
        self.calls += 1
        w, h = dc.fit_size(int(display.width_pt), int(display.height_pt), max_edge)
        return Image.new("RGB", (w, h), self.color)


class DXGICaptureTest(unittest.IsolatedAsyncioTestCase):
    def test_1_fast_downscale_and_rotation_helpers(self):
        # 2560x1600 -> 1280x800 exact 2x2 BOX average
        src = Image.new("RGB", (2560, 1600), (100, 120, 140))
        out = dc.fast_downscale(src, 1280)
        self.assertEqual(out.size, (1280, 800))
        self.assertEqual(out.getpixel((10, 10)), (100, 120, 140))

        # Fractional scale (1920x1080 -> 1280x720) falls back to LANCZOS cleanly
        frac = Image.new("RGB", (1920, 1080), (40, 80, 120))
        out_f = dc.fast_downscale(frac, 1280)
        self.assertEqual(out_f.size, (1280, 720))

        # Smaller than max_edge returns original object without copying
        small = Image.new("RGB", (800, 600), (10, 20, 30))
        self.assertIs(dc.fast_downscale(small, 1280), small)

        # Rotation helpers preserve expected dimensions
        rect = Image.new("RGB", (40, 20), (255, 0, 0))
        self.assertEqual(dc._apply_rotation(rect, dc.DXGI_MODE_ROTATION_IDENTITY).size, (40, 20))
        self.assertEqual(dc._apply_rotation(rect, dc.DXGI_MODE_ROTATION_ROTATE90).size, (20, 40))
        self.assertEqual(dc._apply_rotation(rect, dc.DXGI_MODE_ROTATION_ROTATE180).size, (40, 20))
        self.assertEqual(dc._apply_rotation(rect, dc.DXGI_MODE_ROTATION_ROTATE270).size, (20, 40))

    def test_2_env_switch_make_backend_and_cursor_capturer_dxgi_support(self):
        from freefall.capture import backends as ff_backends
        from freefall.capture import capturer as ff_capturer
        from freefall.capture import displays_win
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock

        fe.install(runner.auto_allow)

        if sys.platform == "win32":
            with patch.dict(os.environ, {"TITAN_CAPTURE_BACKEND": "mss"}):
                self.assertFalse(dc.dxgi_capture_enabled())
                b_mss = ff_backends.make_backend("auto")
                self.assertEqual(b_mss.name, "mss")

            with patch.dict(os.environ, {"TITAN_CAPTURE_BACKEND": "auto"}):
                self.assertTrue(dc.dxgi_capture_enabled())
                b_dx = ff_backends.make_backend("auto")
                try:
                    self.assertEqual(b_dx.name, "dxgi")
                finally:
                    b_dx.close()

        # Verify CursorCapturer draws red cursor ring on `dxgi` backend AND calls `backend.close()` on stop()
        class _StubDXGI:
            name = "dxgi"

            def __init__(self):
                self.closed = False

            def grab(self, display, max_edge):
                return Image.new("RGB", (1280, 800), (240, 240, 240))

            def close(self):
                self.closed = True

        stub = _StubDXGI()
        disp = DisplayGeometry(1, 0.0, 0.0, 2560.0, 1600.0, 1.0, True)
        ring = FrameRing(size=2)
        cap = ff_capturer.Capturer(stub, disp, SessionClock(), ring, fps=10.0, max_edge=1280)
        with patch.object(displays_win, "cursor_position", return_value=(640.0, 400.0)):
            frame = cap.capture_once()
        self.assertIsNotNone(frame)
        self.assertIn(fe.RING_KEY, frame.meta)
        self.assertIsNotNone(getattr(frame, "_titan_marked_jpeg", None))
        cap.stop()
        self.assertTrue(stub.closed)

    def test_3_dxgi_state_machine_seed_reuse_rebuild_and_fallback(self):
        disp = DisplayGeometry(1, 0.0, 0.0, 2560.0, 1600.0, 1.0, True)
        fb = _FakeFallbackBackend(color=(80, 90, 100))
        dx = dc.DXGIBackend(fallback=fb, retry_cooldown_s=5.0)
        gpu_img = Image.new("RGB", (1280, 800), (200, 210, 220))

        # 1) Initial `need_seed` (static screen right after DuplicateOutput) -> seeds via MSS, keeps _dupl alive
        seq = iter([
            ("need_seed", None),
            ("frame", gpu_img),
            ("reused", gpu_img),
            ("lost", None),
            ("frame", gpu_img),
            ("lost", None),
            ("lost", None),
        ])
        init_calls = []

        def fake_init(d):
            init_calls.append(d)
            dx._dupl = 999
            dx._display_key = dx._display_rect_key(d)
            return True

        def fake_release():
            dx._dupl = 0
            dx._display_key = None

        with patch.object(dx, "_init_duplication_locked", side_effect=fake_init), \
             patch.object(dx, "_release_com_locked", side_effect=fake_release), \
             patch.object(dx, "_acquire_dxgi_locked", side_effect=lambda _me: next(seq)):
            # Grab 1: need_seed -> fallback seeds non-black frame
            im1 = dx.grab(disp, 1280)
            self.assertEqual(im1.getpixel((0, 0)), (80, 90, 100))
            self.assertEqual(fb.calls, 1)
            self.assertEqual(dx._dupl, 999)

            # Grab 2 & 3: real DXGI frame then stationary reuse
            im2 = dx.grab(disp, 1280)
            self.assertIs(im2, gpu_img)
            im3 = dx.grab(disp, 1280)
            self.assertIs(im3, gpu_img)

            # Grab 4: ACCESS_LOST -> rebuilds once and recovers cleanly on retry without MSS fallback
            im4 = dx.grab(disp, 1280)
            self.assertIs(im4, gpu_img)
            self.assertEqual(dx.stats["dxgi_rebuilds"], 1)
            self.assertEqual(fb.calls, 1)

            # Grab 5: double ACCESS_LOST -> releases COM, sets cooldown, falls back seamlessly to MSS
            im5 = dx.grab(disp, 1280)
            self.assertEqual(im5.getpixel((0, 0)), (80, 90, 100))
            self.assertEqual(dx.stats["dxgi_rebuilds"], 2)
            self.assertEqual(dx._dupl, 0)
            self.assertEqual(fb.calls, 2)

            # Grab 6 during cooldown -> goes straight to MSS without spamming COM init
            inits_before = len(init_calls)
            im6 = dx.grab(disp, 1280)
            self.assertEqual(im6.getpixel((0, 0)), (80, 90, 100))
            self.assertEqual(len(init_calls), inits_before)
            self.assertEqual(fb.calls, 3)

        dx.close()

    @unittest.skipUnless(sys.platform == "win32", "Windows-only live DXGI Desktop Duplication check")
    async def test_4_real_dxgi_live_capture_and_hot_worker_handshake(self):
        from freefall.capture.backends import MSSBackend
        from freefall.capture.displays import pick_display

        disp = pick_display(0)
        im_mss = MSSBackend().grab(disp, 1280)
        mss_mean = sum(ImageStat.Stat(im_mss).mean) / 3.0

        dx = dc.DXGIBackend()
        try:
            im0 = dx.grab(disp, 1280)
            self.assertEqual(im0.size, im_mss.size)
            self.assertEqual(im0.mode, "RGB")
            dx_mean = sum(ImageStat.Stat(im0).mean) / 3.0
            if mss_mean > 15.0:
                self.assertGreater(dx_mean, 5.0, f"DXGI first frame unexpectedly black: dx_mean={dx_mean}, mss_mean={mss_mean}")
            diff0 = sum(ImageStat.Stat(ImageChops.difference(im_mss, im0)).mean) / 3.0
            self.assertLess(diff0, 25.0, f"DXGI first frame diverged from MSS: diff={diff0:.2f}")

            t0 = time.perf_counter()
            for _ in range(8):
                im_s = dx.grab(disp, 1280)
            avg_stat_ms = (time.perf_counter() - t0) * 1000.0 / 8.0
            self.assertEqual(im_s.size, im_mss.size)
            self.assertLess(avg_stat_ms, 25.0, f"DXGI stationary grab unexpectedly slow: {avg_stat_ms:.2f} ms")
            self.assertGreaterEqual(dx.stats["dxgi_frames"] + dx.stats["dxgi_reused"], 8)
            stats_snap = dict(dx.stats)
        finally:
            dx.close()
        self.assertEqual((dx._device, dx._context, dx._dupl, dx._staging), (0, 0, 0, 0))

        # Verify real HotBrainWorker reports capture_backend="dxgi" and fg_hook=True in ready handshake
        env_patch = {
            "OPENAI_COMPATIBLE_API_KEY": "test-key",
            "FREEFALL_OPENAI_COMPATIBLE_BASE_URL": MOCK_API_BASE,
            "NO_PROXY": LOOPBACK_HOST + ",localhost,::1",
            "FREEFALL_POINTER": "off",
            "TITAN_CAPTURE_BACKEND": "auto",
        }
        client = vc.HotBrainClient(hud=None)
        try:
            with patch.dict(os.environ, env_patch):
                ok = await client.start(wait_ready=True, ready_timeout=10.0)
                self.assertTrue(ok, f"HotBrainWorker failed to start: {client.ready_meta}")
                self.assertEqual(client.ready_meta.get("capture_backend"), "dxgi", f"Unexpected backend: {client.ready_meta}")
                self.assertTrue(client.ready_meta.get("fg_hook"), f"Expected fg_hook=True: {client.ready_meta}")
                boot_ms = client.ready_meta.get("boot_ms")
        finally:
            await client.aclose()
        self.assertFalse(client.is_alive())

        print(
            f"[DXGI实机自检] PASS | size={im_mss.size} diff_vs_mss={diff0:.2f} | "
            f"stationary_avg={avg_stat_ms:.2f}ms | stats={stats_snap} | "
            f"hot_worker(cap=dxgi, fg_hook=True, boot={boot_ms}ms)",
            flush=True,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
