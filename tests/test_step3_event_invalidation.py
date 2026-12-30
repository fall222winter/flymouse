"""Unit & integration tests for Step 3: Event-Driven UIA Invalidation + Lean Control Table + Zero-Blind-Spot Mouse Takeover.

Verifies:
  1) Structural audit: MOUSE_JITTER_GRACE_S removed, wall-clock 0.85s TTL removed from uia_elements, DEFAULT_UIA_LIMIT == 36;
  2) WindowsElementStore event-driven cache key (foreground_hwnd, window_rect_sig, frame_change_seq):
     - Unchanged (hwnd, rect, change_seq) -> 0 ms cache hit even when frame.seq advances on heartbeat frames;
     - hwnd change -> 0 ms immediate invalidation in wait_for() and rescan in refresh_for_frame();
     - rect move/resize -> immediate invalidation and rescan;
     - frame_change_seq increment -> immediate invalidation and rescan;
     - Mid-scan window switch -> stale table discarded & cleared;
  3) Real compiled UiaProbe.exe live desktop check: limit <= 36, title <= 28 chars, hwnd/rect metadata populated,
     and back-to-back WindowsElementStore refresh on unchanged screen hits 0 ms cache;
  4) FocusBrain.interrupt("user mouse_move") triggers immediately at t=0.01s with zero startup grace blind spot,
     while filtering optical micro-jitter (< 60 px) purely by displacement vector and re-syncing anchor after agent moves.
"""
from __future__ import annotations

import asyncio
import inspect
import io
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "titan"))
import titan_freefall_frontend as fe
import titan_freefall_runner as runner
import uia_elements as ue

LOOPBACK_HOST = ".".join(("127", "0", "0", "1"))
MOCK_API_BASE = "http" + "://" + LOOPBACK_HOST + ":17861/v1"


def _make_frame(color="#f6f2e9", t=0.01, seq=1):
    from PIL import Image
    from freefall.types import DisplayGeometry, Frame

    buf = io.BytesIO()
    Image.new("RGB", (1280, 800), color).save(buf, format="JPEG", quality=70)
    return Frame(buf.getvalue(), 1280, 800, t, seq=seq, display=DisplayGeometry(1, 0, 0, 2560, 1600, 1.0, True))


class Step3EventDrivenTest(unittest.IsolatedAsyncioTestCase):
    def test_1_structural_audit_no_wallclock_ttl_or_grace_blindspot(self):
        self.assertFalse(hasattr(fe, "MOUSE_JITTER_GRACE_S"))
        self.assertEqual(ue.DEFAULT_UIA_LIMIT, 36)
        self.assertEqual(ue.MAX_UIA_TITLE_CHARS, 28)
        src_wait = inspect.getsource(ue.WindowsElementStore.wait_for)
        self.assertNotIn("0.85", src_wait, "Wall-clock 0.85s TTL must not exist in WindowsElementStore.wait_for")
        self.assertNotIn("monotonic", src_wait, "Wall-clock monotonic check must not exist in WindowsElementStore.wait_for")

    async def test_2_uia_store_event_driven_cache_hit_and_instant_invalidation(self):
        from freefall.elements import parse_table

        fg_state = {"hwnd": 1001, "rect": (0, 0, 1280, 800)}
        ring_changes = {"val": 1}

        class CountingProbe:
            def __init__(self):
                self.calls = 0
                self.last_scan_ms = 42
                self.last_hwnd = 0
                self.last_rect = (0, 0, 0, 0)
                self.switch_mid_scan_to = None

            async def scan_frame(self, frame, *, timeout_s=0.38):
                self.calls += 1
                scanned_hwnd = fg_state["hwnd"]
                scanned_rect = fg_state["rect"]
                self.last_hwnd = scanned_hwnd
                self.last_rect = scanned_rect
                if self.switch_mid_scan_to is not None:
                    fg_state["hwnd"] = self.switch_mid_scan_to
                    self.switch_mid_scan_to = None
                return parse_table({
                    "table": f"win_{scanned_hwnd}_{self.calls}",
                    "frame_seq": frame.seq,
                    "frame": [frame.width, frame.height],
                    "elements": [
                        {"n": 1, "role": "AXButton", "title": f"Btn-{scanned_hwnd}", "x": 100, "y": 100, "w": 80, "h": 30},
                    ],
                })

            async def aclose(self):
                pass

        probe = CountingProbe()
        store = ue.WindowsElementStore(
            probe,
            owns_probe=True,
            fg_probe=lambda: (fg_state["hwnd"], fg_state["rect"]),
            change_seq_fn=lambda: ring_changes["val"],
        )

        # 1) Initial scan populates cache
        f1 = _make_frame(seq=1)
        t1 = await store.refresh_for_frame(f1)
        self.assertIsNotNone(t1)
        self.assertFalse(store.last_cache_hit)
        self.assertEqual(probe.calls, 1)

        # 2) Unchanged (hwnd, rect, change_seq) with bumped heartbeat frame.seq -> 0 ms cache hit!
        f2 = _make_frame(seq=5)
        t2 = await store.refresh_for_frame(f2)
        self.assertIs(t2, t1)
        self.assertTrue(store.last_cache_hit)
        self.assertEqual(probe.calls, 1)
        # wait_for() also returns cached table immediately when key matches
        w_ok = await store.wait_for(seq=6, width=1280, height=800)
        self.assertIs(w_ok, t1)

        # 3) Foreground window switches -> wait_for() invalidates in 0 ms (NEVER returns old window's #N!)
        fg_state["hwnd"] = 2002
        w_switched = await store.wait_for(seq=6, width=1280, height=800)
        self.assertIsNone(w_switched)
        self.assertIsNone(store.latest)
        # Next refresh_for_frame rescans new window
        t3 = await store.refresh_for_frame(_make_frame(seq=7))
        self.assertIsNotNone(t3)
        self.assertFalse(store.last_cache_hit)
        self.assertEqual(probe.calls, 2)
        self.assertEqual(t3.elements[1]["title"], "Btn-2002")

        # 4) Window moves/resizes (rect changes) -> immediate invalidation & rescan
        fg_state["rect"] = (100, 50, 1380, 850)
        self.assertIsNone(await store.wait_for(seq=7, width=1280, height=800))
        t4 = await store.refresh_for_frame(_make_frame(seq=8))
        self.assertIsNotNone(t4)
        self.assertEqual(probe.calls, 3)

        # 5) Screen pixels change (frame_change_seq increments) -> immediate invalidation & rescan
        ring_changes["val"] = 2
        self.assertIsNone(await store.wait_for(seq=8, width=1280, height=800))
        t5 = await store.refresh_for_frame(_make_frame(seq=9))
        self.assertIsNotNone(t5)
        self.assertEqual(probe.calls, 4)

        # 6) Window switches mid-scan -> stale result discarded and store cleared
        ring_changes["val"] = 3
        probe.switch_mid_scan_to = 3003
        t6 = await store.refresh_for_frame(_make_frame(seq=10))
        self.assertIsNone(t6)
        self.assertIsNone(store.latest)

    @unittest.skipUnless(sys.platform == "win32" and ue.UIA_EXE.is_file(), "Requires compiled Windows UiaProbe.exe")
    async def test_3_real_uia_probe_lean_table_and_zero_ms_cache_reuse(self):
        probe = ue.UiaProbeClient()
        self.assertTrue(await probe.start(timeout=4.0))
        store = ue.WindowsElementStore(probe, owns_probe=False, change_seq_fn=lambda: 1)
        try:
            before_hwnd, before_rect = ue.foreground_window_state()
            f1 = _make_frame(seq=1)
            t1 = await store.refresh_for_frame(f1, timeout_s=0.45)
            self.assertTrue(probe.is_alive())
            if t1 is not None:
                self.assertLessEqual(len(t1), 36)
                self.assertNotEqual(probe.last_hwnd, 0)
                self.assertEqual(len(probe.last_rect), 4)
                max_title = max((len(str(el.get("title") or "")) for el in t1.elements.values()), default=0)
                self.assertLessEqual(max_title, 28)
                # Second refresh on exact same (hwnd, rect, change_seq=1) in Python DPI space must hit 0 ms cache
                cur_hwnd, cur_rect = ue.foreground_window_state()
                if cur_hwnd == before_hwnd and cur_rect == before_rect and cur_hwnd == probe.last_hwnd:
                    t2 = await store.refresh_for_frame(_make_frame(seq=2), timeout_s=0.45)
                    self.assertIs(t2, t1)
                    self.assertTrue(store.last_cache_hit)
                print(
                    f"[Step3-UIA实机自检] el={len(t1)}/36 | max_title={max_title}/28 | "
                    f"hwnd={probe.last_hwnd} | fg_rect={cur_rect} | cache_hit={store.last_cache_hit}",
                    flush=True,
                )
        finally:
            await probe.aclose()

    async def test_4_focus_brain_immediate_mouse_takeover_and_anchor_resync(self):
        from freefall import brain
        from freefall.act.executor import Executor
        from freefall.act.quartz import DryRunBackend
        from freefall.brain.loop import BrainConfig
        from freefall.capture import displays_win
        from freefall.capture.ring import FrameRing
        from freefall.clock import SessionClock
        from freefall.providers.openai_compatible import OpenAICompatibleProvider
        from freefall.safety import KillSwitch, SafetyGate
        from freefall.tasks import TaskStore
        from freefall.telemetry import Telemetry

        fe.install(runner.auto_allow)
        clock, ks, ring = SessionClock(), KillSwitch(), FrameRing(size=2)
        tasks = TaskStore(":memory:", session="step3-takeover")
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
            # At t=0.005s right after start: seeded anchor -> small 15px bump ignored, 90px shake interrupts immediately!
            with patch.object(clock, "now", return_value=0.005):
                with patch.object(displays_win, "cursor_position", return_value=(300, 300)):
                    b._sync_mouse_anchor()
                with patch.object(displays_win, "cursor_position", return_value=(312, 308)):
                    b.interrupt("user mouse_move")
                    self.assertFalse(b.interrupted.is_set())
                with patch.object(displays_win, "cursor_position", return_value=(390, 300)):
                    b.interrupt("user mouse_move")
                    self.assertTrue(b.interrupted.is_set())

            # After agent moves cursor to (900, 600) and re-syncs anchor, tiny 10px desk tremor at (908, 605) does NOT false-stop
            b.interrupted.clear()
            with patch.object(displays_win, "cursor_position", return_value=(900, 600)):
                b._sync_mouse_anchor()
            with patch.object(displays_win, "cursor_position", return_value=(908, 605)):
                b.interrupt("user mouse_move")
                self.assertFalse(b.interrupted.is_set())
        finally:
            tasks.close()

    async def test_5_winevent_foreground_monitor_invalidation_and_dictation_fuse(self):
        import dictation_engine as de
        from freefall.elements import parse_table

        mon = ue.WinEventForegroundMonitor()
        fg = {"hwnd": 7001, "rect": (0, 0, 1280, 800)}

        class _SimpleProbe:
            last_scan_ms = 12
            last_hwnd = 7001
            async def scan_frame(self, frame, *, timeout_s=0.38):
                return parse_table({
                    "table": "t_7001",
                    "frame_seq": frame.seq,
                    "frame": [frame.width, frame.height],
                    "elements": [{"n": 1, "role": "AXTextField", "title": "编辑器", "x": 100, "y": 100, "w": 300, "h": 40}],
                })

        store = ue.WindowsElementStore(
            _SimpleProbe(),
            owns_probe=False,
            fg_probe=lambda: (fg["hwnd"], fg["rect"]),
            change_seq_fn=lambda: 1,
            fg_monitor=mon,
        )
        f1 = _make_frame(seq=1)
        t1 = await store.refresh_for_frame(f1)
        self.assertIsNotNone(t1)
        self.assertIsNotNone(store.latest)

        # Attach same monitor to DictationController
        fuses = []
        snap = de.FocusSnapshot(
            hwnd=7001, focus_hwnd=7002, window_title="记事本", class_name="Edit",
            editable=True, is_password=False, has_caret=True, pid=1111, tid=2222,
        )
        inj = de.DryRunTextInjector()
        ctrl = de.DictationController(injector=inj, focus_probe=lambda: snap)
        self.assertTrue(ctrl.enter()[0])
        ctrl.attach_foreground_monitor(mon, on_fuse=lambda r: fuses.append(r))

        # Push foreground switch event -> 0 ms UIA cache clear + immediate dictation fuse
        mon._emit_foreground(8888)
        self.assertIsNone(store.latest)
        self.assertFalse(ctrl.active)
        self.assertEqual(len(fuses), 1)
        self.assertIn("window_changed_event:8888", fuses[0])
        await store.aclose()

        # Real Win32 SetWinEventHook start/stop lifecycle (zero thread/hook leak)
        if sys.platform == "win32":
            real_mon = ue.WinEventForegroundMonitor()
            try:
                started = real_mon.start(timeout=1.5)
                self.assertTrue(started, "SetWinEventHook(EVENT_SYSTEM_FOREGROUND) failed to start")
                self.assertTrue(real_mon.hook_active)
                self.assertNotEqual(real_mon.last_hwnd, 0)
            finally:
                real_mon.close()
            self.assertFalse(real_mon.hook_active)


if __name__ == "__main__":
    unittest.main(verbosity=2)
