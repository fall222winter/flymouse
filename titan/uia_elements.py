"""Windows UIA element table bridge for Freefall (eliminates el=0 on Windows).

Manages one lightweight persistent `titan/hud/UiaProbe.exe` process via stdin/stdout JSON-Lines,
scales element coordinates into the exact captured `Frame` coordinate space, and feeds Freefall's
native `ElementStore` so Qwen4 can issue `click #N`, `press #N`, `type #N "..."`, `focus #N`,
`box #N`, `circle #N`, etc. with bounded latency and automatic graceful degradation.
"""
from __future__ import annotations

import asyncio
import contextlib
import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import subprocess
import threading
from typing import Callable

from freefall.elements import ElementStore, ElementTable, parse_table

UIA_EXE = Path(__file__).resolve().parent / "hud" / "UiaProbe.exe"
DEFAULT_UIA_LIMIT = 36
DEFAULT_UIA_TIMEOUT_MS = 260
MAX_UIA_TITLE_CHARS = 28

EVENT_SYSTEM_FOREGROUND = 0x0003
WINEVENT_OUTOFCONTEXT = 0x0000
WM_QUIT = 0x0012


class WinEventForegroundMonitor:
    """Event-driven Windows foreground monitor via SetWinEventHook(EVENT_SYSTEM_FOREGROUND=3).

    Directly aligned with Skydive SetWinEventHook_1 (0x140322bd0): pushes OS foreground switches
    at <1 ms latency with zero polling, driving instant UIA cache invalidation & dictation fuses.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._listeners: list[Callable[[int], None]] = []
        self._thread: threading.Thread | None = None
        self._tid: int = 0
        self._ready = threading.Event()
        self._started = False
        self._closed = False
        self.hook_active: bool = False
        self.fg_seq: int = 0
        self.last_hwnd: int = 0

    def add_listener(self, cb: Callable[[int], None]) -> None:
        with self._lock:
            if cb not in self._listeners:
                self._listeners.append(cb)

    def remove_listener(self, cb: Callable[[int], None]) -> None:
        with self._lock:
            if cb in self._listeners:
                self._listeners.remove(cb)

    def _emit_foreground(self, hwnd: int) -> None:
        h = int(hwnd or 0)
        with self._lock:
            self.fg_seq += 1
            self.last_hwnd = h
            cbs = list(self._listeners)
        for cb in cbs:
            try:
                cb(h)
            except Exception:
                pass

    def start(self, timeout: float = 1.5) -> bool:
        if os.name != "nt" or self._closed:
            return False
        with self._lock:
            if self._started:
                return self.hook_active
            self._started = True
        self._ready.clear()
        self._thread = threading.Thread(target=self._pump_loop, name="WinEventForegroundMonitor", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=timeout)
        return self.hook_active

    def _pump_loop(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        self._tid = int(kernel32.GetCurrentThreadId())

        WinEventProcType = ctypes.WINFUNCTYPE(
            None,
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.HWND,
            wintypes.LONG,
            wintypes.LONG,
            wintypes.DWORD,
            wintypes.DWORD,
        )

        def _on_event(_hook, event, hwnd, _id_obj, _id_child, _ev_tid, _ev_time):
            if event == EVENT_SYSTEM_FOREGROUND:
                self._emit_foreground(int(hwnd or 0))

        cb_ref = WinEventProcType(_on_event)  # keep strong reference while hooked
        user32.SetWinEventHook.argtypes = [
            wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, WinEventProcType,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ]
        user32.SetWinEventHook.restype = wintypes.HANDLE
        user32.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        user32.UnhookWinEvent.restype = wintypes.BOOL

        hook = user32.SetWinEventHook(
            EVENT_SYSTEM_FOREGROUND,
            EVENT_SYSTEM_FOREGROUND,
            0,
            cb_ref,
            0,
            0,
            WINEVENT_OUTOFCONTEXT,
        )
        if not hook:
            self.hook_active = False
            self._ready.set()
            return

        self.hook_active = True
        try:
            self.last_hwnd = int(user32.GetForegroundWindow() or 0)
        except Exception:
            self.last_hwnd = 0
        self._ready.set()

        msg = wintypes.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), 0, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        finally:
            try:
                user32.UnhookWinEvent(hook)
            except Exception:
                pass
            self.hook_active = False
            _ = cb_ref

    def close(self) -> None:
        self._closed = True
        tid = self._tid
        t = self._thread
        if os.name == "nt" and tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(wintypes.DWORD(tid), WM_QUIT, 0, 0)
            except Exception:
                pass
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.5)
        self._thread = None
        self._tid = 0
        self.hook_active = False


def foreground_window_state() -> tuple[int, tuple[int, int, int, int]]:
    """Zero-overhead (<0.1 ms) Win32 query returning (foreground_hwnd, (left, top, right, bottom))."""
    if os.name != "nt":
        return (0, (0, 0, 0, 0))
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return (0, (0, 0, 0, 0))
        rect = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return (hwnd, (0, 0, 0, 0))
        return (hwnd, (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)))
    except Exception:
        return (0, (0, 0, 0, 0))


def _normalize_rect(raw) -> tuple[int, int, int, int]:
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
        except (TypeError, ValueError):
            pass
    return (0, 0, 0, 0)


def uia_elements_enabled() -> bool:
    if os.name != "nt":
        return False
    raw = os.environ.get("TITAN_UIA_ELEMENTS", "1").strip().lower()
    if raw in ("0", "false", "off", "no"):
        return False
    return UIA_EXE.is_file()


class UiaProbeClient:
    """Async persistent wrapper around UiaProbe.exe with bounded scan timeout & auto-recovery."""

    def __init__(
        self,
        *,
        exe: Path | None = None,
        limit: int = DEFAULT_UIA_LIMIT,
        timeout_ms: int = DEFAULT_UIA_TIMEOUT_MS,
    ) -> None:
        self.exe = Path(exe) if exe is not None else UIA_EXE
        self.limit = max(10, min(120, int(limit)))
        self.timeout_ms = max(80, min(600, int(timeout_ms)))
        self._proc: asyncio.subprocess.Process | None = None
        self._lock = asyncio.Lock()
        self._seq = 0
        self._closed = False
        self.ready_pid: int = 0
        self.last_scan_ms: int = 0
        self.last_hwnd: int = 0
        self.last_rect: tuple[int, int, int, int] = (0, 0, 0, 0)

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    async def start(self, timeout: float = 4.0) -> bool:
        if self._closed or not self.exe.is_file():
            return False
        async with self._lock:
            if self.is_alive():
                return True
            return await self._spawn_locked(timeout=timeout)

    async def _spawn_locked(self, timeout: float = 4.0) -> bool:
        await self._kill_locked()
        try:
            self._proc = await asyncio.create_subprocess_exec(
                str(self.exe),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=timeout)
            if not raw:
                await self._kill_locked()
                return False
            msg = json.loads(raw.decode("utf-8", "replace"))
            if msg.get("type") == "ready":
                self.ready_pid = int(msg.get("pid") or 0)
                return True
        except Exception:
            await self._kill_locked()
            return False
        await self._kill_locked()
        return False

    async def _kill_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self.ready_pid = 0
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(Exception):
                if proc.stdin is not None:
                    proc.stdin.write(b'{"type":"shutdown"}\n')
                    await proc.stdin.drain()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                with contextlib.suppress(Exception):
                    proc.terminate()
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(proc.wait(), timeout=1.0)

    async def scan_frame(self, frame, *, timeout_s: float = 0.38) -> ElementTable | None:
        """Scan foreground Windows UIA controls and return a validated Freefall ElementTable for `frame`."""
        if self._closed or frame is None or not self.exe.is_file():
            return None
        disp = getattr(frame, "display", None)
        disp_x = float(getattr(disp, "origin_x", 0.0) or 0.0)
        disp_y = float(getattr(disp, "origin_y", 0.0) or 0.0)
        disp_w = float(getattr(disp, "width_pt", 0.0) or frame.width)
        disp_h = float(getattr(disp, "height_pt", 0.0) or frame.height)

        async with self._lock:
            if not self.is_alive():
                ok = await self._spawn_locked(timeout=3.0)
                if not ok:
                    return None
            self._seq += 1
            req_id = self._seq
            req = {
                "id": req_id,
                "hwnd": 0,
                "disp_x": disp_x,
                "disp_y": disp_y,
                "disp_w": disp_w,
                "disp_h": disp_h,
                "frame_w": int(frame.width),
                "frame_h": int(frame.height),
                "limit": self.limit,
                "timeout_ms": self.timeout_ms,
            }
            try:
                data = (json.dumps(req, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
                self._proc.stdin.write(data)
                await self._proc.stdin.drain()
                raw = await asyncio.wait_for(self._proc.stdout.readline(), timeout=max(0.12, timeout_s))
                if not raw:
                    await self._kill_locked()
                    return None
                resp = json.loads(raw.decode("utf-8", "replace"))
            except asyncio.TimeoutError:
                # Worker wedged on a sluggish target app -> recycle cleanly and degrade to pixels this turn
                await self._kill_locked()
                return None
            except Exception:
                await self._kill_locked()
                return None

        self.last_scan_ms = int(resp.get("ms") or 0)
        self.last_hwnd = int(resp.get("hwnd") or 0)
        self.last_rect = _normalize_rect(resp.get("rect"))
        els = resp.get("elements")
        if not isinstance(els, list) or not els:
            return None
        payload = {
            "table": f"winuia_{req_id}",
            "frame_seq": int(getattr(frame, "seq", 0) or 0),
            "frame": [int(frame.width), int(frame.height)],
            "elements": els,
            "truncated": bool(resp.get("truncated", False)),
        }
        try:
            return parse_table(payload)
        except ValueError:
            return None

    async def aclose(self) -> None:
        self._closed = True
        async with self._lock:
            await self._kill_locked()


class WindowsElementStore(ElementStore):
    """Event-driven ElementStore backed by UiaProbeClient (invalidates on (hwnd, rect, frame_change_seq), zero wall-clock TTL)."""

    def __init__(
        self,
        probe: UiaProbeClient | None = None,
        *,
        owns_probe: bool = False,
        fg_probe: Callable[[], tuple[int, tuple[int, int, int, int]]] | None = None,
        change_seq_fn: Callable[[], int | None] | None = None,
        fg_monitor: WinEventForegroundMonitor | None = None,
        enable_fg_hook: bool = False,
    ) -> None:
        super().__init__()
        self.probe = probe
        self._owns_probe = owns_probe
        self._fg_probe = fg_probe if fg_probe is not None else foreground_window_state
        self._change_seq_fn = change_seq_fn
        self._cache_key: tuple[int, tuple[int, int, int, int], int, int] | None = None
        self.last_cache_hit: bool = False
        self._owns_fg_monitor = False
        self._fg_monitor: WinEventForegroundMonitor | None = fg_monitor
        if self._fg_monitor is None and enable_fg_hook and os.name == "nt":
            self._fg_monitor = WinEventForegroundMonitor()
            self._owns_fg_monitor = True
            self._fg_monitor.start()
        if self._fg_monitor is not None:
            self._fg_monitor.add_listener(self._on_fg_event)

    def _on_fg_event(self, _hwnd: int) -> None:
        """0 ms invalidation pushed directly by OS SetWinEventHook(EVENT_SYSTEM_FOREGROUND)."""
        self.clear()

    def _current_fg_seq(self) -> int:
        mon = self._fg_monitor
        return int(mon.fg_seq) if mon is not None else 0

    def set_change_seq_source(self, fn: Callable[[], int | None] | None) -> None:
        self._change_seq_fn = fn

    def clear(self) -> None:
        self._cache_key = None
        self.last_cache_hit = False
        super().clear()

    def _current_fg(self) -> tuple[int, tuple[int, int, int, int]]:
        try:
            hwnd, rect = self._fg_probe()
            return int(hwnd or 0), _normalize_rect(rect)
        except Exception:
            return (0, (0, 0, 0, 0))

    def _current_change_seq(self, explicit: int | None = None) -> int | None:
        if explicit is not None:
            return int(explicit)
        if self._change_seq_fn is not None:
            try:
                val = self._change_seq_fn()
                return int(val) if val is not None else None
            except Exception:
                return None
        return None

    async def wait_for(
        self,
        seq: int,
        width: int,
        height: int,
        timeout: float = 0.3,
        *,
        change_seq: int | None = None,
    ) -> ElementTable | None:
        """Return cached table iff (foreground_hwnd, window_rect_sig, frame_change_seq) still match; 0 ms invalidate otherwise."""
        t = self.latest
        if t is None or not t.fits(width, height):
            return None

        if self._cache_key is None:
            return t if t.frame_seq >= seq else None

        cached_hwnd, cached_rect, cached_cseq, cached_fg_seq = self._cache_key
        if self._current_fg_seq() != cached_fg_seq:
            self.clear()
            return None
        cur_hwnd, cur_rect = self._current_fg()
        if cached_hwnd != 0 and cur_hwnd != 0 and (cur_hwnd != cached_hwnd or cur_rect != cached_rect):
            self.clear()
            return None

        cur_cseq = self._current_change_seq(change_seq)
        if cur_cseq is not None and cur_cseq != cached_cseq:
            self.clear()
            return None

        if t.frame_seq < seq:
            t.frame_seq = seq
        return t

    async def refresh_for_frame(
        self,
        frame,
        *,
        change_seq: int | None = None,
        timeout_s: float = 0.38,
    ) -> ElementTable | None:
        if self.probe is None or frame is None:
            return None

        cur_hwnd, cur_rect = self._current_fg()
        cur_fg_seq = self._current_fg_seq()
        cseq_opt = self._current_change_seq(change_seq)
        cseq = cseq_opt if cseq_opt is not None else int(getattr(frame, "seq", 0) or 0)
        key = (cur_hwnd, cur_rect, cseq, cur_fg_seq)

        # Event-driven 0 ms cache reuse: exact same foreground window, geometry, and screen change count
        if (
            self.latest is not None
            and self._cache_key == key
            and cur_hwnd != 0
            and self.latest.fits(frame.width, frame.height)
        ):
            fseq = int(getattr(frame, "seq", 0) or 0)
            if self.latest.frame_seq < fseq:
                self.latest.frame_seq = fseq
            self.last_cache_hit = True
            return self.latest

        self.last_cache_hit = False
        table = await self.probe.scan_frame(frame, timeout_s=timeout_s)
        if table is None:
            self.clear()
            return None

        # Verify foreground window did not switch or resize while scan_frame was in flight.
        # Note: compare HWND across probe & live Win32 (kernel handle is DPI-invariant),
        # and compare/cache `rect` strictly within `_current_fg()`'s DPI coordinate space so
        # Per-Monitor-V2 UiaProbe.exe never false-mismatches a DPI-virtualized Python host.
        probe_hwnd = int(getattr(self.probe, "last_hwnd", 0) or 0)
        actual_hwnd = probe_hwnd if probe_hwnd != 0 else cur_hwnd
        after_hwnd, after_rect = self._current_fg()
        if actual_hwnd != 0 and after_hwnd != 0 and after_hwnd != actual_hwnd:
            self.clear()
            return None
        if cur_hwnd != 0 and after_hwnd != 0 and (after_hwnd != cur_hwnd or after_rect != cur_rect):
            self.clear()
            return None
        if self._current_fg_seq() != cur_fg_seq:
            self.clear()
            return None

        self.put(table)
        self._cache_key = (after_hwnd if after_hwnd != 0 else actual_hwnd, after_rect, cseq, cur_fg_seq)
        return table

    async def aclose(self) -> None:
        if self._fg_monitor is not None:
            self._fg_monitor.remove_listener(self._on_fg_event)
            if self._owns_fg_monitor:
                self._fg_monitor.close()
            self._fg_monitor = None
            self._owns_fg_monitor = False
        if self._owns_probe and self.probe is not None:
            await self.probe.aclose()
            self.probe = None
