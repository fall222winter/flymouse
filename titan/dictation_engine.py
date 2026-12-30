"""Streaming Dictation Mode engine for Freefall (Skydive-aligned direct speech-to-input lane).

Core architecture:
- Completely decouples text dictation from the heavy Qwen4 visual loop and Dexter mouse loop.
- Once focus is verified inside an editable non-password field, locks `locked_hwnd` and freezes the mouse.
- Streams Nemotron 80ms `user.text` deltas directly via Win32 `SendInput(KEYEVENTF_UNICODE)` (with `OUR_TAG`)
  through a small word-stabilizing window (150-220ms) so speech appears as you speak ("say half, type half").
- Applies bounded, tail-only Longest-Common-Prefix (LCP) Backspace refinement when `user.text.refined`
  arrives asynchronously from Qwen3-ASR-0.6B — never touching earlier sentences or fighting human input.
- Enforces three-layer safety fuse before every injection:
    1) Foreground window must remain `locked_hwnd`;
    2) Focus must not be a password field (`ES_PASSWORD` / password class/title guard);
    3) Real human keyboard/mouse input marks `user_touched=True` to disable retroactive Backspace.
- Standalone short-sentence control commands (send, undo last sentence, newline, clear all, exit, visual handoff)
  are held back only when prefix-matching a command, so body text containing "发送" never misfires Enter.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import ctypes
from ctypes import wintypes
import os
import re
import threading
import time
from typing import Callable, Protocol

# Matches freefall._win32.OUR_TAG so Freefall input hooks ignore our own injected keystrokes.
try:
    from freefall._win32 import OUR_TAG
except Exception:
    OUR_TAG = 0x4652464C

INPUT_KEYBOARD = 1
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
VK_BACK = 0x08
VK_RETURN = 0x0D
VK_SHIFT = 0x10
VK_CONTROL = 0x11
VK_A = 0x41
VK_Z = 0x5A

GWL_STYLE = -16
ES_PASSWORD = 0x0020
GUI_CARETBLINKING = 0x00000001
GCS_COMPSTR = 0x0008

ULONG_PTR = ctypes.c_size_t


class _MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _HARDWAREINPUT(ctypes.Structure):
    _fields_ = [
        ("uMsg", wintypes.DWORD),
        ("wParamL", wintypes.WORD),
        ("wParamH", wintypes.WORD),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]


class _INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


class _GUITHREADINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    ]


@dataclass(frozen=True)
class FocusSnapshot:
    hwnd: int
    focus_hwnd: int
    window_title: str
    class_name: str
    editable: bool
    is_password: bool
    has_caret: bool
    pid: int = 0
    tid: int = 0
    ime_composing: bool = False


def is_ime_composing(hwnd: int) -> bool:
    """Detect active CJK IME composition string via imm32 ImmGetCompositionStringW (Skydive-aligned)."""
    if os.name != "nt" or not hwnd:
        return False
    try:
        imm32 = ctypes.windll.imm32
        imm32.ImmGetContext.argtypes = [wintypes.HWND]
        imm32.ImmGetContext.restype = ctypes.c_void_p
        imm32.ImmGetCompositionStringW.argtypes = [ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        imm32.ImmGetCompositionStringW.restype = wintypes.LONG
        imm32.ImmReleaseContext.argtypes = [wintypes.HWND, ctypes.c_void_p]
        imm32.ImmReleaseContext.restype = wintypes.BOOL
        h_wnd = wintypes.HWND(int(hwnd))
        himc = imm32.ImmGetContext(h_wnd)
        if not himc:
            return False
        try:
            comp_bytes = int(imm32.ImmGetCompositionStringW(himc, GCS_COMPSTR, None, 0))
            return comp_bytes > 0
        finally:
            imm32.ImmReleaseContext(h_wnd, himc)
    except Exception:
        return False


_NATIVE_EDIT_CLASSES = (
    "edit", "richedit", "scintilla", "textbox", "textedit", "qt5qwindow", "qt6qwindow",
    "wechatmainwindowforpc", "chatwnd", "chrome_widgetwin_1", "mozillawindowclass",
    "applicationframewindow", "notepad",
)
_EXPLICIT_EDIT_CLASSES = ("edit", "richedit", "scintilla", "textbox", "richeditd2dpt")
_PASSWORD_TITLE_RE = re.compile(r"(?:password|密码|口令|pin\s*code|passcode|安全验证|登录密码)", re.I)


def probe_focus_fast() -> FocusSnapshot:
    """Sub-2ms Win32 focus/caret/password probe without spawning PowerShell."""
    if os.name != "nt":
        return FocusSnapshot(0, 0, "", "", False, False, False)
    try:
        user32 = ctypes.windll.user32
        fg = int(user32.GetForegroundWindow() or 0)
        if not fg:
            return FocusSnapshot(0, 0, "", "", False, False, False)

        # Window title
        tlen = user32.GetWindowTextLengthW(wintypes.HWND(fg))
        tbuf = ctypes.create_unicode_buffer(max(1, tlen + 1))
        if tlen > 0:
            user32.GetWindowTextW(wintypes.HWND(fg), tbuf, tlen + 1)
        title = " ".join(tbuf.value.split()).strip()

        pid_buf = wintypes.DWORD(0)
        tid = int(user32.GetWindowThreadProcessId(wintypes.HWND(fg), ctypes.byref(pid_buf)) or 0)
        pid_val = int(pid_buf.value or 0)
        gti = _GUITHREADINFO()
        gti.cbSize = ctypes.sizeof(_GUITHREADINFO)
        focus_hwnd = fg
        has_caret = False
        if tid and user32.GetGUIThreadInfo(tid, ctypes.byref(gti)):
            if gti.hwndFocus:
                focus_hwnd = int(gti.hwndFocus)
            rc = gti.rcCaret
            has_caret = bool(
                gti.hwndCaret
                or (gti.flags & GUI_CARETBLINKING)
                or (rc.right > rc.left or rc.bottom > rc.top)
            )

        cbuf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(wintypes.HWND(focus_hwnd), cbuf, 128)
        cls = cbuf.value.strip()
        cls_l = cls.lower()

        # Never lock dictation onto FreefallHUD itself (e.g. when clicking the HUD '听写' chip)
        if "freefallhud" in cls_l or "freefallhud" in title.lower():
            return FocusSnapshot(fg, focus_hwnd, title[:120], cls, False, False, False, pid=pid_val, tid=tid, ime_composing=False)

        # Check ES_PASSWORD style on focused child control
        style = int(user32.GetWindowLongW(wintypes.HWND(focus_hwnd), GWL_STYLE))
        is_explicit_edit = any(k in cls_l for k in _EXPLICIT_EDIT_CLASSES)
        is_password = bool((is_explicit_edit and (style & ES_PASSWORD)) or _PASSWORD_TITLE_RE.search(title))
        # Also check focus child text length / password char (EM_GETPASSWORDCHAR = 0x00D2)
        if is_explicit_edit and not is_password:
            pw_ch = int(user32.SendMessageW(wintypes.HWND(focus_hwnd), 0x00D2, 0, 0) or 0)
            if pw_ch != 0:
                is_password = True

        editable = bool(
            not is_password
            and (
                is_explicit_edit
                or has_caret
                or any(k in cls_l for k in _NATIVE_EDIT_CLASSES) and ("chrome" in cls_l or "mozilla" in cls_l or "notepad" in cls_l)
            )
        )
        ime_comp = is_ime_composing(focus_hwnd) if editable else False
        return FocusSnapshot(
            hwnd=fg,
            focus_hwnd=focus_hwnd,
            window_title=title[:120],
            class_name=cls,
            editable=editable,
            is_password=is_password,
            has_caret=has_caret,
            pid=pid_val,
            tid=tid,
            ime_composing=ime_comp,
        )
    except Exception:
        return FocusSnapshot(0, 0, "", "", False, False, False)


class TextInjector(Protocol):
    def type_text(self, text: str) -> None: ...
    def backspace(self, count: int) -> None: ...
    def press_enter(self) -> None: ...
    def press_shift_enter(self) -> None: ...
    def select_all_and_delete(self) -> None: ...


class Win32SendInputInjector:
    """Direct Win32 SendInput(KEYEVENTF_UNICODE) injector tagged with OUR_TAG."""

    def __init__(self, char_gap_s: float = 0.008) -> None:
        self.char_gap_s = char_gap_s

    @staticmethod
    def _send(inputs: list[_INPUT]) -> None:
        if not inputs or os.name != "nt":
            return
        arr = (_INPUT * len(inputs))(*inputs)
        ctypes.windll.user32.SendInput(len(inputs), arr, ctypes.sizeof(_INPUT))

    @staticmethod
    def _vk(vk: int, up: bool = False) -> _INPUT:
        inp = _INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = _KEYBDINPUT(vk, 0, KEYEVENTF_KEYUP if up else 0, 0, OUR_TAG)
        return inp

    def type_text(self, text: str) -> None:
        if not text:
            return
        for ch in text:
            if ch == "\n":
                self.press_shift_enter()
                continue
            code = ord(ch)
            # Encode BMP directly; handle surrogate pairs for emoji / supplementary plane
            units = [code] if code <= 0xFFFF else list(int.from_bytes(ch.encode("utf-16-le")[i:i + 2], "little") for i in (0, 2))
            ev = []
            for u in units:
                d = _INPUT()
                d.type = INPUT_KEYBOARD
                d.ki = _KEYBDINPUT(0, u, KEYEVENTF_UNICODE, 0, OUR_TAG)
                up = _INPUT()
                up.type = INPUT_KEYBOARD
                up.ki = _KEYBDINPUT(0, u, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, OUR_TAG)
                ev.extend([d, up])
            self._send(ev)
            if self.char_gap_s > 0:
                time.sleep(self.char_gap_s)

    def backspace(self, count: int) -> None:
        for _ in range(max(0, int(count))):
            self._send([self._vk(VK_BACK, False), self._vk(VK_BACK, True)])
            if self.char_gap_s > 0:
                time.sleep(min(self.char_gap_s, 0.006))

    def press_enter(self) -> None:
        self._send([self._vk(VK_RETURN, False), self._vk(VK_RETURN, True)])

    def press_shift_enter(self) -> None:
        self._send([
            self._vk(VK_SHIFT, False),
            self._vk(VK_RETURN, False),
            self._vk(VK_RETURN, True),
            self._vk(VK_SHIFT, True),
        ])

    def select_all_and_delete(self) -> None:
        self._send([
            self._vk(VK_CONTROL, False),
            self._vk(VK_A, False),
            self._vk(VK_A, True),
            self._vk(VK_CONTROL, True),
        ])
        time.sleep(0.02)
        self.backspace(1)


class DryRunTextInjector:
    """No-op injector for preview mode & tests that mirrors a virtual text buffer."""

    def __init__(self) -> None:
        self.buffer: str = ""
        self.events: list[tuple] = []

    def type_text(self, text: str) -> None:
        if not text:
            return
        self.buffer += text
        self.events.append(("type", text))

    def backspace(self, count: int) -> None:
        n = max(0, int(count))
        if n:
            self.buffer = self.buffer[:-n] if n < len(self.buffer) else ""
            self.events.append(("bs", n))

    def press_enter(self) -> None:
        self.events.append(("enter",))

    def press_shift_enter(self) -> None:
        self.buffer += "\n"
        self.events.append(("shift_enter",))

    def select_all_and_delete(self) -> None:
        self.buffer = ""
        self.events.append(("clear_all",))


# Standalone exact control commands (deliberately excludes bare "发送" to prevent false Enter in body prose)
SEND_COMMANDS = frozenset({
    "发送消息", "帮我发出去", "发出去", "发出去吧", "确认发送", "按回车发送", "直接发送", "点发送", "回车发送",
})
UNDO_COMMANDS = frozenset({
    "撤销上一句", "删掉刚才那句", "删掉上一句", "撤回上一句", "删除上一句", "把上一句删了",
})
NEWLINE_COMMANDS = frozenset({"换行", "换一行", "另起一行"})
CLEAR_COMMANDS = frozenset({"全部清空", "清空输入框", "全删了", "全部删掉"})
EXIT_COMMANDS = frozenset({
    "退出听写", "结束听写", "停止听写", "退出打字", "结束打字", "写完了", "打完了",
    "停下", "停止", "别动", "取消", "取消听写",
})
ALL_CONTROL_COMMANDS = SEND_COMMANDS | UNDO_COMMANDS | NEWLINE_COMMANDS | CLEAR_COMMANDS | EXIT_COMMANDS

_VISUAL_HANDOFF_PREFIX_RE = re.compile(
    r"^(?:退出听写|退出打字|结束听写|结束打字|写完了|打完了)[，,。！!\s]+(.+)$"
)
_FLUSH_PUNCT = set("，。！？；：、,.!?;:\n ")
_STRIP_CMD_RE = re.compile(r"^[\s嗯啊哦呃诶哎，,。！!？?、~～]+|[\s，,。！!？?、~～]+$")

MAX_REFINEMENT_BACKSPACE = 32


def normalize_control_phrase(text: str) -> str:
    return _STRIP_CMD_RE.sub("", str(text or "")).strip()


def is_potential_control_prefix(raw_stream: str) -> bool:
    """True if the beginning of an in-flight utterance might still become a standalone control command."""
    norm = normalize_control_phrase(raw_stream)
    if not norm:
        return True
    if len(norm) > 10:
        return False
    return any(cmd.startswith(norm) for cmd in ALL_CONTROL_COMMANDS)


def match_standalone_command(text: str) -> tuple[str, str] | None:
    """Match an utterance against exact standalone dictation control commands."""
    norm = normalize_control_phrase(text)
    if not norm:
        return None
    m_handoff = _VISUAL_HANDOFF_PREFIX_RE.match(norm)
    if m_handoff:
        rem = m_handoff.group(1).strip()
        if rem:
            return ("visual_handoff", rem)
    if norm in SEND_COMMANDS:
        return ("send", "")
    if norm in UNDO_COMMANDS:
        return ("undo_last", "")
    if norm in NEWLINE_COMMANDS:
        return ("newline", "")
    if norm in CLEAR_COMMANDS:
        return ("clear_all", "")
    if norm in EXIT_COMMANDS:
        return ("exit", "")
    return None


def common_prefix_len(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


@dataclass
class DictationSegment:
    utterance_id: int
    raw_text: str
    committed_text: str
    is_final: bool = False
    user_touched: bool = False
    ts: float = field(default_factory=time.monotonic)


@dataclass
class DictationOutcome:
    kind: str  # typed | command | refined | fuse_tripped | ignored
    detail: str = ""
    old_text: str = ""
    new_text: str = ""
    backspaces: int = 0
    handoff_text: str = ""


class DictationController:
    """Stateful streaming dictation lane with locked HWND, 3-layer fuse, and safe LCP refinement."""

    def __init__(
        self,
        *,
        injector: TextInjector | None = None,
        focus_probe: Callable[[], FocusSnapshot] = probe_focus_fast,
        allow_voice_send: bool = True,
        flush_window_s: float = 0.18,
        min_flush_chars: int = 4,
    ) -> None:
        self.injector: TextInjector = injector if injector is not None else Win32SendInputInjector()
        self.focus_probe = focus_probe
        self.allow_voice_send = allow_voice_send
        self.flush_window_s = flush_window_s
        self.min_flush_chars = min_flush_chars

        self.active: bool = False
        self.locked_hwnd: int = 0
        self.locked_pid: int = 0
        self.locked_tid: int = 0
        self.locked_title: str = ""
        self._last_snap: FocusSnapshot | None = None
        self._on_fuse_callback: Callable[[str], None] | None = None
        self.segments: list[DictationSegment] = []
        self._cur_raw: str = ""
        self._cur_typed: str = ""
        self._cur_first_delta_t: float = 0.0
        self._cur_last_flush_t: float = 0.0
        self._cur_user_touched: bool = False
        self._next_local_uid: int = -1
        self._lock = threading.RLock()

    def enter(self, *, require_editable: bool = True) -> tuple[bool, str]:
        with self._lock:
            snap = self.focus_probe()
            if not snap.hwnd:
                return False, "未检测到前台窗口，无法进入听写模式。"
            if snap.is_password:
                return False, "检测到密码输入框，安全策略禁止听写注入。"
            if "freefallhud" in (snap.class_name or "").lower() or "freefallhud" in (snap.window_title or "").lower():
                return False, "请先点击目标聊天/文本输入框，再开启听写直通模式。"
            if require_editable and not snap.editable:
                return False, f"当前焦点（{snap.window_title or snap.class_name}）不是可编辑输入框。"
            self.active = True
            self.locked_hwnd = snap.hwnd
            self.locked_pid = snap.pid
            self.locked_tid = snap.tid
            self.locked_title = snap.window_title or snap.class_name
            self._last_snap = snap
            self.segments.clear()
            self._reset_current()
            return True, self.locked_title

    def exit(self, reason: str = "user_exit") -> DictationOutcome:
        with self._lock:
            was = self.active
            self.active = False
            self.locked_hwnd = 0
            self.locked_pid = 0
            self.locked_tid = 0
            self.locked_title = ""
            self._last_snap = None
            self._reset_current()
            return DictationOutcome("command", detail=f"exit:{reason}" if was else "already_idle")

    def mark_user_touched(self) -> None:
        """Called when real human keyboard/mouse input occurs during dictation."""
        with self._lock:
            if not self.active:
                return
            if self._cur_raw or self._cur_typed:
                self._cur_user_touched = True
            if self.segments:
                self.segments[-1].user_touched = True

    def _reset_current(self) -> None:
        self._cur_raw = ""
        self._cur_typed = ""
        self._cur_first_delta_t = 0.0
        self._cur_last_flush_t = 0.0
        self._cur_user_touched = False

    def on_foreground_changed(self, new_hwnd: int) -> DictationOutcome | None:
        """Immediate (<1 ms) event-driven fuse hook pushed by SetWinEventHook(EVENT_SYSTEM_FOREGROUND)."""
        cb = None
        nh = int(new_hwnd or 0)
        with self._lock:
            if not self.active or not self.locked_hwnd:
                return None
            if nh and nh != self.locked_hwnd:
                self.exit("window_changed_event")
                cb = self._on_fuse_callback
            else:
                return None
        if cb is not None:
            try:
                cb(f"window_changed_event:{nh}")
            except Exception:
                pass
        return DictationOutcome("fuse_tripped", detail=f"window_changed_event:{nh}")

    def attach_foreground_monitor(self, monitor, *, on_fuse: Callable[[str], None] | None = None) -> None:
        if on_fuse is not None:
            self._on_fuse_callback = on_fuse
        if monitor is not None and hasattr(monitor, "add_listener"):
            monitor.add_listener(self.on_foreground_changed)

    def check_fuse(self) -> DictationOutcome | None:
        with self._lock:
            if not self.active:
                return DictationOutcome("ignored", detail="not_active")
            snap = self.focus_probe()
            self._last_snap = snap
            if snap.is_password:
                self.exit("password_field")
                return DictationOutcome("fuse_tripped", detail="password_field")
            if snap.hwnd != self.locked_hwnd:
                self.exit("window_changed")
                return DictationOutcome("fuse_tripped", detail=f"window_changed:{snap.window_title}")
            if self.locked_pid and snap.pid and snap.pid != self.locked_pid:
                self.exit("recipient_changed")
                return DictationOutcome("fuse_tripped", detail=f"recipient_pid_changed:{self.locked_pid}->{snap.pid}")
            if self.locked_tid and snap.tid and snap.tid != self.locked_tid:
                self.exit("recipient_changed")
                return DictationOutcome("fuse_tripped", detail=f"recipient_tid_changed:{self.locked_tid}->{snap.tid}")
            return None

    def _commit_prefix_to_target(self, target: str) -> str:
        """Incrementally inject delta between `_cur_typed` and `target`."""
        if target == self._cur_typed:
            return ""
        lcp = common_prefix_len(self._cur_typed, target)
        bs = len(self._cur_typed) - lcp
        add = target[lcp:]
        if bs > 0 and not self._cur_user_touched and bs <= MAX_REFINEMENT_BACKSPACE:
            self.injector.backspace(bs)
            if add:
                self.injector.type_text(add)
            self._cur_typed = target
            return add
        if bs == 0 and add:
            self.injector.type_text(add)
            self._cur_typed = target
            return add
        # If user touched cursor, append only suffix beyond old length rather than backspacing
        if len(target) > len(self._cur_typed):
            tail = target[len(self._cur_typed):]
            self.injector.type_text(tail)
            self._cur_typed += tail
            return tail
        return ""

    def on_delta(self, delta: str, *, now: float | None = None) -> DictationOutcome:
        with self._lock:
            if not self.active or not delta:
                return DictationOutcome("ignored")
            tripped = self.check_fuse()
            if tripped is not None:
                return tripped

            t = time.monotonic() if now is None else now
            if not self._cur_raw:
                self._cur_first_delta_t = t
                self._cur_last_flush_t = t
            self._cur_raw += delta

            # Defer injection while user is actively composing CJK Pinyin/IME text
            if self._last_snap is not None and self._last_snap.ime_composing:
                return DictationOutcome("ignored", detail="ime_composing")

            # Hold back short prefixes that could still be a standalone control command
            if not self._cur_typed and is_potential_control_prefix(self._cur_raw):
                return DictationOutcome("ignored", detail="holding_potential_command")

            unflushed = len(self._cur_raw) - len(self._cur_typed)
            has_boundary = any(ch in _FLUSH_PUNCT for ch in delta)
            elapsed = t - self._cur_last_flush_t
            if has_boundary or unflushed >= self.min_flush_chars or elapsed >= self.flush_window_s:
                added = self._commit_prefix_to_target(self._cur_raw)
                self._cur_last_flush_t = t
                if added:
                    return DictationOutcome("typed", detail=added, new_text=self._cur_typed)
            return DictationOutcome("ignored", detail="buffered")

    def on_final(self, text: str, utterance_id: int | None = None) -> DictationOutcome:
        with self._lock:
            if not self.active:
                return DictationOutcome("ignored")
            tripped = self.check_fuse()
            if tripped is not None:
                return tripped

            final_text = (text or self._cur_raw).strip()
            if not final_text:
                self._reset_current()
                return DictationOutcome("ignored", detail="empty_final")

            if self._last_snap is not None and self._last_snap.ime_composing:
                self._reset_current()
                return DictationOutcome("ignored", detail="ime_composing")

            # Only evaluate standalone control commands when we haven't already typed body prose for this utterance
            cmd = match_standalone_command(final_text) if not self._cur_typed else None
            if cmd is not None:
                ctype, arg = cmd
                self._reset_current()
                if ctype == "send":
                    if not self.allow_voice_send:
                        return DictationOutcome("command", detail="send_blocked_by_toggle")
                    self.injector.press_enter()
                    self.segments.clear()
                    return DictationOutcome("command", detail="sent_enter")
                if ctype == "undo_last":
                    if not self.segments:
                        return DictationOutcome("command", detail="undo_empty")
                    last = self.segments.pop()
                    n = len(last.committed_text)
                    if n > 0 and not last.user_touched:
                        self.injector.backspace(n)
                    return DictationOutcome("command", detail="undo_last", old_text=last.committed_text, backspaces=n)
                if ctype == "newline":
                    self.injector.press_shift_enter()
                    return DictationOutcome("command", detail="newline")
                if ctype == "clear_all":
                    self.injector.select_all_and_delete()
                    self.segments.clear()
                    return DictationOutcome("command", detail="clear_all")
                if ctype == "visual_handoff":
                    self.exit("visual_handoff")
                    return DictationOutcome("command", detail="visual_handoff", handoff_text=arg)
                if ctype == "exit":
                    self.exit("voice_exit")
                    return DictationOutcome("command", detail="exit")

            added = self._commit_prefix_to_target(final_text)
            uid = int(utterance_id) if (utterance_id is not None and int(utterance_id) > 0) else self._next_local_uid
            if uid <= 0:
                self._next_local_uid -= 1
            seg = DictationSegment(
                utterance_id=uid,
                raw_text=final_text,
                committed_text=self._cur_typed,
                is_final=True,
                user_touched=self._cur_user_touched,
            )
            self.segments.append(seg)
            if len(self.segments) > 32:
                del self.segments[:-32]
            committed = seg.committed_text
            self._reset_current()
            return DictationOutcome("typed", detail=added or committed, new_text=committed)

    def on_refined(self, utterance_id: int, refined_text: str) -> DictationOutcome:
        """Apply bounded tail-only LCP Backspace refinement from Qwen3-ASR-0.6B."""
        with self._lock:
            if not self.active:
                return DictationOutcome("ignored", detail="not_active")
            tripped = self.check_fuse()
            if tripped is not None:
                return tripped
            if self._last_snap is not None and self._last_snap.ime_composing:
                return DictationOutcome("ignored", detail="ime_composing")

            cand = str(refined_text or "").strip()
            if not cand:
                return DictationOutcome("ignored", detail="empty_refined")
            # Refuse retroactive edits if a newer utterance has already begun typing
            if self._cur_typed:
                return DictationOutcome("ignored", detail="next_utterance_already_typing")
            if not self.segments:
                return DictationOutcome("ignored", detail="no_segments")
            tail = self.segments[-1]
            if tail.utterance_id != int(utterance_id):
                return DictationOutcome("ignored", detail="not_tail")
            if tail.user_touched:
                return DictationOutcome("ignored", detail="user_touched")
            old = tail.committed_text
            if cand == old:
                return DictationOutcome("ignored", detail="unchanged")

            lcp = common_prefix_len(old, cand)
            bs = len(old) - lcp
            # Bounded safety guard against ASR hallucination deleting large spans
            if bs > MAX_REFINEMENT_BACKSPACE:
                return DictationOutcome("ignored", detail=f"edit_too_large:{bs}")
            if len(old) >= 6 and len(cand) <= 2:
                return DictationOutcome("ignored", detail="candidate_too_short")

            add = cand[lcp:]
            if bs > 0:
                self.injector.backspace(bs)
            if add:
                self.injector.type_text(add)
            tail.committed_text = cand
            return DictationOutcome("refined", detail=f"{old} -> {cand}", old_text=old, new_text=cand, backspaces=bs)
