"""Project-scoped Windows frontend hooks for the Titan Freefall CLI."""
import asyncio
import base64
import ctypes
from ctypes import wintypes
from dataclasses import replace
import json
import math
import os
from pathlib import Path
import re
import subprocess

RING_KEY = "titan_cursor_at_capture"
MILESTONE_PREFIX = "Progress milestones (already completed in this task): "
OPEN_WINDOWS_PREFIX = "Open Windows (use `focus_window \"keyword\"` to bring a background window to front in 1 step): "
PREV_TASK_PREFIX = "Recent task context (for reference ONLY if the user asks to continue/finish/retry the previous task): "
HINT = (
    "\nWindows frontend & speed rules:"
    "\n- A hollow red ring, when present, shows the mouse pointer when that image was captured (not a target)."
    "\n- Batch deterministic actions on the same screen in one turn (up to 5 lines), putting EACH command on its own line (NEVER join commands with `->` or `;`). Example 3-line batch: line 1 `press ctrl+l`, line 2 `type \"url\"`, line 3 `press return`."
    "\n- Never insert long waits: omit wait unless an app/page is actively opening, and keep any wait <= 600 ms."
    "\n- Output plain Freefall command lines ONLY. Never output <tool_call>, <function=...>, XML tags, markdown, or prose."
    "\n- Window switching (`focus_window \"keyword\"`): ALWAYS check `Open Windows` in context to switch to any background app/PDF/browser window in ONE line (e.g. `focus_window \"PDFgear\"` or `focus_window \"自动控制理论\"`). NEVER focus windows marked `[ADMIN/不可控]` (Windows UIPI silently blocks SendInput to elevated Administrator windows; open a normal non-admin window via `press win+r` instead). NEVER spam `press alt+tab` to hunt for background windows, and NEVER double-click `.bat` files in File Explorer."
    "\n- Windows UIA element table (`#N`): when `Elements on screen` lists a target button, tab, link, or input box, prefer `click #N` or `type #N \"text\"` over guessing pixel coordinates; `type #N \"text\"` automatically focuses the box and replaces existing text."
    "\n- Dictation handoff (`enter_dictation`): when the user asks to start dictating or typing live messages into a specific chat/text box, switch to that window (`focus_window`), click inside the input box, then emit `enter_dictation` to hand off to real-time streaming voice typing (freezing mouse control)."
    "\n- PDF page jump & existing input fields: to jump to a page in a PDF viewer, prefer `press ctrl+g` (or click the page box then `press ctrl+a` before `type \"20\"` and `press return`). Before typing into any field that already has text, emit `press ctrl+a` first."
    "\n- Concise anchored `answer` + immediate `done`: when answering about a specific item, region, formula, or question on screen, prefer `answer X Y \"...\"` (or `answer #N \"...\"`) where `X Y` points at that item's center so the floating bubble grows right next to it; keep `answer` brief and direct (<= 120 Chinese chars / 3 sentences unless the user explicitly asks for a full detailed summary). Whenever answering a question or finishing a screen annotation, ALWAYS emit `done \"...\"` right after `answer` in the SAME turn; never repeat the same answer across turns."
    "\n- NEVER emit a standalone `say \"...\"` while still working: a turn with only `say` immediately ends the task as waiting for the user. To retry or continue, emit the next action directly without `say`."
    "\n- Progress continuity: if the current screenshot or Progress milestones show you are already on the target site, profile, or post, NEVER press `ctrl+t` or re-open the site from scratch; continue directly from the current screen."
    "\n- Windows 11 desktop layout & volume rules (NEVER use macOS habits): the Windows taskbar and system tray (volume/Wi-Fi/battery/clock) are at the BOTTOM-RIGHT (y > 750), NEVER top-right! The TOP-RIGHT corner (x > 1200, y < 40) of a maximized window is the Close (×) button — NEVER click top-right to adjust volume or system settings. To mute/zero volume or adjust volume, prefer hardware keys `press mute`, `press volumedown`, `press volumeup`, or `press win+a` (Windows 11 Quick Settings at bottom-right; never repeat `press win+a` back-to-back)."
    "\n- Single-shot shortcuts (`ctrl+t`, `win+d`, `win+a`, `ctrl+l`, `win`): once Confirmed commands shows it already ran, inspect the screenshot (note: browser tabs may be in a vertical sidebar on the left, not only at the top) and emit `done \"...\"` or the next step; NEVER repeat the same shortcut."
    "\n- Screen annotation vs drawing in an app: when the user asks to draw a circle, box, rectangle, arrow, cat head, highlight, or any annotation on the screen and the foreground app is NOT Paint/whiteboard/drawing software, ALWAYS emit overlay markup commands (`circle X Y R \"label\" keep`, `box X Y W H \"label\" keep`, `ellipse X Y W H \"label\" keep`, `arrow X1 Y1 X2 Y2 \"label\" keep`, `label X Y \"text\" keep`) followed by `done \"...\"`. NEVER use `hold mouse left` + `move` to drag shapes over the desktop, browser, or File Explorer."
    "\n- For small or ambiguous buttons/icons, prefer `point \"Click ...\"`; for obvious targets or shortcuts, act directly. NEVER copy scrubbed placeholders like `[typed 3 chars: text]` into `point` or `type` commands; name the actual visible element on screen."
)

_XML_CALL_TRIGGER = re.compile(r"</?(?:tool_call|function|parameter)\b", re.I)
_XML_FUNC_BLOCK = re.compile(r"<function=([^>\r\n]+)>?(.*?)</function>", re.I | re.S)
_XML_PARAM_TAG = re.compile(r"<parameter=([^>\r\n]+)>?(.*?)</parameter>", re.I | re.S)
_SCRUBBED_PLACEHOLDER_RE = re.compile(r"(?:\bthe\s+)?\[typed\s+\d+\s+chars?:\s*[^\]]+\]", re.I)
_FOCUS_WINDOW_CMD_RE = re.compile(r"^(?:focus_window|switch_window)\s+(.+)$", re.I)
_ENTER_DICTATION_CMD_RE = re.compile(r"^enter_dictation(?:\s+(.*))?$", re.I)
_ANSWER_LINE_PREFIX_RE = re.compile(
    r'^\s*answer(?:\s+(?:(?P<x>\d+)\s+(?P<y>\d+)|#(?P<el>\d+)))?\s*:?\s*"',
    re.I,
)

SINGLE_SHOT_HOTKEYS = frozenset({"control+t", "cmd+d", "cmd+a", "control+l", "cmd"})
DEXTER_VOICE_MAX_SECONDS = 6.0
MOUSE_JITTER_MIN_PX = 60.0
WIN_COMBO_HOLD_S = 0.025
POINTER_DAMP_K = 7.0
POINTER_DAMP_NORM = 0.9927049443
_IGNORED_WINDOW_PROCS = frozenset({
    "freefallhud", "textinputhost", "applicationframehost", "shellexperiencehost",
    "searchhost", "startmenuexperiencehost", "lockapp",
})
_IGNORED_WINDOW_TITLES = frozenset({
    "program manager", "windows input experience", "default ime", "msctfime ui",
})
_ADMIN_SHELL_PROCS = frozenset({
    "powershell", "pwsh", "cmd", "windowsterminal", "conhost", "mmc", "regedit", "taskmgr",
})
_ADMIN_TITLE_PREFIXES = ("管理员:", "管理员：", "administrator:")
_PERSISTENT_DRAW_TASK_RE = re.compile(
    r"(?:圈出|圈住|圈起|框出|框起|画一?个|标出|标注|高亮|画圆|画框|circle|highlight|annotate|draw\b)",
    re.I,
)
_SELF_ELEVATED_CACHE: bool | None = None


def current_process_elevated() -> bool:
    """Return True if the current Python process is running elevated (Administrator)."""
    global _SELF_ELEVATED_CACHE
    if _SELF_ELEVATED_CACHE is not None:
        return _SELF_ELEVATED_CACHE
    if os.name != "nt":
        _SELF_ELEVATED_CACHE = False
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        htok = wintypes.HANDLE(0)
        if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(htok)):
            _SELF_ELEVATED_CACHE = False
            return False
        try:
            elev = wintypes.DWORD(0)
            ret_len = wintypes.DWORD(0)
            ok = advapi32.GetTokenInformation(htok, 20, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len))
            _SELF_ELEVATED_CACHE = bool(ok and elev.value)
        finally:
            kernel32.CloseHandle(htok)
    except Exception:
        _SELF_ELEVATED_CACHE = False
    return bool(_SELF_ELEVATED_CACHE)


def is_process_elevated(pid: int) -> bool:
    """Detect whether target PID runs elevated (higher integrity -> UIPI blocks SendInput from non-admin)."""
    if os.name != "nt" or not pid:
        return False
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        hproc = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not hproc:
            return ctypes.get_last_error() == 5  # ERROR_ACCESS_DENIED -> protected/elevated
        try:
            htok = wintypes.HANDLE(0)
            if not advapi32.OpenProcessToken(hproc, 0x0008, ctypes.byref(htok)):  # TOKEN_QUERY
                return ctypes.get_last_error() == 5
            try:
                elev = wintypes.DWORD(0)
                ret_len = wintypes.DWORD(0)
                ok = advapi32.GetTokenInformation(htok, 20, ctypes.byref(elev), ctypes.sizeof(elev), ctypes.byref(ret_len))
                return bool(ok and elev.value)
            finally:
                kernel32.CloseHandle(htok)
        finally:
            kernel32.CloseHandle(hproc)
    except Exception:
        return False


def _is_window_uipi_blocked(entry: dict) -> bool:
    if current_process_elevated():
        return False
    if entry.get("uipi_blocked") is not None:
        return bool(entry.get("uipi_blocked"))
    if entry.get("elevated"):
        return True
    title_l = str(entry.get("title") or "").strip().lower()
    proc_l = str(entry.get("proc") or "").strip().lower()
    return bool(proc_l in _ADMIN_SHELL_PROCS and title_l.startswith(_ADMIN_TITLE_PREFIXES))


def enum_visible_windows(limit: int = 12) -> list[dict]:
    """Fast (<5ms) Win32 EnumWindows snapshot of visible top-level windows in Z-order (with UIPI admin flags)."""
    if os.name != "nt":
        return []
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        dwmapi = getattr(ctypes.windll, "dwmapi", None)
        fg = user32.GetForegroundWindow()
        self_elev = current_process_elevated()
        results: list[dict] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def _cb(hwnd, _lparam):
            if len(results) >= limit:
                return False
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = "".join(ch if ord(ch) >= 32 else " " for ch in buf.value).replace("|", "/")
            title = " ".join(title.split()).strip()
            if not title or title.lower() in _IGNORED_WINDOW_TITLES:
                return True
            # Skip DWM-cloaked UWP/virtual-desktop windows
            if dwmapi is not None:
                cloaked = ctypes.c_int(0)
                if dwmapi.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                    return True
            rect = wintypes.RECT()
            minimized = bool(user32.IsIconic(hwnd))
            if not minimized and user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                if (rect.right - rect.left) < 40 or (rect.bottom - rect.top) < 30:
                    return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            proc = ""
            if pid.value:
                hproc = kernel32.OpenProcess(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
                if hproc:
                    try:
                        pbuf = ctypes.create_unicode_buffer(260)
                        sz = wintypes.DWORD(260)
                        if kernel32.QueryFullProcessImageNameW(hproc, 0, pbuf, ctypes.byref(sz)):
                            proc = Path(pbuf.value).stem
                    finally:
                        kernel32.CloseHandle(hproc)
            if proc.lower() in _IGNORED_WINDOW_PROCS:
                return True
            title_l = title.lower()
            proc_l = proc.lower()
            elevated = bool(
                (pid.value and is_process_elevated(int(pid.value)))
                or (proc_l in _ADMIN_SHELL_PROCS and title_l.startswith(_ADMIN_TITLE_PREFIXES))
            )
            results.append({
                "hwnd": int(hwnd),
                "pid": int(pid.value or 0),
                "title": title[:72],
                "proc": proc,
                "front": int(hwnd) == int(fg),
                "minimized": minimized,
                "elevated": elevated,
                "uipi_blocked": bool(elevated and not self_elev),
            })
            return True

        user32.EnumWindows(_cb, 0)
        return results
    except Exception:
        return []


def format_open_windows_hint(windows: list[dict]) -> str:
    if not windows:
        return ""
    parts = []
    for idx, w in enumerate(windows[:10], 1):
        tags = []
        if _is_window_uipi_blocked(w):
            tags.append("[ADMIN/不可控]")
        if w.get("front"):
            tags.append("[FRONT]")
        elif w.get("minimized"):
            tags.append("[MIN]")
        prefix = (" ".join(tags) + " ") if tags else ""
        proc = f" ({w['proc']})" if w.get("proc") else ""
        parts.append(f"{idx}. {prefix}{w['title']}{proc}")
    return OPEN_WINDOWS_PREFIX + " | ".join(parts)


def match_window_entry(query: str, windows: list[dict]) -> dict | None:
    q = " ".join(str(query or "").split()).strip().lower()
    if not q or not windows:
        return None
    q_no_ext = q[:-4] if q.endswith(".exe") else q
    tokens = [t for t in re.split(r"[\s\-_/]+", q_no_ext) if t]
    best = None
    best_score = -1000.0
    for idx, w in enumerate(windows):
        title_l = str(w.get("title") or "").lower()
        proc_l = str(w.get("proc") or "").lower()
        hay = f"{title_l} {proc_l}"
        score = 0.0
        if q_no_ext == proc_l or q_no_ext == title_l:
            score = 100.0
        elif q_no_ext in title_l:
            score = 80.0
        elif q_no_ext in proc_l:
            score = 72.0
        elif tokens and all(t in hay for t in tokens):
            score = 60.0 + min(15.0, len(tokens) * 3.0)
        elif tokens:
            hits = sum(1 for t in tokens if len(t) >= 2 and t in hay)
            if hits > 0:
                score = 25.0 + hits * 10.0
        if score > 0:
            # Prefer non-front windows when the user explicitly asks to switch to a background match
            if not w.get("front"):
                score += 4.0
            # Strongly prefer controllable non-admin windows over UIPI-blocked admin windows
            if _is_window_uipi_blocked(w):
                score -= 45.0
            score -= idx * 0.1
            if score > best_score:
                best_score = score
                best = w
    return best


def focus_window_by_keyword(query: str) -> tuple[bool, str]:
    """Activate a matching controllable top-level Windows window in ~10ms via Win32 API (blocks UIPI admin targets)."""
    wins = enum_visible_windows(limit=32)
    target = match_window_entry(query, wins)
    if target is None:
        avail = ", ".join(w["title"][:32] for w in wins[:6]) or "none"
        return False, f"no open window matched {query!r} (available: {avail})"
    if _is_window_uipi_blocked(target):
        return (
            False,
            f"UIPI blocked: {target['title']!r} is an elevated Administrator window ([ADMIN/不可控]); "
            "Windows silently drops SendInput to elevated windows. Open a normal non-admin window instead "
            '(e.g. `press win+r`, `type "powershell"` or `type "notepad"`, `press return`).',
        )
    if os.name != "nt":
        return True, target["title"]
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        hwnd = wintypes.HWND(target["hwnd"])
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        else:
            user32.ShowWindow(hwnd, 5)  # SW_SHOW
        fg = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg, None) if fg else 0
        tgt_tid = user32.GetWindowThreadProcessId(hwnd, None)
        attached_fg = bool(fg_tid and fg_tid != cur_tid and user32.AttachThreadInput(cur_tid, fg_tid, True))
        attached_tgt = bool(tgt_tid and tgt_tid != cur_tid and user32.AttachThreadInput(cur_tid, tgt_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            ok = bool(user32.SetForegroundWindow(hwnd))
            if not ok:
                # Brief Alt key tap unlocks Windows foreground restriction when needed
                user32.keybd_event(0x12, 0, 0, 0)
                user32.keybd_event(0x12, 0, 2, 0)
                user32.BringWindowToTop(hwnd)
                ok = bool(user32.SetForegroundWindow(hwnd))
        finally:
            if attached_tgt:
                user32.AttachThreadInput(cur_tid, tgt_tid, False)
            if attached_fg:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return True, f"{target['title']} ({target['proc']})" if target.get("proc") else target["title"]
    except Exception as exc:
        return False, f"focus_window failed: {type(exc).__name__}: {exc}"


def _unescape_streaming_body(body: str) -> str:
    out = []
    i = 0
    n = len(body)
    while i < n:
        ch = body[i]
        if ch == "\\" and i + 1 < n:
            nxt = body[i + 1]
            if nxt == "n":
                out.append("\n")
            elif nxt == "t":
                out.append("\t")
            else:
                out.append(nxt)
            i += 2
            continue
        if ch == '"':
            break
        out.append(ch)
        i += 1
    return "".join(out)


def extract_streaming_answer_text(line_buf: str) -> str | None:
    """Extract live unescaped text from an in-progress `answer "..."` line before newline arrives."""
    m = _ANSWER_LINE_PREFIX_RE.match(line_buf or "")
    if not m:
        return None
    text = _unescape_streaming_body(line_buf[m.end():])
    return text if text.strip() else None


def extract_streaming_answer(line_buf: str, frame=None, elements=None) -> dict | None:
    """Extract live text + optional explicit (x, y, w, h) anchor from an in-progress `answer` line."""
    m = _ANSWER_LINE_PREFIX_RE.match(line_buf or "")
    if not m:
        return None
    text = _unescape_streaming_body(line_buf[m.end():])
    if not text.strip():
        return None
    out: dict = {"text": text}
    gx_str, gy_str, el_str = m.group("x"), m.group("y"), m.group("el")
    if gx_str is not None and gy_str is not None:
        fx, fy = float(gx_str), float(gy_str)
        if frame is not None:
            from freefall.act.mapping import Mapping
            px, py = Mapping.for_frame(frame).to_global(fx, fy)
        else:
            px, py = round(fx, 1), round(fy, 1)
        out.update(x=px, y=py, w=0.0, h=0.0, anchor_source="explicit_xy")
    elif el_str is not None and elements is not None:
        el_map = getattr(elements, "elements", None)
        el = el_map.get(int(el_str)) if isinstance(el_map, dict) else None
        if isinstance(el, dict):
            ex, ey = float(el.get("x", 0)), float(el.get("y", 0))
            ew, eh = max(2.0, float(el.get("w", 24))), max(2.0, float(el.get("h", 24)))
            cx, cy = ex + ew / 2.0, ey + eh / 2.0
            if frame is not None:
                from freefall.act.mapping import Mapping
                mp = Mapping.for_frame(frame)
                px, py = mp.to_global(cx, cy)
                pw, ph = mp.scale_delta(ew, eh)
            else:
                px, py, pw, ph = round(cx, 1), round(cy, 1), round(ew, 1), round(eh, 1)
            out.update(x=px, y=py, w=round(abs(pw), 1), h=round(abs(ph), 1), anchor_source="explicit_el")
    return out


def resolve_answer_anchor(
    *,
    explicit: tuple[float, float, float, float] | None = None,
    draw_anchor: tuple[float, float, float, float] | None = None,
    cursor_pos: tuple[float, float] | None = None,
    fg_rect: tuple[int, int, int, int] | None = None,
) -> tuple[float, float, float, float, str] | None:
    """4-tier contextual anchor resolution for Skydive-style floating answer platter:
      1) Explicit `answer X Y` or `answer #N`
      2) Same-turn drawn annotation (`box` / `circle` / `arrow` / `step` / `label`)
      3) User's live cursor position at turn start
      4) Active foreground window's inner comfortable margin
    """
    if explicit is not None:
        return (round(float(explicit[0]), 1), round(float(explicit[1]), 1), round(float(explicit[2]), 1), round(float(explicit[3]), 1), "explicit")
    if draw_anchor is not None:
        return (round(float(draw_anchor[0]), 1), round(float(draw_anchor[1]), 1), round(float(draw_anchor[2]), 1), round(float(draw_anchor[3]), 1), "draw")
    if cursor_pos is not None and len(cursor_pos) == 2:
        cx, cy = float(cursor_pos[0]), float(cursor_pos[1])
        if math.isfinite(cx) and math.isfinite(cy):
            return (round(cx, 1), round(cy, 1), 24.0, 24.0, "cursor")
    if fg_rect is not None and len(fg_rect) == 4:
        l, t, r, b = (float(v) for v in fg_rect)
        w, h = r - l, b - t
        if w >= 120 and h >= 80:
            ax = l + w * 0.72
            ay = t + min(180.0, h * 0.24)
            return (round(ax, 1), round(ay, 1), 0.0, 0.0, "fg_window")
    return None


def _extract_draw_anchor(draw_ev: dict | None) -> tuple[float, float, float, float] | None:
    if not isinstance(draw_ev, dict) or draw_ev.get("type") != "draw":
        return None
    verb = str(draw_ev.get("verb") or "")
    a = draw_ev.get("args")
    if not isinstance(a, dict):
        return None
    if verb in ("box", "highlight", "ellipse") and "x" in a and "y" in a:
        w = max(8.0, float(a.get("w", 40)))
        h = max(8.0, float(a.get("h", 40)))
        return (float(a["x"]) + w / 2.0, float(a["y"]) + h / 2.0, w, h)
    if verb == "circle" and "x" in a and "y" in a:
        d = max(16.0, float(a.get("r", 30)) * 2.0)
        return (float(a["x"]), float(a["y"]), d, d)
    if verb in ("arrow", "line") and "x2" in a and "y2" in a:
        return (float(a["x2"]), float(a["y2"]), 28.0, 28.0)
    if verb in ("step", "label", "card", "text") and "x" in a and "y" in a:
        return (float(a["x"]), float(a["y"]), 32.0, 32.0)
    return None


def skydive_pointer_ease(t: float) -> float:
    """Exact Skydive DesktopPointer_main (0x1407775b0) critically-damped step response:
    p(t) = (1 - (1 + 7*t)*exp(-7*t)) / (1 - 8*exp(-7)). Strictly monotonic, zero overshoot/wiggle."""
    if t <= 0.0:
        return 0.0
    if t >= 1.0:
        return 1.0
    kt = POINTER_DAMP_K * t
    p = (1.0 - (1.0 + kt) * math.exp(-kt)) / POINTER_DAMP_NORM
    return 0.0 if p < 0.0 else (1.0 if p > 1.0 else p)


def smooth_bezier_points(
    x0: float,
    y0: float,
    x1: float,
    y1: float,
    *,
    speed: float = 1.0,
    min_dist: float = 36.0,
) -> tuple[list[tuple[float, float]], float]:
    """Generate a smooth human-like single-arch quadratic Bezier trajectory (ZERO S-wave wiggle).
    Returns (points_excluding_start_ending_at_target, total_duration_s)."""
    dx, dy = float(x1) - float(x0), float(y1) - float(y0)
    dist = math.hypot(dx, dy)
    if dist < min_dist or dist > 5200.0:
        return ([(float(x1), float(y1))], 0.0)
    fitts_ms = fitts_move_duration_ms(dx, dy, speed=speed)
    dur_s = max(0.075, min(0.165, (fitts_ms * 0.28) / 1000.0))
    steps = max(6, min(14, int(round(dur_s / 0.011))))
    # Single-sided gentle upward arch (<= 5.5% of span, capped at 24 physical px)
    arch = min(24.0, dist * 0.055)
    nx, ny = -dy / dist, dx / dist
    if ny > 0.0:
        nx, ny = -nx, -ny
    cx = (float(x0) + float(x1)) * 0.5 + nx * arch
    cy = (float(y0) + float(y1)) * 0.5 + ny * arch
    pts: list[tuple[float, float]] = []
    for i in range(1, steps + 1):
        p = skydive_pointer_ease(i / steps)
        omt = 1.0 - p
        px = omt * omt * float(x0) + 2.0 * omt * p * cx + p * p * float(x1)
        py = omt * omt * float(y0) + 2.0 * omt * p * cy + p * p * float(y1)
        pts.append((px, py))
    pts[-1] = (float(x1), float(y1))
    return (pts, dur_s)


def fitts_move_duration_ms(dx: float, dy: float, *, speed: float = 1.0) -> float:
    """Fitts's Law adaptive cursor move duration derived from Skydive DesktopPointer (0x1407775b0)."""
    d = math.hypot(float(dx), float(dy))
    if d < 4.0 or d > 5200.0:
        return 0.0
    spd = max(0.25, float(speed or 1.0))
    return (600.0 * math.log1p(d / 100.0)) / (math.log(7.0) * spd)


def check_cursor_clip_reachable(x: float, y: float) -> tuple[bool, str]:
    """Check Win32 GetClipCursor + MonitorFromPoint before clicking (Skydive GetClipCursor_2 @ 0x1406c4d80)."""
    if os.name != "nt":
        return True, "non_windows"
    try:
        user32 = ctypes.windll.user32
        rc = wintypes.RECT()
        if not user32.GetClipCursor(ctypes.byref(rc)):
            return True, "clip_query_unavailable"
        ix, iy = int(round(float(x))), int(round(float(y)))
        if rc.right > rc.left and rc.bottom > rc.top:
            if ix < rc.left or ix >= rc.right or iy < rc.top or iy >= rc.bottom:
                return False, f"target ({ix},{iy}) trapped outside ClipCursor [{rc.left},{rc.top},{rc.right},{rc.bottom}]"
        pt = wintypes.POINT(ix, iy)
        hmon = user32.MonitorFromPoint(pt, 0)  # MONITOR_DEFAULTTONULL
        if not hmon:
            return False, f"target ({ix},{iy}) outside all active monitors"
        return True, "reachable"
    except Exception:
        return True, "clip_check_skipped"


def _fg_window_phys_rect() -> tuple[int, int, int, int] | None:
    if os.name != "nt":
        return None
    try:
        user32 = ctypes.windll.user32
        hwnd = int(user32.GetForegroundWindow() or 0)
        if not hwnd:
            return None
        rect = wintypes.RECT()
        if not user32.GetWindowRect(wintypes.HWND(hwnd), ctypes.byref(rect)):
            return None
        return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        return None

def _load_intent_router_module():
    """Load intent_router directly by file path so it works under `python -I` isolated mode."""
    import importlib.util
    import sys as _sys

    mod = _sys.modules.get("intent_router") or _sys.modules.get("titan_intent_router")
    if mod is None:
        ir_path = Path(__file__).resolve().with_name("intent_router.py")
        if not ir_path.is_file():
            return None
        spec = importlib.util.spec_from_file_location("titan_intent_router", ir_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        _sys.modules["titan_intent_router"] = mod
        spec.loader.exec_module(mod)
    return mod


def _load_uia_module():
    """Load uia_elements directly by file path so it works under `python -I` isolated mode."""
    import importlib.util
    import sys as _sys

    mod = _sys.modules.get("uia_elements") or _sys.modules.get("titan_uia_elements")
    if mod is None:
        uia_path = Path(__file__).resolve().with_name("uia_elements.py")
        if not uia_path.is_file():
            return None
        spec = importlib.util.spec_from_file_location("titan_uia_elements", uia_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        _sys.modules["titan_uia_elements"] = mod
        spec.loader.exec_module(mod)
    return mod


def _uia_enabled() -> bool:
    mod = _load_uia_module()
    return bool(mod is not None and mod.uia_elements_enabled())


def _load_dxgi_module():
    """Load dxgi_capture directly by file path so it works under `python -I` isolated mode."""
    import importlib.util
    import sys as _sys

    mod = _sys.modules.get("dxgi_capture") or _sys.modules.get("titan_dxgi_capture")
    if mod is None:
        dxgi_path = Path(__file__).resolve().with_name("dxgi_capture.py")
        if not dxgi_path.is_file():
            return None
        spec = importlib.util.spec_from_file_location("titan_dxgi_capture", dxgi_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        _sys.modules["titan_dxgi_capture"] = mod
        spec.loader.exec_module(mod)
    return mod


def _load_hud_publisher():
    """Load HudEventPublisher directly by file path so it works under `python -I` isolated mode."""
    if not (os.environ.get("TITAN_HUD_PORT", "").strip() and os.environ.get("TITAN_HUD_TOKEN", "").strip()):
        return None
    import importlib.util
    import sys as _sys

    mod = _sys.modules.get("hud_bridge") or _sys.modules.get("titan_hud_bridge")
    if mod is None:
        bridge_path = Path(__file__).resolve().with_name("hud_bridge.py")
        spec = importlib.util.spec_from_file_location("titan_hud_bridge", bridge_path)
        if spec is None or spec.loader is None:
            raise ImportError(f"cannot load hud_bridge from {bridge_path}")
        mod = importlib.util.module_from_spec(spec)
        _sys.modules["titan_hud_bridge"] = mod
        spec.loader.exec_module(mod)
    pub = mod.HudEventPublisher()
    return pub if pub.enabled else None

DYNAMIC_THINK_BUDGET = 96
DYNAMIC_THINK_STOP_MSG = "\n思考完毕，立即只输出最准确的一到多行 Freefall 命令。"


def dynamic_think_enabled() -> bool:
    raw = os.environ.get("TITAN_DYNAMIC_THINK", "").strip().lower()
    if raw in ("1", "true", "on", "yes"):
        return True
    if raw in ("0", "false", "off", "no"):
        return False
    return bool(os.environ.get("TITAN_VOICE_STOP", "").strip())


def action_repeat_signature(cmd) -> tuple[str, str] | None:
    """Canonical action signature for screen-change-agnostic repeat detection."""
    if cmd is None:
        return None
    v, a = cmd.verb, cmd.args
    if v == "press":
        ks = "+".join(sorted(str(k).lower() for k in (a.get("keys") or ())))
        return ("hotkey", ks) if ks else None
    if v == "point":
        txt = " ".join(str(a.get("text") or "").lower().split())
        return ("point", txt) if txt else None
    if v == "wait":
        return ("wait", "wait")
    if v in ("click", "double") and "x" in a and "y" in a:
        bx, by = round(float(a["x"]) / 12.0), round(float(a["y"]) / 12.0)
        return ("click", f"{v}:{bx},{by}")
    if v == "inspect" and all(k in a for k in ("x", "y", "w", "h")):
        bx, by = round(float(a["x"]) / 16.0), round(float(a["y"]) / 16.0)
        bw, bh = round(float(a["w"]) / 16.0), round(float(a["h"]) / 16.0)
        return ("inspect", f"{bx},{by},{bw},{bh}")
    if v == "circle" and all(k in a for k in ("x", "y", "r")):
        bx, by = round(float(a["x"]) / 12.0), round(float(a["y"]) / 12.0)
        br = round(float(a["r"]) / 12.0)
        lbl = " ".join(str(a.get("label") or "").lower().split())
        return ("circle", f"{bx},{by},{br}:{lbl}")
    if v in ("box", "highlight", "ellipse") and all(k in a for k in ("x", "y", "w", "h")):
        bx, by = round(float(a["x"]) / 12.0), round(float(a["y"]) / 12.0)
        bw, bh = round(float(a["w"]) / 12.0), round(float(a["h"]) / 12.0)
        lbl = " ".join(str(a.get("label") or "").lower().split())
        return ("box", f"{v}:{bx},{by},{bw},{bh}:{lbl}")
    return None


def sanitize_point_instruction(text: str) -> tuple[str, bool]:
    """Strip accidentally echoed [typed N chars: ...] placeholders from a Dexter point instruction."""
    raw = str(text or "")
    if not _SCRUBBED_PLACEHOLDER_RE.search(raw):
        return raw, False
    cleaned = _SCRUBBED_PLACEHOLDER_RE.sub("the target", raw)
    cleaned = " ".join(cleaned.split())
    return cleaned, True


def decide_turn_thinking(
    *,
    turn: int,
    task: str = "",
    complexity: str = "simple",
    repeat_streak: int = 0,
    action_repeat_streak: int = 0,
    wait_streak: int = 0,
    force_reason: str | None = None,
    refused_streak: int = 0,
    last_turn_refused: bool = False,
    no_change_streak: int = 0,
    had_zoom: bool = False,
    steered: bool = False,
    last_turn_was_think: bool = False,
    think_budget: int = DYNAMIC_THINK_BUDGET,
) -> tuple[str, int, str]:
    """System 1 / System 2 router driven by strongly-typed GoalSpec.complexity & runtime signals (no NL regex)."""
    if steered:
        return ("think", think_budget, "voice_steer")
    if force_reason:
        return ("think", think_budget, force_reason)
    if refused_streak >= 1 or last_turn_refused:
        return ("think", think_budget, "refusal_recovery")
    if had_zoom:
        return ("think", think_budget, "inspect_zoom")
    # Soft triggers apply 1-turn cooldown after a System 2 turn to avoid consecutive S2 stalls.
    if not last_turn_was_think:
        if repeat_streak >= 1 or action_repeat_streak >= 1:
            return ("think", think_budget, "repeat_recovery")
        if wait_streak >= 2:
            return ("think", think_budget, "wait_streak")
        if no_change_streak >= 2:
            return ("think", think_budget, "no_screen_change")
    if turn == 1 and str(complexity or "simple").lower() == "complex":
        return ("think", think_budget, "complex_turn1")
    return ("fast", 0, "routine")


_PERSISTENT_DRAW_VERBS = frozenset({
    "box", "highlight", "circle", "ellipse", "line", "arrow",
    "stroke", "pen", "marker", "step", "label", "card", "text",
})


def map_draw_event(cmd, frame=None, *, default_keep: bool = False) -> dict | None:
    """Convert any Freefall draw/answer command (16 verbs + el_* variants) into a global-pixel HUD event."""
    from freefall import draw as ff_draw
    from freefall.act.mapping import Mapping

    if cmd is None or cmd.verb not in ff_draw.ALL_DRAW_VERBS:
        return None
    verb = ff_draw.base_verb(cmd.verb)
    a = dict(cmd.args)
    if cmd.verb in ff_draw.ELEMENT_DRAW_VERBS and isinstance(a.get("element"), dict):
        el = a["element"]
        ex, ey, ew, eh = float(el.get("x", 0)), float(el.get("y", 0)), float(el.get("w", 24)), float(el.get("h", 24))
        cx, cy = ex + ew / 2.0, ey + eh / 2.0
        if verb in ("box", "highlight", "ellipse"):
            a.update(x=ex, y=ey, w=max(2.0, ew), h=max(2.0, eh))
        elif verb == "circle":
            a.update(x=cx, y=cy, r=max(14.0, max(ew, eh) / 2.0))
        elif verb == "arrow":
            a.update(x1=max(0.0, cx - 64.0), y1=max(0.0, cy - 48.0), x2=cx, y2=cy)
        else:
            a.update(x=cx, y=cy)

    m = Mapping.for_frame(frame) if frame is not None else None

    def to_g(x, y):
        if m is None:
            return round(float(x), 1), round(float(y), 1)
        return m.to_global(float(x), float(y))

    def corner_g(x, y):
        if m is None:
            return round(float(x), 1), round(float(y), 1)
        gx = m.origin_x + float(x) * m.width_pt / max(1, m.shot_w)
        gy = m.origin_y + float(y) * m.height_pt / max(1, m.shot_h)
        return round(gx, 1), round(gy, 1)

    def scale_d(w, h):
        if m is None:
            return round(float(w), 1), round(float(h), 1)
        dw, dh = m.scale_delta(float(w), float(h))
        return round(dw, 1), round(dh, 1)

    def scale_r(r):
        sx, sy = scale_d(1.0, 1.0)
        return round(float(r) * (sx + sy) / 2.0, 1)

    if verb == "answer":
        text = str(a.get("text") or "").strip()[:4000]
        if not text:
            return None
        ev: dict = {"type": "answer", "text": text}
        if "x" in a and "y" in a:
            gx, gy = to_g(a["x"], a["y"])
            ev["x"], ev["y"] = gx, gy
            if isinstance(a.get("element"), dict):
                ew = max(2.0, float(a["element"].get("w", 24)))
                eh = max(2.0, float(a["element"].get("h", 24)))
                gw, gh = scale_d(ew, eh)
                ev["w"], ev["h"] = round(abs(gw), 1), round(abs(gh), 1)
        for opt in ("id", "color", "keep", "icon"):
            if opt in a:
                ev[opt] = a[opt]
        return ev

    mapped: dict = {}
    if verb in ("box", "highlight", "ellipse") or (verb == "erase" and "w" in a):
        gx, gy = corner_g(a["x"], a["y"])
        gw, gh = scale_d(a["w"], a["h"])
        mapped.update(x=gx, y=gy, w=max(2.0, gw), h=max(2.0, gh))
    elif verb == "circle":
        gx, gy = to_g(a["x"], a["y"])
        mapped.update(x=gx, y=gy, r=max(4.0, scale_r(a["r"])))
    elif verb in ("line", "arrow"):
        gx1, gy1 = to_g(a["x1"], a["y1"])
        gx2, gy2 = to_g(a["x2"], a["y2"])
        mapped.update(x1=gx1, y1=gy1, x2=gx2, y2=gy2)
    elif verb == "stroke":
        pts = [list(to_g(px, py)) for px, py in (a.get("pts") or ())]
        if len(pts) < 2:
            return None
        mapped["pts"] = pts
    elif verb in ("pen", "marker"):
        cx, cy = float(a["x"]), float(a["y"])
        pts = [list(to_g(cx, cy))]
        for dx, dy in (a.get("moves") or ()):
            cx += float(dx)
            cy += float(dy)
            pts.append(list(to_g(cx, cy)))
        if len(pts) < 2:
            return None
        mapped["pts"] = pts
    elif "x" in a and "y" in a:
        gx, gy = to_g(a["x"], a["y"])
        mapped.update(x=gx, y=gy)

    for opt in ("id", "label", "text", "n", "color", "width", "speed", "straight", "keep", "icon"):
        if opt in a:
            mapped[opt] = a[opt]
    if default_keep and verb in _PERSISTENT_DRAW_VERBS and "keep" not in mapped:
        mapped["keep"] = True
    return {"type": "draw", "verb": verb, "args": mapped}


_UNSTICK_VERBS = (
    "focus_window", "switch_window", "enter_dictation",
    "highlight", "ellipse", "inspect", "release", "answer", "double", "scroll",
    "marker", "stroke", "circle", "arrow", "press", "click", "point", "clear",
    "erase", "focus", "label", "move", "drag", "type", "hold", "wait", "done",
    "open", "copy", "task", "note", "card", "line", "step", "say", "box", "pen", "ink",
)
_UNSTICK_VERBS_SPACED = frozenset({
    "focus_window", "switch_window", "enter_dictation",
    "press", "click", "double", "move", "drag", "scroll", "type",
    "point", "done", "say", "wait", "focus", "inspect", "answer", "open",
})
_UNSTICK_VERB_RE = re.compile(
    r"^(" + "|".join(re.escape(v) for v in _UNSTICK_VERBS) + r")(?=$|[\s\"'#0-9(])",
    re.I,
)
_PRESS_GARBAGE_TAIL_RE = re.compile(r"^(?:computer_use|tool_call|function|<)", re.I)
_GLUED_OPT_RE = re.compile(
    r"\b(keep|left|right|middle|straight)(" + "|".join(re.escape(v) for v in _UNSTICK_VERBS) + r")(?=$|[\s\"'#0-9(])",
    re.I,
)


def _split_glued_opt_segment(seg: str) -> list[str]:
    """Split option-word glued verbs outside quotes, e.g. `circle 10 20 30 \"A\" keepcircle 40 50 30 \"B\"`."""
    s = seg.strip()
    if not s:
        return []
    in_q = False
    esc = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_q:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_q = False
        else:
            if ch == '"':
                in_q = True
            elif i > 0 and s[i - 1].isspace() and ch.isalpha():
                m = _GLUED_OPT_RE.match(s, i)
                if m:
                    cut = m.start(2)
                    head = s[:cut].strip()
                    tail = s[cut:].strip()
                    if head and tail:
                        return [head] + unstick_command_lines(tail)
        i += 1
    return [s]


def _split_glued_press_segment(seg: str) -> list[str]:
    """Repair glued `press <key><verb...>` or `press <key>computer_use ...` lines."""
    s = seg.strip()
    if not s or not s.lower().startswith("press "):
        return [s] if s else []
    rest = s[6:].strip()
    if not rest or rest.startswith("#"):
        return [s]
    from freefall.act.keys import parse_combo
    if parse_combo(rest) is not None:
        return [s]

    best_split: tuple[str, str, bool] | None = None
    for cut in range(len(rest), 0, -1):
        prefix = rest[:cut].rstrip()
        if not prefix or prefix != rest[:cut]:
            continue
        if parse_combo(prefix) is None:
            continue
        tail = rest[cut:].lstrip()
        if not tail:
            return [f"press {prefix}"]
        if _UNSTICK_VERB_RE.match(tail):
            best_split = (prefix, tail, True)
            break
        if _PRESS_GARBAGE_TAIL_RE.match(tail) and best_split is None:
            best_split = (prefix, "", False)

    if best_split is None:
        return [s]
    prefix, tail, has_cmd_tail = best_split
    out = [f"press {prefix}"]
    if has_cmd_tail and tail:
        out.extend(unstick_command_lines(tail))
    return out


def unstick_command_lines(line: str) -> list[str]:
    """Split glued commands on one line (both quote-glued and digit-glued) while preserving quoted text,
    and deduplicate identical segments produced on the same line."""
    s = (line or "").strip()
    if not s:
        return []
    segments: list[str] = []
    start = 0
    in_quote = False
    escaped = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if in_quote:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = False
                after_raw = s[i + 1:]
                after_l = after_raw.lstrip()
                if after_l:
                    m_v = _UNSTICK_VERB_RE.match(after_l)
                    if m_v:
                        verb_l = m_v.group(1).lower()
                        no_space = len(after_raw) == len(after_l)
                        if no_space or verb_l in _UNSTICK_VERBS_SPACED:
                            seg = s[start:i + 1].strip()
                            if seg:
                                segments.append(seg)
                            start = i + 1 + (len(after_raw) - len(after_l))
                            i = start
                            continue
        else:
            if ch == '"':
                in_quote = True
            elif ch.isdigit() and i + 1 < n and s[i + 1].isalpha():
                after_l = s[i + 1:]
                m_v = _UNSTICK_VERB_RE.match(after_l)
                if m_v:
                    seg = s[start:i + 1].strip()
                    if seg:
                        segments.append(seg)
                    start = i + 1
                    i = start
                    continue
        i += 1
    tail = s[start:].strip()
    if tail:
        segments.append(tail)

    raw_out: list[str] = []
    for seg in segments:
        for sub in _split_glued_opt_segment(seg):
            raw_out.extend(_split_glued_press_segment(sub))

    # Deduplicate consecutive identical idempotent glued commands on the same line
    # (e.g. `circle ...circle ...` or `inspect ...inspect ...`), while preserving repeated `press` / `click` / `scroll`
    _DEDUP_GLUED_VERBS = frozenset({
        "inspect", "circle", "box", "highlight", "ellipse", "line", "arrow",
        "label", "card", "text", "answer", "done", "focus_window", "switch_window",
    })
    out: list[str] = []
    for item in raw_out:
        s_item = item.strip()
        verb0 = s_item.split(None, 1)[0].lower() if s_item else ""
        if out and verb0 in _DEDUP_GLUED_VERBS and s_item == out[-1].strip():
            continue
        out.append(item)
    return out


def unstick_command_line(line: str) -> str:
    return "\n".join(unstick_command_lines(line))


def unwrap_tool_call_text(text: str) -> str:
    """Strip Qwen-style <tool_call><function=...> wrappers back into plain Freefall command lines."""
    if not text or not _XML_CALL_TRIGGER.search(text):
        return text
    cleaned = re.sub(r"</?tool_call\s*>", "\n", text, flags=re.I)

    def _replace_func(m: re.Match) -> str:
        head = m.group(1).strip().rstrip("/").strip()
        body = m.group(2)
        params: list[str] = []
        for pm in _XML_PARAM_TAG.finditer(body):
            pk = pm.group(1).strip().rstrip("/").strip()
            pv = pm.group(2).strip()
            if pv and pk.isidentifier():
                params.append(pv)
            elif pv:
                params.append(f"{pk} {pv}")
            elif pk:
                params.append(pk)
        if not params:
            leftover = re.sub(r"</?parameter\s*=?\s*", "", body, flags=re.I).strip()
            leftover = leftover.strip("/>").strip()
            if leftover:
                params.append(leftover)
        cmd = f"{head} {' '.join(params)}".strip() if params else head
        return f"\n{cmd}\n"

    cleaned = _XML_FUNC_BLOCK.sub(_replace_func, cleaned)
    cleaned = re.sub(r"<function=([^>\r\n]+)>?", r"\n\1\n", cleaned, flags=re.I)
    cleaned = re.sub(r"</?parameter=([^>\r\n]+)>?", r" \1 ", cleaned, flags=re.I)
    cleaned = re.sub(r"</?(?:tool_call|function|parameter)\s*>", "\n", cleaned, flags=re.I)
    lines = [ln.strip().rstrip("/").strip() for ln in cleaned.splitlines()]
    lines = [ln for ln in lines if ln]
    return ("\n".join(lines) + "\n") if lines else ""


async def sanitize_model_stream(stream):
    """Pass normal command streams through at 0 ms overhead; buffer & unwrap XML <tool_call> blocks."""
    buf = ""
    in_xml = False
    async for chunk in stream:
        if not chunk:
            continue
        if not in_xml and "<" not in chunk and not buf:
            yield chunk
            continue
        buf += chunk
        if not in_xml:
            if _XML_CALL_TRIGGER.search(buf):
                in_xml = True
            elif "<" in buf:
                tail = buf[buf.rfind("<"):]
                if len(tail) > 14 or "\n" in tail:
                    yield buf
                    buf = ""
                continue
            else:
                yield buf
                buf = ""
                continue
        if re.search(r"</(?:tool_call|function)\s*>", buf, re.I):
            last_end = 0
            for m in re.finditer(r"</(?:tool_call|function)\s*>", buf, re.I):
                last_end = m.end()
            ready, rest = buf[:last_end], buf[last_end:]
            unwrapped = unwrap_tool_call_text(ready)
            if unwrapped:
                yield unwrapped
            buf = rest
            in_xml = bool(_XML_CALL_TRIGGER.search(buf))
            if not in_xml and buf and "<" not in buf:
                yield buf
                buf = ""
    if buf:
        out = unwrap_tool_call_text(buf) if _XML_CALL_TRIGGER.search(buf) else buf
        if out:
            yield out

# Query only control metadata. Never read Name, Value, the window title, or text.
# Native omnibox class + browser process + no document ancestor are required.
FOCUS_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName UIAutomationClient, UIAutomationTypes
$e = [Windows.Automation.AutomationElement]::FocusedElement
if ($null -eq $e -or !$e.Current.HasKeyboardFocus -or !$e.Current.IsEnabled) { exit 0 }
$c = $e.Current
if ($c.IsPassword) { exit 0 }
$p = (Get-Process -Id $c.ProcessId -ErrorAction Stop).ProcessName.ToLowerInvariant()
$role = $c.ControlType.Id
$result = 'other'
if ($role -eq 50004 -or $role -eq 50003) { $result = 'field' }
if ($result -eq 'field' -and $p -in @('chrome','msedge') -and $c.ClassName -eq 'OmniboxViewViews') {
  $node = $e
  $walk = [Windows.Automation.TreeWalker]::RawViewWalker
  for ($i = 0; $i -lt 25; $i++) {
    $node = $walk.GetParent($node)
    if ($null -eq $node -or $node.Current.ControlType.Id -eq 50030) { break }
    if ($node.Current.ClassName -eq 'Chrome_WidgetWin_1' -and $node.Current.ProcessId -eq $c.ProcessId) {
      $result = 'browser-address'
      break
    }
  }
}
$rid = $e.GetRuntimeId()
if ($null -eq $rid -or $rid.Length -eq 0 -or !$e.Current.HasKeyboardFocus) { exit 0 }
@{kind=$result; pid=$c.ProcessId; runtime=@($rid)} | ConvertTo-Json -Compress
"""
ENCODED_FOCUS = base64.b64encode(FOCUS_SCRIPT.encode("utf-16-le")).decode("ascii")

# An allow-list of complete user requests, not keywords in page/model text.
def repo_read_task(task):
    s = re.sub(r"[\s，。！？,!?]", "", task.lower())
    return bool(re.fullmatch(r"(?:请|帮我|请帮我)?(?:进入|打开|看看|查看)(?:github(?:上|的)?)?(?:那个|这个)?"
                             r"(?:[a-z0-9][a-z0-9-]{0,38}(?:提交|贡献|创建)?的)?(?:仓库|库)"
                             r"(?:进去)?(?:然后|再)?(?:慢慢)?(?:往下翻|往下滚动|向下滚动|浏览|看看)?(?:我看看|给我看)?", s))


def repo_at(x, y):
    """Check foreground browser, origin and hit target through OS metadata; never clicks."""
    try:
        front = ctypes.windll.user32.GetForegroundWindow
        front.argtypes, front.restype = [], wintypes.HWND
        h = front()
        if not h:
            return None
        ps = Path(os.environ['SystemRoot']) / 'System32/WindowsPowerShell/v1.0/powershell.exe'
        probe = Path(__file__).with_name('github_read_probe.ps1')
        res = subprocess.run([str(ps), '-NoProfile','-NonInteractive','-Mta','-File',str(probe),
                              str(h),str(round(x)),str(round(y))],stdin=subprocess.DEVNULL,
                             capture_output=True,timeout=3.0,creationflags=subprocess.CREATE_NO_WINDOW,check=True)
        rec = json.loads(res.stdout)
        if front() != h or type(rec['doc']) is not bool:
            return None
        link, page = rec.get('link'), rec.get('page')
        if any(s is not None and not re.fullmatch('[A-F0-9]{64}', s) for s in (link,page)):
            return None
        return h, rec['doc'], link, page
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return None


def focus_probe():
    """Bounded local OS query, no screenshot or input event."""
    try:
        user32 = ctypes.windll.user32
        foreground = user32.GetForegroundWindow
        foreground.argtypes, foreground.restype = [], wintypes.HWND
        window_pid = user32.GetWindowThreadProcessId
        window_pid.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        window_pid.restype = wintypes.DWORD
        before = foreground()
        if not before:
            return None
        powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        proc = subprocess.run(
            [str(powershell), "-NoProfile", "-NonInteractive", "-Mta", "-EncodedCommand", ENCODED_FOCUS],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=1.8,
            creationflags=subprocess.CREATE_NO_WINDOW, check=True,
        )
        if not proc.stdout.strip() or before != foreground():
            return None
        item = json.loads(proc.stdout)
        pid = wintypes.DWORD()
        if not window_pid(before, ctypes.byref(pid)) or item["pid"] != pid.value:
            return None
        return (item["kind"], before, tuple(item["runtime"]))
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        return None


def marked_jpeg(source, at, quality):
    from PIL import ImageDraw
    from freefall.capture.gate import encode_jpeg

    image = source.convert("RGB")
    x, y = at
    draw = ImageDraw.Draw(image)
    draw.ellipse((x-13, y-13, x+13, y+13), outline=(22, 9, 11), width=5)
    draw.ellipse((x-12, y-12, x+12, y+12), outline=(255, 25, 42), width=3)
    return encode_jpeg(image, quality)


def mark_frame(frame):
    """Copy only for the model; the original frame stays unmarked."""
    jpeg = getattr(frame, "_titan_marked_jpeg", None)
    return replace(frame, jpeg=jpeg) if jpeg is not None else frame


def install(decline):
    from freefall import brain
    from freefall.act.mapping import Mapping
    from freefall.brain import loop
    from freefall.capture import backends as capture_backends
    from freefall.capture import capturer
    from freefall.capture import displays_win
    from freefall.capture import gate as capture_gate
    from freefall.providers.openai_compatible import OpenAICompatibleProvider
    from freefall.safety.gate import presses_return
    from freefall.point.dexter import (
        DexterPointer,
        OPEN_TIMEOUT_S,
        PointResult,
        PointerError,
        WARMUP_TIMEOUT_S,
        lit_bbox,
    )
    from freefall.point import wire as dexter_wire
    from freefall.point.gestures import Lane as DexterLane
    from freefall.point.wire import Rect as DexterRect
    from PIL import Image as _PILImage
    import time as _time
    import uuid as _uuid

    class PersistentDexterPointer(DexterPointer):
        """Reuse one WebSocket + negotiated view/warmup across `point` calls in the same run."""

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._ws = None
            self._ws_cfg = None
            self._ws_size = None
            self._ws_capture = None

        async def aclose(self) -> None:
            ws = self._ws
            self._ws = None
            self._ws_cfg = None
            self._ws_size = None
            self._ws_capture = None
            if ws is not None:
                try:
                    await ws.close()
                except Exception:
                    pass

        async def _ensure_warm(self, frame, img):
            size = (frame.width, frame.height)
            display = DexterRect(0, 0, *size)
            box = lit_bbox(img)
            if box is not None:
                bw, bh = box[2] - box[0], box[3] - box[1]
                # Only crop black-masked private windows; full-screen desktop keeps full display rect.
                wanted = DexterRect(box[0], box[1], bw, bh) if (bw * bh) < (0.85 * size[0] * size[1]) else display
            else:
                wanted = display
            if self._ws is not None and self._ws_size == size and self._ws_capture == wanted:
                return self._ws, self._ws_cfg, self._ws_capture
            await self.aclose()
            ws = await self._open()
            try:
                await ws.send(dexter_wire.config(self.package_version))
                _, cfg = await self._expect(ws, {"server_config"}, OPEN_TIMEOUT_S)
                if not cfg.image_on_every_capture or cfg.combine != "play_steps":
                    raise PointerError("this dexter-server does not serve a step model")
                await ws.send(dexter_wire.view(display, wanted))
                kind, value = await self._expect(ws, {"view_set", "view_refused"}, OPEN_TIMEOUT_S)
                if kind == "view_refused" and wanted != display:
                    await ws.send(dexter_wire.view(display, display))
                    kind, value = await self._expect(ws, {"view_set", "view_refused"}, OPEN_TIMEOUT_S)
                if kind == "view_refused":
                    raise PointerError(f"dexter-server refused the {size[0]}x{size[1]} frame: {value}")
                capture = value
                if capture.x < 0 or capture.y < 0 or capture.x + capture.w > size[0] or capture.y + capture.h > size[1]:
                    raise PointerError(f"dexter-server set a view {capture} outside the {size[0]}x{size[1]} frame")
                cursor0 = (capture.x + capture.w // 2, capture.y + capture.h // 2)
                await ws.send(dexter_wire.warmup(self._encode(img, capture, cursor0)))
                await self._expect(ws, {"warmup_done"}, WARMUP_TIMEOUT_S)
            except Exception:
                try:
                    await ws.close()
                except Exception:
                    pass
                raise
            self._ws = ws
            self._ws_cfg = cfg
            self._ws_size = size
            self._ws_capture = capture
            return ws, cfg, capture

        async def point(self, instruction, *, frames, dispatch, should_stop=lambda: False, stop_after_press=False):
            self._stop_after_press = stop_after_press
            if not instruction.strip():
                return PointResult("error", "empty instruction")
            t_start = _time.perf_counter()
            frame = frames.newest()
            if frame is None:
                return PointResult("error", "no frame")
            try:
                img = self._source(frame)
            except Exception as exc:
                return PointResult("error", f"frame guard: {exc}")

            for attempt in range(2):
                reused = self._ws is not None
                try:
                    ws, cfg, capture = await self._ensure_warm(frame, img)
                    sid = "ff_" + _uuid.uuid4().hex[:20]
                    await ws.send(dexter_wire.session("session_begin", sid))
                    await self._expect(ws, {"session_ready"}, OPEN_TIMEOUT_S)
                except Exception as exc:
                    await self.aclose()
                    if reused and attempt == 0:
                        continue
                    if isinstance(exc, (PointerError, dexter_wire.WireError)):
                        return PointResult("error", str(exc)[:300])
                    return PointResult("error", f"cannot reach dexter-server at {self.url}: {type(exc).__name__}")

                lane = DexterLane(capture, cursor=(capture.x + capture.w // 2, capture.y + capture.h // 2))
                result = PointResult("timeout", capture=capture)
                result.setup_ms = (_time.perf_counter() - t_start) * 1000
                keep_alive = False
                try:
                    await self._play(ws, sid, cfg, instruction, frames, frame, img, lane, dispatch, should_stop, result)
                    keep_alive = True
                except (PointerError, dexter_wire.WireError) as exc:
                    return PointResult("error", str(exc)[:300])
                except (OSError, TimeoutError) as exc:
                    return PointResult("error", f"dexter-server connection: {type(exc).__name__}")
                except Exception as exc:
                    return PointResult("error", f"dexter-server: {type(exc).__name__}: {str(exc)[:200]}")
                finally:
                    result.lines = list(lane.sent)
                    if keep_alive:
                        try:
                            await ws.send(dexter_wire.session("session_end", sid))
                            await self._expect(ws, {"session_ended"}, 2.0)
                        except Exception:
                            await self.aclose()
                    else:
                        await self.aclose()
                return result
            return PointResult("error", "dexter-server reconnect failed")

    def sharp_downscale(img, max_edge):
        tw, th = capture_gate.fit_size(img.width, img.height, max_edge)
        if (tw, th) == img.size:
            return img
        if img.width >= tw * 2 and img.height >= th * 2 and (img.width % tw == 0) and (img.height % th == 0):
            return img.resize((tw, th), _PILImage.Resampling.BOX)
        return img.resize((tw, th), _PILImage.Resampling.LANCZOS)

    capture_gate.downscale = sharp_downscale
    capture_backends.downscale = sharp_downscale

    if not getattr(capture_backends.make_backend, "_titan_dxgi_wrapped", False):
        original_make_backend = capture_backends.make_backend

        def make_backend_with_dxgi(prefer: str = "auto", exclude_bundle_ids: list[str] | None = None):
            if os.name == "nt" and not exclude_bundle_ids and prefer in ("auto", "dxgi"):
                dxgi_mod = _load_dxgi_module()
                if dxgi_mod is not None and (prefer == "dxgi" or dxgi_mod.dxgi_capture_enabled()):
                    try:
                        return dxgi_mod.DXGIBackend()
                    except Exception:
                        if prefer == "dxgi":
                            raise
            return original_make_backend(prefer, exclude_bundle_ids)

        make_backend_with_dxgi._titan_dxgi_wrapped = True
        capture_backends.make_backend = make_backend_with_dxgi

    class CursorCapturer(capturer.Capturer):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            if self.backend.name not in ("mss", "dxgi"):
                return
            grab, push = self.backend.grab, self.ring.push
            pointer, raw = None, None

            def sampled_grab(*a, **kw):
                nonlocal pointer, raw
                try:
                    pointer = displays_win.cursor_position()
                except Exception:
                    pointer = None
                raw = grab(*a, **kw)
                return raw

            def annotated_push(frame):
                nonlocal raw
                try:
                    if pointer is not None and (at := Mapping.for_frame(frame).to_shot(*pointer)) is not None:
                        frame._titan_marked_jpeg = marked_jpeg(raw, at, self.jpeg_quality)
                        frame.meta[RING_KEY] = at
                finally:
                    raw = None
                return push(frame)

            self.backend.grab = sampled_grab
            self.ring.push = annotated_push

        def stop(self) -> None:
            super().stop()
            if hasattr(self.backend, "close"):
                try:
                    self.backend.close()
                except Exception:
                    pass

    class FocusBrain(brain.Brain):
        _focus_recovery_used = False
        _skip_reply_tail = False
        _unknown_enter = False
        _accepted_focus = None
        _repo_recovery = None
        _newer_after = None
        _repo_click_site = None
        _repo_first_reject = False
        _repo_revalidate = None
        _repo_confirmed_page = False

        def __init__(self, *args, **kwargs):
            cfg_obj = kwargs.get("config")
            is_guide = bool(getattr(cfg_obj, "guide", False))
            if kwargs.get("pointer") is None and not is_guide:
                ptr_spec = os.environ.get("FREEFALL_POINTER", "").strip()
                if ptr_spec and ptr_spec.lower() not in ("off", "none"):
                    from freefall.config import load_config
                    from freefall.point import get_pointer
                    titan_cfg_path = Path(__file__).with_name("freefall_titan.toml")
                    pcfg = load_config(str(titan_cfg_path) if titan_cfg_path.is_file() else None)
                    base_ptr = get_pointer(ptr_spec, pcfg)
                    if isinstance(base_ptr, DexterPointer) and not isinstance(base_ptr, PersistentDexterPointer):
                        max_s = float(base_ptr.max_seconds)
                        if os.environ.get("TITAN_VOICE_STOP", "").strip():
                            max_s = min(max_s, DEXTER_VOICE_MAX_SECONDS)
                        base_ptr = PersistentDexterPointer(
                            base_ptr.url,
                            key=base_ptr.key,
                            max_seconds=max_s,
                            guard=base_ptr.guard,
                            draw_cursor=base_ptr.draw_cursor,
                            package_version=base_ptr.package_version,
                            max_presses=base_ptr.max_presses,
                            max_scrolls=base_ptr.max_scrolls,
                        )
                    kwargs["pointer"] = base_ptr
            if kwargs.get("elements") is None and not is_guide and _uia_enabled():
                uia_mod = _load_uia_module()
                if uia_mod is not None:
                    kwargs["elements"] = uia_mod.WindowsElementStore(uia_mod.UiaProbeClient(), owns_probe=True)
            super().__init__(*args, **kwargs)
            self._milestones = []
            self._no_change_streak = 0
            self._last_ring_changes = None
            self._last_turn_refused = False
            self._steered_pending = False
            self._steer_offset = 0
            self._hud_pub = None
            self._hud_cursor_launched = False
            self._hud_cached_pct = 0
            self._prev_turn_hotkeys = set()
            self._cur_turn_hotkeys = set()
            self._prev_turn_inspect_sigs = set()
            self._cur_turn_inspect_sigs = set()
            self._seen_draw_sigs = set()
            self._cur_turn_sigs = []
            self._last_turn_sig = None
            self._action_repeat_streak = 0
            self._point_repeat_streak = 0
            self._wait_streak = 0
            self._force_think_reason = None
            self._last_turn_was_think = False
            self._mouse_jitter_anchor = None
            self._shared_hud_pub = None
            self._keep_pointer_open = False
            self._goal_spec = None
            self._goal_type = "act"
            self._goal_complexity = "simple"
            self._prev_task_hint = ""
            self._appended_goals = []
            self._handover_mode = None
            self._orig_task = ""
            self._turn_draw_anchor = None
            self._turn_cursor_anchor = None
            self._turn_fg_rect = None
            if self.elements is not None and hasattr(self.elements, "set_change_seq_source"):
                self.elements.set_change_seq_source(lambda: getattr(self.ring, "changes", None))
            # Foreground single-task run should not be polluted by historical [queued] tasks in tasks.sqlite.
            if self.tasks is not None and not is_guide:
                self.tasks.summary = lambda: ""

        def _sync_mouse_anchor(self) -> None:
            try:
                self._mouse_jitter_anchor = displays_win.cursor_position()
            except Exception:
                self._mouse_jitter_anchor = None

        def interrupt(self, reason="user input", keycode=None, at=None):
            """Zero startup blind spot: filter optical micro-jitter (< 60 px) purely by displacement vector;
            any intentional human move >= 60 px or any key/click/scroll interrupts immediately at any time."""
            if reason == "user mouse_move":
                pos = None
                try:
                    pos = displays_win.cursor_position()
                except Exception:
                    pos = None
                if pos is not None:
                    if self._mouse_jitter_anchor is None:
                        self._mouse_jitter_anchor = pos
                        return
                    dx = pos[0] - self._mouse_jitter_anchor[0]
                    dy = pos[1] - self._mouse_jitter_anchor[1]
                    if (dx * dx + dy * dy) < (MOUSE_JITTER_MIN_PX * MOUSE_JITTER_MIN_PX):
                        return
                    self._mouse_jitter_anchor = pos
            elif reason.startswith("user") or reason == "voice_steer":
                self._mouse_jitter_anchor = None
            return super().interrupt(reason, keycode=keycode, at=at)

        def _sync_open_windows_hint(self, windows):
            self.hints = [h for h in self.hints if not h.startswith(OPEN_WINDOWS_PREFIX)]
            line = format_open_windows_hint(windows)
            if line:
                self.hints.append(line)

        def _record_milestone(self, label):
            if not label:
                return
            if self._milestones and self._milestones[-1] == label:
                return
            if label in self._milestones:
                self._milestones.remove(label)
            self._milestones.append(label)
            if len(self._milestones) > 10:
                del self._milestones[:-10]

        def _sync_milestone_hint(self):
            self.hints = [h for h in self.hints if not h.startswith(MILESTONE_PREFIX)]
            if self._milestones:
                self.hints.append(MILESTONE_PREFIX + " -> ".join(self._milestones))

        def _capture_cmd_milestone(self, cmd, timing):
            if timing.extra.get("skipped") or timing.extra.get("verdict") == "deny" or timing.extra.get("error"):
                return
            v, a = cmd.verb, cmd.args
            if v == "press":
                ks = set(a.get("keys") or ())
                if ks == {"control", "t"}:
                    self._record_milestone("opened new browser tab (ctrl+t)")
                elif ks == {"control", "l"}:
                    self._record_milestone("focused address bar (ctrl+l)")
                elif ks == {"cmd", "d"}:
                    self._record_milestone("switched to desktop (win+d)")
            elif v == "type":
                from freefall.typed_text import placeholder
                value = a.get("text") or ""
                if not placeholder(value).endswith(": text]"):
                    self._record_milestone("typed a protected value")
                    return
                txt = value.strip().replace("\n", " ")
                if txt:
                    # Upstream scrubs complete typed values, not a truncated prefix.
                    snippet = txt if len(txt) <= 48 and txt == value else placeholder(value)
                    self._record_milestone(f'typed "{snippet}"')

        async def _point(self, cmd, timing, frame):
            raw_instr = (cmd.args.get("text") or "").strip()
            clean_instr, had_placeholder = sanitize_point_instruction(raw_instr)
            if had_placeholder:
                cmd = replace(cmd, args={**cmd.args, "text": clean_instr})
                self.feedback.append(
                    "Do not put [typed ...] placeholders inside point instructions; name the visible target text or UI control directly."
                )
            sig = action_repeat_signature(cmd)
            if sig is not None and sig == self._last_turn_sig and self._point_repeat_streak >= 2:
                timing.extra["skipped"] = True
                timing.extra["verdict"] = "deny"
                self._not_run(cmd)
                self._finish_timing(timing)
                self._force_think_reason = "point_repeat_guard"
                self.feedback.append(
                    f'Blocked repeated point "{clean_instr[:60]}": Dexter already attempted this target twice without completing the task. '
                    "Inspect the current screenshot and try a direct click X Y, keyboard shortcut, or a different control."
                )
                self.print(f'[重复拦截] 已阻止连续第 3 次重复 point "{clean_instr[:48]}"，下轮升档 System 2')
                return
            if sig is not None:
                self._cur_turn_sigs.append(sig)
            before_len = len(self.confirmed)
            backend = getattr(getattr(self, "executor", None), "backend", None)
            prev_bypass = getattr(backend, "_titan_bypass_smooth", False) if backend is not None else False
            if backend is not None:
                backend._titan_bypass_smooth = True
            if not self.cfg.dry_run and not self._hud_cursor_launched:
                pos = self._turn_cursor_anchor
                if pos is not None and len(pos) == 2:
                    self._hud_cursor_launched = True
                    self._hud_emit({"type": "cursor", "action": "launch", "x": pos[0], "y": pos[1], "label": "Dexter", "sync": True})
            try:
                return await super()._point(cmd, timing, frame)
            finally:
                if backend is not None:
                    backend._titan_bypass_smooth = prev_bypass
                # Collapse verbose Dexter micro move/click sub-actions into the single point summary
                # so confirmed[-12:] is never wiped by one pointer call.
                if len(self.confirmed) > before_len + 1:
                    del self.confirmed[before_len:-1]
                lp = getattr(self, "last_point", None)
                if lp is not None and getattr(lp, "status", None) in ("done", "pressed"):
                    instr = clean_instr[:56]
                    if instr:
                        self._record_milestone(f'point ok: "{instr}"')
                elif lp is not None and getattr(lp, "status", None) in ("timeout", "impossible"):
                    self._force_think_reason = f"pointer_{lp.status}"
                if not self.cfg.dry_run:
                    self._sync_mouse_anchor()

        def _hud_emit(self, event: dict) -> None:
            pub = getattr(self, "_hud_pub", None)
            if pub is not None:
                pub.publish(event)

        def _hud_pre_dispatch(self, cmd, frame, *, override_xy: tuple[float, float] | None = None) -> None:
            """Notify HUD BEFORE real OS mouse movement/click in live mode so 2x cursor locks 1:1 with 0 ms lag."""
            if self.cfg.dry_run:
                return
            pub = getattr(self, "_hud_pub", None)
            if pub is None or not pub.enabled or frame is None:
                return
            v, a = cmd.verb, cmd.args
            if override_xy is not None:
                gx, gy = Mapping.for_frame(frame).to_global(override_xy[0], override_xy[1])
                label = v
            elif v in ("move", "click", "double", "drag", "scroll"):
                x = a.get("x", a.get("x2", a.get("x1")))
                y = a.get("y", a.get("y2", a.get("y1")))
                if x is None or y is None:
                    return
                gx, gy = Mapping.for_frame(frame).to_global(x, y)
                label = f"{v} {int(x)},{int(y)}" if v in ("click", "double") else ""
            else:
                return
            if not self._hud_cursor_launched:
                self._hud_cursor_launched = True
                pub.publish({"type": "cursor", "action": "launch", "x": gx, "y": gy, "label": label or v, "sync": True})
            else:
                pub.publish({"type": "cursor", "action": "move", "x": gx, "y": gy, "label": label, "sync": True})

        def _hud_publish_cmd(self, cmd, timing, frame) -> None:
            pub = getattr(self, "_hud_pub", None)
            if pub is None or not pub.enabled:
                return
            if timing.extra.get("skipped") or timing.extra.get("verdict") == "deny" or timing.extra.get("error"):
                return
            v, a = cmd.verb, cmd.args
            sync_os = not self.cfg.dry_run
            if v in ("move", "click", "double", "drag", "scroll") and frame is not None:
                x = a.get("x", a.get("x2", a.get("x1")))
                y = a.get("y", a.get("y2", a.get("y1")))
                if x is not None and y is not None:
                    gx, gy = Mapping.for_frame(frame).to_global(x, y)
                    if not self._hud_cursor_launched:
                        self._hud_cursor_launched = True
                        pub.publish({"type": "cursor", "action": "launch", "x": gx, "y": gy, "label": v, "sync": sync_os})
                    if v in ("click", "double"):
                        pub.publish({
                            "type": "cursor",
                            "action": "click",
                            "x": gx,
                            "y": gy,
                            "button": a.get("button", "left"),
                            "label": f"{v} {int(x)},{int(y)}",
                            "sync": sync_os,
                        })
                    elif not sync_os:
                        pub.publish({"type": "cursor", "action": "move", "x": gx, "y": gy, "label": "", "sync": False})
            elif v == "say" and a.get("text"):
                say_text = str(a.get("text")).strip()
                if say_text:
                    pub.publish({"type": "notice", "level": "info", "title": "桌面助手", "detail": say_text[:240], "ttl_ms": 5000})
                    if len(say_text) > 120:
                        ev_say: dict = {"type": "answer", "text": say_text[:4000], "title": "桌面助手回复"}
                        anc = resolve_answer_anchor(
                            draw_anchor=self._turn_draw_anchor,
                            cursor_pos=self._turn_cursor_anchor,
                            fg_rect=self._turn_fg_rect,
                        )
                        if anc is not None:
                            ev_say.update(x=anc[0], y=anc[1], w=anc[2], h=anc[3])
                        pub.publish(ev_say)
            else:
                auto_keep = bool(
                    getattr(self, "_goal_type", "act") == "annotate"
                    or _PERSISTENT_DRAW_TASK_RE.search(getattr(self, "_orig_task", "") or "")
                    or _PERSISTENT_DRAW_TASK_RE.search(getattr(self, "task", "") or "")
                )
                draw_ev = map_draw_event(cmd, frame, default_keep=auto_keep)
                if draw_ev is not None:
                    if draw_ev.get("type") == "draw":
                        if draw_ev.get("verb") in ("clear", "erase"):
                            self._seen_draw_sigs.clear()
                        da = _extract_draw_anchor(draw_ev)
                        if da is not None:
                            self._turn_draw_anchor = da
                            ctx = getattr(self.provider, "_titan_answer_ctx", None)
                            if isinstance(ctx, dict):
                                ctx["draw_anchor"] = da
                    elif draw_ev.get("type") == "answer" and ("x" not in draw_ev or "y" not in draw_ev):
                        anc = resolve_answer_anchor(
                            draw_anchor=self._turn_draw_anchor,
                            cursor_pos=self._turn_cursor_anchor,
                            fg_rect=self._turn_fg_rect,
                        )
                        if anc is not None:
                            draw_ev.update(x=anc[0], y=anc[1], w=anc[2], h=anc[3])
                    pub.publish(draw_ev)

        def _apply_goal_spec(self, spec_obj) -> None:
            if spec_obj is None:
                return
            if isinstance(spec_obj, dict):
                gt = str(spec_obj.get("goal_type") or "").strip().lower()
                cx = str(spec_obj.get("complexity") or "").strip().lower()
            else:
                gt = str(getattr(spec_obj, "goal_type", "") or "").strip().lower()
                cx = str(getattr(spec_obj, "complexity", "") or "").strip().lower()
            if gt in ("act", "annotate", "answer", "dictate"):
                self._goal_type = gt
            if cx in ("simple", "complex"):
                self._goal_complexity = cx

        def _queue_appended_goal(self, new_text: str, goal_spec=None) -> None:
            """Non-preemptive Append semantics: queue follow-up GoalSpec without interrupting current turn."""
            new_text = " ".join(str(new_text or "").split()).strip()
            if not new_text:
                return
            self._appended_goals.append((new_text, goal_spec))
            self.transcript.append(new_text)
            self._record_milestone(f'queued follow-up -> "{new_text[:48]}"')
            self.print(f"[追加/Append] 已入队后续目标（不打断当前步）-> {new_text}")
            self._hud_emit({
                "type": "notice",
                "level": "info",
                "title": "已追加后续任务",
                "detail": new_text[:100],
                "ttl_ms": 2600,
            })

        def _apply_voice_steer(self, new_text: str, goal_spec=None) -> None:
            new_text = " ".join(str(new_text or "").split()).strip()
            if not new_text:
                return
            orig = getattr(self, "_orig_task", "") or ""
            self.task = new_text
            if goal_spec is not None:
                self._apply_goal_spec(goal_spec)
            self.transcript.append(new_text)
            ctx_note = (
                f" (Original multi-step task for context if still unfinished: {orig!r}.)"
                if (orig and orig != new_text and len(new_text) <= 24 and len(orig) > len(new_text) + 10)
                else ""
            )
            self.feedback.append(
                f"The user redirected the task mid-flight: {new_text!r}.{ctx_note} "
                "Keep already-completed Progress milestones and continue directly from the current screen with the updated goal."
            )
            self._steered_pending = True
            self._repeat_streak = 0
            self._no_change_streak = 0
            self._action_repeat_streak = 0
            self._point_repeat_streak = 0
            self._wait_streak = 0
            self._prev_turn_hotkeys = set()
            self._prev_turn_inspect_sigs = set()
            self._seen_draw_sigs = set()
            self._last_turn_sig = None
            self._force_think_reason = None
            self._record_milestone(f'voice steered -> "{new_text[:48]}"')
            self.print(f"[改口/Steering] 热转向 -> {new_text}")
            self._hud_emit({
                "type": "state",
                "phase": "steered",
                "title": "热转向：" + new_text[:26],
                "mode": "preview" if self.cfg.dry_run else "live",
                "route": "think",
                "cached_pct": self._hud_cached_pct,
            })
            self._hud_emit({"type": "chime", "kind": "steer"})
            # Non-'user' reason: releases held input & aborts stale turn immediately without 2s takeover sleep.
            self.interrupt("voice_steer")

        def apply_external_steer(self, new_text: str, mode: str = "interrupt", goal_spec=None) -> None:
            """In-memory steer/append entry for the persistent HotBrainWorker (<2 ms latency, zero file polling)."""
            if str(mode or "interrupt").lower() == "append":
                self._queue_appended_goal(new_text, goal_spec=goal_spec)
            else:
                self._apply_voice_steer(new_text, goal_spec=goal_spec)

        def apply_external_stop(self, reason: str = "voice session stopped") -> None:
            """In-memory stop entry for the persistent HotBrainWorker."""
            self.killswitch.trigger(reason)
            self.executor.release_all()

        async def run(self, task):
            self._orig_task = " ".join(str(task or "").split()).strip()
            self._hud_pub = None
            owns_hud_pub = False
            self._last_turn_was_think = False
            self._sync_mouse_anchor()
            self._goal_type = "act"
            self._goal_complexity = "simple"
            if self._goal_spec is not None:
                self._apply_goal_spec(self._goal_spec)
            elif os.environ.get("TITAN_GOAL_SPEC", "").strip():
                try:
                    self._apply_goal_spec(json.loads(os.environ["TITAN_GOAL_SPEC"]))
                except ValueError:
                    pass
            self._appended_goals = list(getattr(self, "_appended_goals", ()))
            self._handover_mode = None
            prev_hint = (getattr(self, "_prev_task_hint", "") or os.environ.get("TITAN_PREV_TASK", "")).strip()
            self.hints = [h for h in self.hints if not h.startswith(PREV_TASK_PREFIX)]
            if prev_hint:
                self.hints.append(PREV_TASK_PREFIX + prev_hint[:240])
            if self._shared_hud_pub is not None:
                self._hud_pub = self._shared_hud_pub
            else:
                try:
                    self._hud_pub = _load_hud_publisher()
                    owns_hud_pub = self._hud_pub is not None
                    if self._hud_pub is not None:
                        self.print(f"[HUD] 已接入本地浮窗事件通道 (127.0.0.1:{self._hud_pub.port})")
                except Exception as exc:
                    self.print(f"[HUD/警告] 未能接入本地浮窗通道: {type(exc).__name__}: {exc}")
                    self._hud_pub = None
            self.provider._titan_hud_pub = self._hud_pub
            self._hud_cursor_launched = False
            self._hud_cached_pct = 0
            self._prev_turn_inspect_sigs = set()
            self._seen_draw_sigs = set()
            if self._hud_pub is not None and not self.cfg.guide:
                # Clear stale persistent annotations from any previous task cleanly
                self._hud_emit({"type": "draw", "verb": "clear", "args": {}})
            flag = os.environ.get("TITAN_VOICE_STOP")
            monitor = None
            if flag:
                stop = Path(flag).resolve()
                if (stop.parent.parent != Path(__file__).resolve().parents[1]/"runs"
                        or not stop.parent.name.startswith("voice-") or stop.name != "stop"):
                    raise ValueError("Invalid voice session directory")
                steer_file = stop.with_name("steer.jsonl")
                self._steer_offset = 0
                def _poll_steer():
                    if not steer_file.exists():
                        return []
                    try:
                        data = steer_file.read_bytes()
                    except OSError:
                        return []
                    if len(data) <= self._steer_offset:
                        return []
                    chunk = data[self._steer_offset:]
                    nl = chunk.rfind(b"\n")
                    if nl < 0:
                        return []
                    self._steer_offset += nl + 1
                    out = []
                    for raw_line in chunk[:nl + 1].decode("utf-8", "replace").splitlines():
                        raw_line = raw_line.strip()
                        if not raw_line:
                            continue
                        try:
                            obj = json.loads(raw_line)
                            txt = obj.get("text") if isinstance(obj, dict) else None
                            mode = str(obj.get("mode") or "interrupt").lower() if isinstance(obj, dict) else "interrupt"
                            gspec = obj.get("goal_spec") if isinstance(obj, dict) else None
                            if isinstance(txt, str) and txt.strip():
                                out.append((mode, txt.strip(), gspec))
                        except ValueError:
                            continue
                    return out
                async def watch_stop():
                    while not stop.exists() and stop.parent.is_dir():
                        for mode, txt, gspec in _poll_steer():
                            if mode == "append":
                                self._queue_appended_goal(txt, goal_spec=gspec)
                            else:
                                self._apply_voice_steer(txt, goal_spec=gspec)
                        await asyncio.sleep(.04)
                    self.killswitch.trigger("voice session stopped")
                    self.executor.release_all()
                if stop.exists() or not stop.parent.is_dir():
                    self.killswitch.trigger("voice session stopped")
                monitor = asyncio.create_task(watch_stop())
            try:
                result = await super().run(task)
                if flag:
                    stop.with_name("status").write_text(result.status, encoding="ascii")
                    summary = " ".join(str(getattr(result, "summary", "") or "").split())[:600]
                    if summary:
                        stop.with_name("summary").write_text(summary, encoding="utf-8")
                    if self._handover_mode:
                        stop.with_name("handover").write_text(self._handover_mode, encoding="ascii")
                return result
            finally:
                self._appended_goals = []
                self.provider._titan_hud_pub = None
                self.provider._titan_answer_ctx = None
                if self._hud_cursor_launched:
                    self._hud_emit({"type": "cursor", "action": "home"})
                    self._hud_cursor_launched = False
                if owns_hud_pub and self._hud_pub is not None:
                    self._hud_pub.close()
                self._hud_pub = None
                if monitor:
                    monitor.cancel()
                    await asyncio.gather(monitor, return_exceptions=True)
                ptr = getattr(self, "pointer", None)
                if not self._keep_pointer_open and ptr is not None and hasattr(ptr, "aclose"):
                    await ptr.aclose()
                els = getattr(self, "elements", None)
                if els is not None and hasattr(els, "aclose"):
                    await els.aclose()

        def reads_tables(self):
            # Local Windows UIA is an advisory table (helps Qwen4 emit #N), NOT a macOS app-scoped
            # client reporting per-keystroke client_focus(). Keep reads_tables() False in unlocked mode
            # so transient el=0 frames (loading pages) or `press return` after `ctrl+l` never trigger
            # Background-mode fail-closed `blind` forced confirmations that abort voice tasks.
            if self._fast_unlocked_mode():
                return False
            return super().reads_tables()

        def _draw_only_done(self):
            # Driven purely by strongly-typed GoalSpec.goal_type from IntentRouter (zero NL regexes).
            if getattr(self, "_goal_type", "act") == "annotate":
                return False
            if getattr(self, "_goal_type", "act") == "answer" and getattr(self, "_spoke", False):
                return False
            return super()._draw_only_done()

        def _fast_unlocked_mode(self):
            gate = getattr(self, "gate", None)
            if gate is None:
                return False
            return (not getattr(gate, "confirmations", True)) or getattr(gate, "mode", "") == "off"

        def _cursor_px(self, frame):
            return frame.meta.get(RING_KEY)

        async def _ask_terminal(self, confirm, cmd, verdict):
            # Native prompts need the brain's takeover suppression and refocus.
            if confirm is decline and not verdict.force:
                if (self._repo_click_site is not None and cmd.verb == 'click'
                        and verdict.action == 'confirm' and verdict.backend == 'local'
                        and verdict.risk is not None and verdict.reason.startswith('risk ')):
                    self._repo_first_reject = await asyncio.to_thread(repo_at,*self._repo_click_site)
                return await confirm(cmd, verdict)
            return await super()._ask_terminal(confirm, cmd, verdict)

        async def _turn(self, turn):
            self._skip_reply_tail = False
            self._cur_turn_hotkeys = set()
            self._cur_turn_inspect_sigs = set()
            self._cur_turn_sigs = []
            self._turn_draw_anchor = None
            try:
                self._turn_cursor_anchor = displays_win.cursor_position()
            except Exception:
                self._turn_cursor_anchor = None
            self._turn_fg_rect = _fg_window_phys_rect()
            had_zoom = bool(getattr(self, "extra_images", None))
            cur_changes = getattr(self.ring, "changes", None)
            if turn > 1 and cur_changes is not None and self._last_ring_changes is not None:
                if cur_changes == self._last_ring_changes:
                    self._no_change_streak += 1
                else:
                    self._no_change_streak = 0
            self._last_ring_changes = cur_changes
            force_reason = self._force_think_reason
            self._force_think_reason = None
            if dynamic_think_enabled():
                route = decide_turn_thinking(
                    turn=turn,
                    task=getattr(self, "task", "") or "",
                    complexity=getattr(self, "_goal_complexity", "simple"),
                    repeat_streak=getattr(self, "_repeat_streak", 0),
                    action_repeat_streak=self._action_repeat_streak,
                    wait_streak=self._wait_streak,
                    force_reason=force_reason,
                    refused_streak=getattr(self, "_refused_streak", 0),
                    last_turn_refused=self._last_turn_refused,
                    no_change_streak=self._no_change_streak,
                    had_zoom=had_zoom,
                    steered=self._steered_pending,
                    last_turn_was_think=self._last_turn_was_think,
                )
                self._steered_pending = False
                self._last_turn_was_think = (route[0] == "think")
                self.provider._titan_turn_route = route
                self.print(f"[路由] turn {turn}: {route[0]} (budget={route[1]}, {route[2]})")
                tlabel = " ".join((getattr(self, "task", "") or "").split())[:26]
                voice_src = os.environ.get("TITAN_VOICE_SOURCE", "").strip()
                pill_title = f"精听·{tlabel[:22]}" if (voice_src == "qwen_asr" and tlabel) else (tlabel or f"第 {turn} 轮执行中")
                self._hud_emit({
                    "type": "state",
                    "phase": "working",
                    "title": pill_title,
                    "mode": "preview" if self.cfg.dry_run else "live",
                    "route": route[0],
                    "cached_pct": self._hud_cached_pct,
                })
            else:
                self.provider._titan_turn_route = None
                self._last_turn_was_think = False
            if not self.cfg.guide:
                newest_f = self.ring.newest()
                if newest_f is None:
                    newest_f = await self.ring.wait_first(timeout=2.0)
                els = getattr(self, "elements", None)
                if els is not None and hasattr(els, "refresh_for_frame") and newest_f is not None:
                    wins, tbl = await asyncio.gather(
                        asyncio.to_thread(enum_visible_windows, 10),
                        els.refresh_for_frame(newest_f, change_seq=cur_changes),
                    )
                    self._sync_open_windows_hint(wins)
                    if tbl is not None:
                        if getattr(els, "last_cache_hit", False):
                            self.print(f"[UIA] el={len(tbl)} (cache-hit, 0 ms)")
                        else:
                            scan_ms = getattr(getattr(els, "probe", None), "last_scan_ms", 0)
                            self.print(f"[UIA] el={len(tbl)} ({scan_ms} ms)")
                else:
                    wins = await asyncio.to_thread(enum_visible_windows, 10)
                    self._sync_open_windows_hint(wins)
                front_admin = next((w for w in wins if w.get("front") and _is_window_uipi_blocked(w)), None)
                if front_admin is not None:
                    self.feedback.append(
                        f"WARNING: The current foreground window {front_admin['title']!r} is an elevated Administrator window ([ADMIN/不可控]). "
                        "Windows UIPI silently drops clicks/typing into it. Switch to a controllable window via `focus_window` or open a normal window via `press win+r`."
                    )
            if self._newer_after is not None:
                stamp, self._newer_after = self._newer_after, None
                fresh = await self.ring.wait_for(lambda f: f.t > stamp, timeout=3.5)
                if fresh is None or self._stopping():
                    if not self._stopping(): self.killswitch.trigger('GitHub 阅读：未取得拒绝后的新画面，已停止')
                    return 0, True
            recovering = self._repo_recovery is not None
            if recovering:
                before = getattr(self, '_repo_moves', 0)
                self.feedback.append('The rejected click was never posted. Do not retry it, or accomplish the rejected action '
                                     'by other means. Only read the visible GitHub page; a different verified repository link '
                                     'or scrolling in the document is permitted through the normal gate. If unavailable, say so and stop.')
            if not self._fast_unlocked_mode():
                probe = await asyncio.to_thread(focus_probe)
                kind = probe[0] if probe else "unknown"
                desc = {
                    "browser-address": "verified native browser address bar",
                    "field": "text field with unknown Enter behavior",
                    "other": "other control; Enter behavior unknown",
                }.get(kind, "unknown")
                self.feedback.append("Windows keyboard focus at observation: " + desc + ".")
            self._sync_milestone_hint()
            self.provider._titan_answer_ctx = {
                "frame": self.ring.newest(),
                "elements": getattr(self, "elements", None).latest if getattr(self, "elements", None) is not None else None,
                "draw_anchor": self._turn_draw_anchor,
                "cursor_pos": self._turn_cursor_anchor,
                "fg_rect": self._turn_fg_rect,
            }
            result = await super()._turn(turn)
            self._last_turn_refused = bool(getattr(self, "_refused_turn", False))
            # Auto-complete pure answer turns (with optional annotations) so the brain never loops repeating the same answer.
            if (
                self._done_summary is None
                and not self._stopping()
                and not self._steered_pending
                and not self.cfg.guide
                and ({"answer", "el_answer"} & getattr(self, "_turn_verbs", set()))
            ):
                action_verbs = loop.MUTATING | {"point", "inspect", "wait", "focus_window", "enter_dictation"}
                if not (self._turn_verbs & action_verbs):
                    summary_txt = " ".join(str(self.said[-1] if self.said else "已回答").split())[:200]
                    self._done_summary = summary_txt or "已回答"
                    self.print("[回答收尾] 本轮已完成纯回答，自动结束防复读")
            # Seamless Append continuation: if current goal finished and follow-up goals were queued, advance without killing run.
            if self._done_summary is not None and self._appended_goals and not self._stopping() and not self._handover_mode:
                item = self._appended_goals.pop(0)
                if isinstance(item, tuple):
                    next_goal, next_spec = item
                else:
                    next_goal, next_spec = str(item), None
                self._record_milestone(f'done -> "{str(self._done_summary)[:36]}"')
                self.task = next_goal
                if next_spec is not None:
                    self._apply_goal_spec(next_spec)
                self.feedback.append(
                    f"Previous step completed. Now execute the user's queued follow-up request directly from the current screen: {next_goal!r}."
                )
                self._done_summary = None
                self._repeat_streak = 0
                self._no_change_streak = 0
                self._action_repeat_streak = 0
                self._point_repeat_streak = 0
                self._wait_streak = 0
                self._prev_turn_hotkeys = set()
                self._last_turn_sig = None
                self.print(f"[追加/衔接] 上一步已完成，无缝继续下一目标 -> {next_goal}")
            self._prev_turn_hotkeys = set(self._cur_turn_hotkeys)
            self._prev_turn_inspect_sigs = set(self._cur_turn_inspect_sigs)
            if self._cur_turn_sigs:
                primary = self._cur_turn_sigs[-1]
                if all(s[0] == "wait" for s in self._cur_turn_sigs):
                    self._wait_streak += 1
                    if self._wait_streak >= 2:
                        self._force_think_reason = "wait_streak"
                        self.feedback.append(
                            "You waited multiple turns in a row. Stop waiting: inspect the current screen and take the next concrete action or emit done."
                        )
                else:
                    self._wait_streak = 0
                if primary == self._last_turn_sig:
                    self._action_repeat_streak += 1
                    if primary[0] == "point":
                        self._point_repeat_streak += 1
                else:
                    self._action_repeat_streak = 0
                    self._point_repeat_streak = 1 if primary[0] == "point" else 0
                self._last_turn_sig = primary
            else:
                self._wait_streak = 0
                self._action_repeat_streak = 0
                self._point_repeat_streak = 0
                self._last_turn_sig = None
            pt = getattr(self.provider, "timing", None)
            if dynamic_think_enabled() and pt is not None:
                cached = getattr(pt, "_titan_cached_tokens", None)
                rchars = getattr(pt, "_titan_reasoning_chars", 0)
                in_tok = getattr(pt, "input_tokens", None)
                if cached is not None or rchars:
                    pct = round(100 * cached / in_tok) if (cached is not None and in_tok) else 0
                    self._hud_cached_pct = pct
                    self.print(f"[KV] prompt={in_tok} cached={cached} ({pct}%) reason_chars={rchars}")
            if (recovering and not self._stopping() and self._done_summary is None
                    and getattr(self, '_repo_moves', 0) == before):
                self.killswitch.trigger('GitHub 阅读恢复：重新观察后没有找到可验证的只读操作，已停止')
            return result

        async def _dispatch(self, cmd, timing, frame, assessment=None, plan=None):
            if self._fast_unlocked_mode() and cmd.verb == "wait" and cmd.args.get("ms", 0) > 800:
                cmd = replace(cmd, args={**cmd.args, "ms": 800})
            if not self.cfg.dry_run and self._skip_reply_tail:
                if assessment is not None:
                    assessment.cancel()
                self._not_run(cmd)
                timing.extra["skipped"] = True
                self._finish_timing(timing)
                return
            if cmd.verb in ff_commands.ELEMENT_VERBS:
                if assessment is not None:
                    assessment.cancel()
                el = cmd.args.get("element") if isinstance(cmd.args.get("element"), dict) else None
                if el is None:
                    timing.extra.update(verdict="deny", error="missing element metadata")
                    self._not_run(cmd)
                    self._finish_timing(timing)
                    return
                from freefall.elements import SECURE_ROLES
                if el.get("role") in SECURE_ROLES:
                    timing.extra.update(verdict="deny", error="password field blocked")
                    self._not_run(cmd)
                    self.feedback.append(f"Blocked {cmd.as_written}: password field cannot be automated.")
                    self._finish_timing(timing)
                    return
                cx = max(0, min(frame.width - 1, int(el["x"]) + max(1, int(el["w"])) // 2))
                cy = max(0, min(frame.height - 1, int(el["y"]) + max(1, int(el["h"])) // 2))
                if not self.cfg.dry_run:
                    gx_chk, gy_chk = Mapping.for_frame(frame).to_global(cx, cy)
                    reachable, clip_reason = check_cursor_clip_reachable(gx_chk, gy_chk)
                    if not reachable:
                        timing.extra.update(verdict="deny", error=clip_reason)
                        self._not_run(cmd)
                        self.feedback.append(f"Blocked {cmd.as_written}: {clip_reason}.")
                        self.print(f"  [光标围栏拦截] {clip_reason}")
                        self._finish_timing(timing)
                        return
                timing.extra["verdict"] = "allow"
                click_cmd = ff_commands.Command("click", {"x": cx, "y": cy, "button": "left", "count": 1}, f"click {cx} {cy} left", cmd.index)
                self._hud_pre_dispatch(click_cmd, frame, override_xy=(cx, cy))
                res_c = await self.executor.execute(click_cmd, frame)
                if not self.cfg.dry_run:
                    self._sync_mouse_anchor()
                self._hud_publish_cmd(click_cmd, timing, frame)
                err = res_c.error
                if err is None and cmd.verb == "el_type":
                    await asyncio.sleep(0.04)
                    if el.get("value"):
                        sel_cmd = ff_commands.Command("press", {"keys": ["control", "a"]}, "press ctrl+a", cmd.index)
                        await self.executor.execute(sel_cmd, frame)
                        await asyncio.sleep(0.02)
                    type_txt = str(cmd.args.get("text") or "")
                    type_cmd = ff_commands.Command("type", {"text": type_txt}, f"type {ff_commands.quote(type_txt)}", cmd.index)
                    res_t = await self.executor.execute(type_cmd, frame)
                    err = res_t.error
                timing.dispatched_t = self.clock.now()
                if err is None:
                    self._ran_action = True
                    self._turn_mutated = True
                    role_desc = ff_commands.element_describe(el)
                    self.confirmed.append(f"{cmd.as_written} (ok: {role_desc} @{cx},{cy})")
                    self._record_milestone(f"{cmd.verb} {role_desc[:36]}")
                    self.print(f"  [UIA执行] {cmd.as_written} -> {role_desc} @{cx},{cy}")
                else:
                    timing.extra["error"] = err
                    self.confirmed.append(f"{cmd.as_written} (error: {err})")
                    self.feedback.append(f"{cmd.as_written} failed: {err}")
                self._finish_timing(timing)
                return
            if cmd.verb == "enter_dictation":
                if assessment is not None:
                    assessment.cancel()
                timing.extra["verdict"] = "allow"
                timing.dispatched_t = self.clock.now()
                self._handover_mode = "dictation"
                self._ran_action = True
                self._done_summary = "已聚焦输入框，交接进入流式听写直通模式"
                self.confirmed.append("enter_dictation (ok: handing off to streaming dictation)")
                self.print("  [听写交接] 输入框已就绪，交权进入流式听写直通态（锁死鼠标）")
                self._finish_timing(timing)
                return
            if cmd.verb == "focus_window":
                if assessment is not None:
                    assessment.cancel()
                query = str(cmd.args.get("query") or "").strip()
                timing.extra["verdict"] = "allow"
                if self.cfg.dry_run:
                    ok, detail = True, f"[dry-run] would focus window matching {query!r}"
                else:
                    ok, detail = await asyncio.to_thread(focus_window_by_keyword, query)
                timing.dispatched_t = self.clock.now()
                if ok:
                    self._ran_action = True
                    self._turn_mutated = True
                    els = getattr(self, "elements", None)
                    if els is not None and hasattr(els, "clear"):
                        els.clear()
                    self.confirmed.append(f'{cmd.as_written} (ok: {detail})')
                    self._record_milestone(f'focused window "{detail[:42]}"')
                    self.print(f"  [切窗] 已切至前台：{detail}")
                    self._hud_emit({
                        "type": "notice",
                        "level": "info",
                        "title": "已切换窗口",
                        "detail": detail[:120],
                        "ttl_ms": 2200,
                    })
                else:
                    timing.extra["error"] = detail
                    self.confirmed.append(f"{cmd.as_written} (error: {detail})")
                    self.feedback.append(f"focus_window failed: {detail}")
                    self._force_think_reason = "focus_window_failed"
                    self.print(f"  [切窗失败] {detail}")
                self._finish_timing(timing)
                return
            # Screen-change-agnostic guard: block consecutive duplicate single-shot hotkeys,
            # duplicate same-region inspect zooms, and duplicate circle/box annotations
            # (HUD overlays are WDA-excluded from screenshots so Qwen4 cannot see prior circles).
            sig = action_repeat_signature(cmd)
            if (
                sig is not None
                and sig[0] == "hotkey"
                and sig[1] in SINGLE_SHOT_HOTKEYS
                and sig[1] in self._prev_turn_hotkeys
                and not self._steered_pending
                and not self._stopping()
            ):
                if assessment is not None:
                    assessment.cancel()
                self._not_run(cmd)
                timing.extra["skipped"] = True
                timing.extra["verdict"] = "deny"
                self._finish_timing(timing)
                self._force_think_reason = "hotkey_repeat_guard"
                self.feedback.append(
                    f"Blocked duplicate shortcut {cmd.raw!r}: it ALREADY succeeded on the previous turn. "
                    "Inspect the current screenshot (browser tabs may be on the left sidebar). "
                    'If the task is already finished, emit done "..."; otherwise take a different next step.'
                )
                self.print(f"[重复拦截] 已阻止连续重复热键 {cmd.raw}，下轮升档 System 2")
                return
            if (
                sig is not None
                and sig[0] in ("circle", "box")
                and sig in self._seen_draw_sigs
                and not self._steered_pending
                and not self._stopping()
            ):
                if assessment is not None:
                    assessment.cancel()
                self._not_run(cmd)
                timing.extra["skipped"] = True
                timing.extra["verdict"] = "deny"
                self._finish_timing(timing)
                if not self._last_turn_was_think:
                    self._force_think_reason = "draw_repeat_guard"
                self.feedback.append(
                    f"Blocked duplicate annotation {cmd.raw!r}: that exact overlay is ALREADY drawn on the user's screen "
                    "(HUD overlays are hidden from screenshots by design). Do NOT redraw it; move to the next item or emit done."
                )
                self.print(f"[重复拦截] 已阻止重复标注 {cmd.raw}")
                return
            if (
                sig is not None
                and sig[0] == "inspect"
                and sig in self._prev_turn_inspect_sigs
                and not self._steered_pending
                and not self._stopping()
            ):
                if assessment is not None:
                    assessment.cancel()
                self._not_run(cmd)
                timing.extra["skipped"] = True
                timing.extra["verdict"] = "deny"
                self._finish_timing(timing)
                if not self._last_turn_was_think:
                    self._force_think_reason = "inspect_repeat_guard"
                self.feedback.append(
                    f"Blocked duplicate inspect {cmd.raw!r}: you ALREADY zoomed that exact region on the previous turn. "
                    "Act directly or try a different approach instead of inspecting the same area again."
                )
                self.print(f"[重复拦截] 已阻止连续重复放大 {cmd.raw}")
                return
            if (
                not self.cfg.dry_run
                and cmd.verb in ("click", "double")
                and "x" in cmd.args
                and "y" in cmd.args
                and frame is not None
                and not self._stopping()
            ):
                gx_chk, gy_chk = Mapping.for_frame(frame).to_global(cmd.args["x"], cmd.args["y"])
                reachable, clip_reason = check_cursor_clip_reachable(gx_chk, gy_chk)
                if not reachable:
                    if assessment is not None:
                        assessment.cancel()
                    timing.extra.update(verdict="deny", error=clip_reason)
                    self._not_run(cmd)
                    self.feedback.append(f"Blocked {cmd.as_written}: {clip_reason}.")
                    self.print(f"  [光标围栏拦截] {clip_reason}")
                    self._finish_timing(timing)
                    return
            if self._repo_recovery is not None and not self._releasing:
                site = None
                if cmd.verb in {'scroll','click'} and not self.gate.held:
                    xy = Mapping.for_frame(frame).to_global(cmd.args['x'],cmd.args['y'])
                    site = await asyncio.to_thread(repo_at,*xy)
                allowed = self._repo_action_ok(cmd,site)
                if not allowed:
                    if assessment is not None: assessment.cancel()
                    self._not_run(cmd)
                    timing.extra.update(skipped=True,verdict='deny')
                    self._finish_timing(timing)
                    self.killswitch.trigger('GitHub 阅读恢复：无法确认这是不同的只读导航，未执行该操作')
                    return
                if site is not None:
                    self._repo_revalidate = (xy,site)
                try:
                    result = await super()._dispatch(cmd,timing,frame,assessment,plan)
                    if (site and timing.extra.get('verdict') == 'allow' and not timing.extra.get('skipped')
                            and not timing.extra.get('error') and not self._stopping()):
                        if cmd.verb == 'scroll' and site[3]: self._repo_confirmed_page = True
                        self._repo_moves = getattr(self, '_repo_moves', 0) + 1
                    return result
                finally:
                    self._repo_revalidate = None
            if (cmd.verb == 'click' and not self.cfg.dry_run and not self._stopping()
                    and cmd.args.get('button') == 'left' and cmd.args.get('count') == 1
                    and not self.gate.held and repo_read_task(self.task)):
                # Never change the gate's decision. Probe only a confirmed refusal downstream.
                self._repo_click_site = Mapping.for_frame(frame).to_global(cmd.args['x'],cmd.args['y'])
                try:
                    return await super()._dispatch(cmd,timing,frame,assessment,plan)
                finally:
                    self._repo_click_site = None
                    self._repo_first_reject = False
            # Do not bless Space, chords, arbitrary buttons or generic text fields.
            if self.cfg.dry_run or self._fast_unlocked_mode() or not presses_return(cmd) or self._stopping():
                self._hud_pre_dispatch(cmd, frame)
                res = await super()._dispatch(cmd, timing, frame, assessment, plan)
                if cmd.verb in ("move", "click", "double", "drag", "scroll") and not self.cfg.dry_run:
                    self._sync_mouse_anchor()
                self._capture_cmd_milestone(cmd, timing)
                self._hud_publish_cmd(cmd, timing, frame)
                if (
                    sig is not None
                    and cmd.verb != "point"
                    and not timing.extra.get("skipped")
                    and timing.extra.get("verdict") != "deny"
                    and not timing.extra.get("error")
                ):
                    self._cur_turn_sigs.append(sig)
                    if sig[0] == "hotkey" and sig[1] in SINGLE_SHOT_HOTKEYS:
                        self._cur_turn_hotkeys.add(sig[1])
                    elif sig[0] == "inspect":
                        self._cur_turn_inspect_sigs.add(sig)
                    elif sig[0] in ("circle", "box"):
                        self._seen_draw_sigs.add(sig)
                return res
            if assessment is not None:
                if assessment.done() and not assessment.cancelled():
                    assessment.result()  # surface failures in the original checker
                else:
                    assessment.cancel()
            current = await asyncio.to_thread(focus_probe)
            trusted = (current and current[0] == "browser-address" and cmd.verb == "press"
                       and cmd.args["keys"] == ["return"] and not self.gate.held)
            target = {"role": "AXTextField", "id": "web_browser_address_and_search_field"} if trusted else None
            plan = {**(plan or {}), "targets": [target] if target else [], "held": set(self.gate.held)}
            context = f"Task: {self.task}\nRecent: {'; '.join(self.confirmed[-4:])}"
            self._accepted_focus = current if trusted else None

            async def assess_now():
                verdict = await self.gate.assess(cmd, frame, context, allow_fast=False, **plan)
                self._unknown_enter = (cmd.verb == "press" and cmd.args["keys"] == ["return"]
                                       and not self.gate.held and verdict.action == "confirm"
                                       and verdict.reason == "the focused element is unknown")
                return verdict

            try:
                return await super()._dispatch(cmd, timing, frame, asyncio.create_task(assess_now()), plan)
            finally:
                self._accepted_focus = None
                self._unknown_enter = False

        def _stop_on_refused(self, cmd, why):
            if self._repo_first_reject and self._repo_click_site and why == 'click denied' and not self._stopping():
                xy = self._repo_click_site
                site = self._repo_first_reject
                if site and not self._stopping():
                    self._repo_recovery = (xy,site)
                    self._newer_after = self.clock.now()
                    self._skip_reply_tail = self._refused_turn = True
                    self.print('[只读恢复] 点击未执行；放弃本轮后续动作，重新看 GitHub 页面。')
                    return
            if self._unknown_enter and not self._focus_recovery_used and why == "press denied":
                self._focus_recovery_used = self._skip_reply_tail = self._refused_turn = True
                self.feedback.append("Enter was not sent: keyboard focus unknown. "
                                     "The rest of that reply was not executed. Reobserve and locate the target.")
                return
            return super()._stop_on_refused(cmd, why)

        def _repo_action_ok(self, cmd, site):
            if cmd.verb in {'inspect','say','wait'}: return True
            if cmd.verb == 'done': return self._repo_confirmed_page
            old_xy, old = self._repo_recovery
            if not site or site[0] != old[0] or not site[1]: return False
            if cmd.verb == 'scroll': return True
            if cmd.verb != 'click' or cmd.args['button'] != 'left' or cmd.args['count'] != 1: return False
            # Check near-repeat before dispatch in screen coordinates; refuse ambiguous original document targets.
            return bool(site[2] and site[2] != old[2] and (old[2] or not old[1]))

        async def _still_in_front(self, cmd):
            why = await super()._still_in_front(cmd)
            if why is None and self._repo_revalidate:
                xy, previous = self._repo_revalidate
                if (cmd.verb == 'click' and max(abs(a-b) for a,b in zip(xy,self._repo_recovery[0])) < 24
                        or await asyncio.to_thread(repo_at,*xy) != previous or self._stopping()):
                    return 'GitHub read-only target changed, repeated, or unavailable; action not sent'
            if why is None and self._accepted_focus:
                if await asyncio.to_thread(focus_probe) != self._accepted_focus or self._stopping():
                    return "keyboard focus changed or could not be confirmed before Enter"
            return why

    import freefall.commands as ff_commands
    import freefall.providers.openai_compatible as compat

    if not getattr(ff_commands.parse_line, "_titan_focus_cmd_wrapped", False):
        original_parse_line = ff_commands.parse_line
        def parse_line_with_focus(line, *, width=None, height=None, index=0, elements=None):
            stripped = (line or "").strip()
            m_dict = _ENTER_DICTATION_CMD_RE.match(stripped)
            if m_dict:
                return ff_commands.Command("enter_dictation", {}, "enter_dictation", index)
            m = _FOCUS_WINDOW_CMD_RE.match(stripped)
            if m:
                raw_q = m.group(1).strip()
                q = ""
                if raw_q and raw_q[0] in "\"'":
                    quote_ch = raw_q[0]
                    close_idx = raw_q.find(quote_ch, 1)
                    if close_idx > 1:
                        # Only extract up to the first closing quote so concatenated tail commands
                        # like `focus_window "Chrome"point "Click..."` never pollute the window keyword.
                        q = raw_q[1:close_idx].strip()
                    else:
                        q = raw_q[1:].strip().strip("\"'")
                else:
                    q = raw_q.strip().strip("\"'")
                if q:
                    safe_q = q.replace('"', "'")[:120]
                    return ff_commands.Command("focus_window", {"query": q[:120]}, f'focus_window "{safe_q}"', index)
                return ff_commands.Rejected(raw=line, reason='focus_window needs a window keyword, e.g. focus_window "PDFgear"', index=index)
            res = original_parse_line(line, width=width, height=height, index=index, elements=elements)
            # Normalize `inspect X=20 Y=20 W=740 H=580 "label"` or `inspect [20, 20, 740, 580] "label"` into `inspect 20 20 740 580 "label"`
            if isinstance(res, ff_commands.Rejected) and stripped.lower().startswith("inspect "):
                m_kv = re.match(
                    r'^inspect\s+(?:x\s*=\s*)?(\d+)\s*,?\s*(?:y\s*=\s*)?(\d+)\s*,?\s*(?:w\s*=\s*)?(\d+)\s*,?\s*(?:h\s*=\s*)?(\d+)(.*)$',
                    stripped,
                    re.I,
                )
                m_br = None if m_kv else re.match(
                    r'^inspect\s*\[\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\](.*)$',
                    stripped,
                    re.I,
                )
                m_fix = m_kv or m_br
                if m_fix:
                    tail_s = m_fix.group(5).strip()
                    m_q = re.search(r'"(?:\\.|[^"\\])*"', tail_s)
                    tail_clean = (" " + m_q.group(0)) if m_q else ""
                    norm_line = f"inspect {m_fix.group(1)} {m_fix.group(2)} {m_fix.group(3)} {m_fix.group(4)}{tail_clean}"
                    reparsed_i = original_parse_line(norm_line, width=width, height=height, index=index, elements=elements)
                    if isinstance(reparsed_i, ff_commands.Command) and reparsed_i.verb == "inspect":
                        return reparsed_i
            # Accept `line X1 Y1 X2 Y2 "label" [opts]` instead of failing with `line takes no text`
            if (
                isinstance(res, ff_commands.Rejected)
                and res.reason == "line takes no text"
                and stripped.lower().startswith("line ")
            ):
                m_lbl = re.search(r'"((?:\\.|[^"\\])*)"', stripped)
                if m_lbl:
                    lbl_txt = _unescape_streaming_body(m_lbl.group(1)).strip()
                    without_lbl = (stripped[:m_lbl.start()] + " " + stripped[m_lbl.end():]).strip()
                    without_lbl = " ".join(without_lbl.split())
                    reparsed = original_parse_line(without_lbl, width=width, height=height, index=index, elements=elements)
                    if isinstance(reparsed, ff_commands.Command) and reparsed.verb == "line":
                        new_args = dict(reparsed.args)
                        if lbl_txt:
                            new_args["label"] = lbl_txt[:80]
                        return replace(reparsed, args=new_args, raw=stripped)
            return res
        parse_line_with_focus._titan_focus_cmd_wrapped = True
        ff_commands.parse_line = parse_line_with_focus
        loop.parse_line = parse_line_with_focus

    if not getattr(ff_commands.LineParser._line, "_titan_unstick_wrapped", False):
        original_lp_line = ff_commands.LineParser._line
        def _line_with_unstick(self, line):
            pieces = unstick_command_lines(line)
            if len(pieces) <= 1:
                return original_lp_line(self, pieces[0] if pieces else line)
            out = []
            for piece in pieces:
                out.extend(original_lp_line(self, piece))
            return out
        _line_with_unstick._titan_unstick_wrapped = True
        ff_commands.LineParser._line = _line_with_unstick

    if not getattr(loop.system_prompt, "_titan_hint_wrapped", False):
        original_prompt = loop.system_prompt
        def prompt(*a, **kw):
            # Keep static ELEMENT_PROMPT prefix constant when Windows UIA is active so Qwen4 KV cache never invalidates on el=0 frames.
            if not kw.get("guide", False) and _uia_enabled():
                kw["elements"] = True
            base = original_prompt(*a, **kw)
            base = base.replace(
                "- On this computer ctrl is the shortcut key. win (also called cmd) is the Windows key: press it alone, never in a shortcut.",
                "- On Windows 11, ctrl is the primary app shortcut key, and win combos like press win+a (Quick Settings), press win+d (Desktop), press win+e (Explorer) ARE supported.",
            )
            return base + HINT
        prompt._titan_hint_wrapped = True
        loop.system_prompt = prompt

    # Patch WindowsBackend.post once:
    # 1) 25 ms Win+<key> hold so Windows 11 Explorer Shell reliably honors win+a / win+d / win+e;
    # 2) Smooth single-arch quadratic Bezier real OS mouse glide (PointerEase, zero S-wave) for non-Dexter moves.
    try:
        from freefall.act import windows as ff_win_act
        if not getattr(ff_win_act.WindowsBackend.post, "_titan_win11_bezier_wrapped", False):
            original_win_post = ff_win_act.WindowsBackend.post

            def win_post_smooth(self, e):
                if e.kind == "key_down" and e.key in ("cmd", "rightcmd"):
                    self._titan_win_held = True
                    original_win_post(self, e)
                    _time.sleep(0.015)
                    return
                if e.kind == "key_down" and getattr(self, "_titan_win_held", False) and e.key not in ("cmd", "rightcmd", "shift", "control", "option"):
                    original_win_post(self, e)
                    _time.sleep(WIN_COMBO_HOLD_S)
                    return
                if e.kind == "key_up" and e.key in ("cmd", "rightcmd"):
                    self._titan_win_held = False
                    original_win_post(self, e)
                    return

                if (
                    e.kind in ("mouse_move", "scroll")
                    and e.x is not None
                    and e.y is not None
                    and not getattr(self, "_titan_bypass_smooth", False)
                ):
                    try:
                        cur_pos = displays_win.cursor_position()
                    except Exception:
                        cur_pos = None
                    if cur_pos is not None:
                        pts, dur_s = smooth_bezier_points(cur_pos[0], cur_pos[1], e.x, e.y)
                        if dur_s > 0.0 and len(pts) > 1:
                            step_sleep = dur_s / len(pts)
                            for px, py in pts[:-1]:
                                self._dispatch(self._move_inputs(px, py))
                                _time.sleep(step_sleep)
                return original_win_post(self, e)

            win_post_smooth._titan_win11_bezier_wrapped = True
            ff_win_act.WindowsBackend.post = win_post_smooth
    except Exception:
        pass

    if not getattr(OpenAICompatibleProvider.payload, "_titan_payload_wrapped", False):
        original_payload = OpenAICompatibleProvider.payload
        def payload(self, messages, images, max_tokens):
            p = original_payload(self, messages, [mark_frame(f) for f in images], max_tokens)
            if dynamic_think_enabled():
                p["cache_prompt"] = True
                p["id_slot"] = 0
                route = getattr(self, "_titan_turn_route", None)
                budget = int(route[1]) if route is not None else 0
                p["reasoning_budget_tokens"] = budget
                if budget > 0:
                    p["reasoning_budget_message"] = DYNAMIC_THINK_STOP_MSG
            return p
        payload._titan_payload_wrapped = True
        OpenAICompatibleProvider.payload = payload

    if not getattr(compat.sse_json, "_titan_kv_wrapped", False):
        original_sse = compat.sse_json
        async def sse_with_kv(*a, **kw):
            timing = kw.get("timing")
            async for ev in original_sse(*a, **kw):
                if timing is not None and isinstance(ev, dict):
                    usage = ev.get("usage")
                    if isinstance(usage, dict):
                        details = usage.get("prompt_tokens_details")
                        if isinstance(details, dict) and details.get("cached_tokens") is not None:
                            timing._titan_cached_tokens = details["cached_tokens"]
                    timings = ev.get("timings")
                    if isinstance(timings, dict) and timings.get("cache_n") is not None:
                        if getattr(timing, "_titan_cached_tokens", None) is None:
                            timing._titan_cached_tokens = timings["cache_n"]
                    for ch in ev.get("choices") or ():
                        rc = (ch.get("delta") or {}).get("reasoning_content")
                        if rc:
                            timing._titan_reasoning_chars = getattr(timing, "_titan_reasoning_chars", 0) + len(rc)
                yield ev
        sse_with_kv._titan_kv_wrapped = True
        compat.sse_json = sse_with_kv

    if not getattr(OpenAICompatibleProvider.stream, "_titan_stream_wrapped", False):
        original_stream = OpenAICompatibleProvider.stream
        async def stream(self, messages, *, images=(), tools=(), max_tokens=800):
            line_buf = ""
            last_sent_len = 0
            last_sent_t = 0.0
            pub = getattr(self, "_titan_hud_pub", None)
            ans_ctx = getattr(self, "_titan_answer_ctx", None) or {}
            ctx_frame = (images[-1] if images else None) or ans_ctx.get("frame")
            ctx_elements = ans_ctx.get("elements")
            async for clean_chunk in sanitize_model_stream(
                original_stream(self, messages, images=images, tools=tools, max_tokens=max_tokens)
            ):
                if pub is not None and getattr(pub, "enabled", False) and clean_chunk:
                    line_buf += clean_chunk
                    if "\n" in line_buf:
                        # Completed line(s): reset streaming tracker to trailing partial line
                        line_buf = line_buf.rsplit("\n", 1)[-1]
                        last_sent_len = 0
                        last_sent_t = 0.0
                    parsed = extract_streaming_answer(line_buf, frame=ctx_frame, elements=ctx_elements)
                    if parsed is not None:
                        partial = parsed["text"]
                        now_t = _time.monotonic()
                        is_first = (last_sent_len == 0)
                        if is_first or len(partial) >= last_sent_len + 3 or (len(partial) > last_sent_len and (now_t - last_sent_t) >= 0.035):
                            ev_s: dict = {"type": "answer_stream", "text": partial[:4000]}
                            if is_first:
                                ev_s["reset"] = True
                            explicit = (
                                (parsed["x"], parsed["y"], parsed.get("w", 0.0), parsed.get("h", 0.0))
                                if ("x" in parsed and "y" in parsed)
                                else None
                            )
                            anc = resolve_answer_anchor(
                                explicit=explicit,
                                draw_anchor=ans_ctx.get("draw_anchor"),
                                cursor_pos=ans_ctx.get("cursor_pos"),
                                fg_rect=ans_ctx.get("fg_rect"),
                            )
                            if anc is not None:
                                ev_s.update(x=anc[0], y=anc[1], w=anc[2], h=anc[3])
                            pub.publish(ev_s)
                            last_sent_len = len(partial)
                            last_sent_t = now_t
                yield clean_chunk
        stream._titan_stream_wrapped = True
        OpenAICompatibleProvider.stream = stream

    if not getattr(capturer.Capturer, "_titan_cursor_wrapped", False):
        CursorCapturer._titan_cursor_wrapped = True
        capturer.Capturer = CursorCapturer
    if not getattr(brain.Brain, "_titan_focus_wrapped", False):
        FocusBrain._titan_focus_wrapped = True
        brain.Brain = FocusBrain
