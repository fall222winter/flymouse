"""Safe, low-latency Windows session_tools fast path for AmphionLive.

All app paths, URLs, and key chords are fixed local constants; the voice model
only chooses from strict whitelisted enums or validated public domains.
In preview (live=False) mode, no OS action is executed.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import ipaddress
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

from freefall.open_links import instant_link, link_error

APP_NAMES = (
    "Notepad",
    "Chrome",
    "Edge",
    "Calculator",
    "Explorer",
    "Terminal",
    "VSCode",
    "Paint",
    "Settings",
)

SWITCH_APP_NAMES = APP_NAMES + ("Codex", "WeChat", "Feishu")

SITES: dict[str, str] = {
    "GitHub": "https://github.com/",
    "Google": "https://www.google.com/",
    "Bing": "https://www.bing.com/",
    "Bilibili": "https://www.bilibili.com/",
    "YouTube": "https://www.youtube.com/",
    "Zhihu": "https://www.zhihu.com/",
    "Baidu": "https://www.baidu.com/",
    "ChatGPT": "https://chatgpt.com/",
    "Gemini": "https://gemini.google.com/",
    "arXiv": "https://arxiv.org/",
    "HuggingFace": "https://huggingface.co/",
    "Wikipedia": "https://www.wikipedia.org/",
}

# Process image stems (lowercased, without .exe) and fallback title keywords for switch_window.
WINDOW_MATCHERS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "Notepad": (("notepad",), ("记事本", "notepad")),
    "Chrome": (("chrome",), ("google chrome", "chrome")),
    "Edge": (("msedge",), ("microsoft edge", "edge")),
    "Calculator": (("calculatorapp", "calc", "applicationframehost"), ("计算器", "calculator")),
    "Explorer": (("explorer",), ("文件资源管理器", "file explorer")),
    "Terminal": (("windowsterminal", "powershell", "pwsh", "cmd"), ("windows powershell", "终端", "terminal")),
    "VSCode": (("code",), ("visual studio code",)),
    "Paint": (("mspaint",), ("画图", "paint")),
    "Settings": (("systemsettings", "applicationframehost"), ("设置", "settings")),
    "Codex": (("codex",), ("codex",)),
    "WeChat": (("wechat", "weixin"), ("微信", "wechat")),
    "Feishu": (("feishu", "lark"), ("飞书", "feishu")),
}

SCROLL_DIRECTIONS = ("up", "down")
SCROLL_AMOUNTS = ("small", "page", "edge")
TAB_ACTIONS = ("next", "previous", "new", "reopen")
NAV_ACTIONS = ("back", "forward", "reload", "find", "zoom_in", "zoom_out", "zoom_reset")
MEDIA_ACTIONS = ("play_pause", "volume_up", "volume_down", "mute")

VK_MEDIA_PLAY_PAUSE = 0xB3


def _enum_schema(name: str, description: str, fields: dict[str, tuple[str, ...]]) -> dict:
    return {
        "name": name,
        "description": description,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {k: {"type": "string", "enum": list(v)} for k, v in fields.items()},
            "required": list(fields.keys()),
        },
    }


SESSION_TOOLS: list[dict] = [
    _enum_schema(
        "open_app",
        "直接打开或启动常用 Windows 应用（仅限简单打开应用；若还需要后续页面内操作请用 delegate）。",
        {"app": APP_NAMES},
    ),
    _enum_schema(
        "switch_window",
        "将已打开的指定 Windows 应用窗口切到前台。",
        {"app": SWITCH_APP_NAMES},
    ),
    _enum_schema(
        "open_website",
        "用默认浏览器直接打开常用网站首页。",
        {"site": tuple(SITES.keys())},
    ),
    {
        "name": "open_domain",
        "description": "用默认浏览器打开用户说出的公网域名（例如 example.com 或 docs.python.org），仅限纯公网域名。",
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "domain": {"type": "string", "maxLength": 128},
            },
            "required": ["domain"],
        },
    },
    _enum_schema(
        "scroll_page",
        "在当前焦点窗口中向上或向下滚动页面（small 微滚、page 翻页、edge 到顶或到底）。",
        {"direction": SCROLL_DIRECTIONS, "amount": SCROLL_AMOUNTS},
    ),
    _enum_schema(
        "browser_tab",
        "在当前浏览器切换下一个/上一个标签页、新建标签页或恢复刚关闭的标签页（不关闭标签）。",
        {"action": TAB_ACTIONS},
    ),
    _enum_schema(
        "browser_nav",
        "在当前浏览器执行后退、前进、刷新、页内查找或页面缩放。",
        {"action": NAV_ACTIONS},
    ),
    _enum_schema(
        "media_control",
        "控制系统媒体播放/暂停或音量加减与静音。",
        {"action": MEDIA_ACTIONS},
    ),
]

TOOL_NAMES: frozenset[str] = frozenset(t["name"] for t in SESSION_TOOLS)


def is_fast_tool(event: dict) -> bool:
    return event.get("type") == "tool_call" and event.get("name") in TOOL_NAMES


def validate_public_domain(raw: str) -> str | None:
    """Validate and normalize a spoken public domain into an https/http URL, or None."""
    if not isinstance(raw, str):
        return None
    text = raw.strip().strip("。，！？.,!?;:'\"<>")
    if not text or len(text) > 128 or any(ord(c) < 32 or c.isspace() for c in text):
        return None
    url = instant_link(text)
    if not url or link_error(url) is not None:
        return None
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    host = parsed.hostname.lower().rstrip(".")
    if host in ("localhost",) or host.endswith((".local", ".internal", ".localhost", ".lan")):
        return None
    try:
        ipaddress.ip_address(host)
        return None
    except ValueError:
        pass
    if "." not in host:
        return None
    return url


def parse_fast_call(event: dict) -> tuple[str, dict] | None:
    """Validate an incoming tool_call event against the strict local schemas."""
    if not is_fast_tool(event):
        return None
    name = event["name"]
    args = event.get("arguments")
    if not isinstance(args, dict):
        return None
    if name == "open_app":
        app = args.get("app")
        return (name, {"app": app}) if set(args) == {"app"} and app in APP_NAMES else None
    if name == "switch_window":
        app = args.get("app")
        return (name, {"app": app}) if set(args) == {"app"} and app in SWITCH_APP_NAMES else None
    if name == "open_website":
        site = args.get("site")
        return (name, {"site": site}) if set(args) == {"site"} and site in SITES else None
    if name == "open_domain":
        if set(args) != {"domain"}:
            return None
        url = validate_public_domain(args.get("domain", ""))
        return (name, {"domain": args["domain"].strip(), "url": url}) if url else None
    if name == "scroll_page":
        d, a = args.get("direction"), args.get("amount")
        return (name, {"direction": d, "amount": a}) if set(args) == {"direction", "amount"} and d in SCROLL_DIRECTIONS and a in SCROLL_AMOUNTS else None
    if name == "browser_tab":
        act = args.get("action")
        return (name, {"action": act}) if set(args) == {"action"} and act in TAB_ACTIONS else None
    if name == "browser_nav":
        act = args.get("action")
        return (name, {"action": act}) if set(args) == {"action"} and act in NAV_ACTIONS else None
    if name == "media_control":
        act = args.get("action")
        return (name, {"action": act}) if set(args) == {"action"} and act in MEDIA_ACTIONS else None
    return None


def _resolve_app_command(app: str) -> tuple[str, list[str] | str] | None:
    if app == "Settings":
        return ("startfile", "ms-settings:")
    if app == "Notepad":
        return ("spawn", ["notepad.exe"])
    if app == "Calculator":
        return ("spawn", ["calc.exe"])
    if app == "Explorer":
        return ("spawn", ["explorer.exe"])
    if app == "Paint":
        return ("spawn", ["mspaint.exe"])
    if app == "Terminal":
        wt = shutil.which("wt.exe") or shutil.which("wt")
        return ("spawn", [wt] if wt else ["powershell.exe"])
    env = os.environ
    candidates: dict[str, list[Path]] = {
        "Chrome": [
            Path(env.get("ProgramFiles", r"C:\Program Files")) / r"Google\Chrome\Application\chrome.exe",
            Path(env.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / r"Google\Chrome\Application\chrome.exe",
            Path(env.get("LOCALAPPDATA", "")) / r"Google\Chrome\Application\chrome.exe",
        ],
        "Edge": [
            Path(env.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / r"Microsoft\Edge\Application\msedge.exe",
            Path(env.get("ProgramFiles", r"C:\Program Files")) / r"Microsoft\Edge\Application\msedge.exe",
        ],
        "VSCode": [
            Path(env.get("LOCALAPPDATA", "")) / r"Programs\Microsoft VS Code\Code.exe",
            Path(env.get("ProgramFiles", r"C:\Program Files")) / r"Microsoft VS Code\Code.exe",
        ],
    }
    for p in candidates.get(app, ()):
        if p.is_file():
            return ("spawn", [str(p)])
    fallback = {"Chrome": "chrome.exe", "Edge": "msedge.exe", "VSCode": "code.cmd"}.get(app)
    if fallback:
        hit = shutil.which(fallback)
        if hit:
            return ("spawn", [hit])
    return None


def _focus_window_win32(app: str) -> tuple[bool, str]:
    if sys.platform != "win32":
        return False, "仅支持 Windows 窗口切换"
    stems, title_hints = WINDOW_MATCHERS[app]
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    SW_RESTORE = 9

    EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    matches: list[tuple[int, int, str]] = []  # (priority, hwnd, title)

    def _proc_stem(pid: int) -> str:
        h = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(512)
            size = wintypes.DWORD(len(buf))
            if kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return Path(buf.value).stem.lower()
            return ""
        finally:
            kernel32.CloseHandle(h)

    def cb(hwnd, _lparam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if not title:
            return True
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        stem = _proc_stem(pid.value)
        tl = title.lower()
        # ApplicationFrameHost hosts UWP apps (Calculator, Settings); require title match for it.
        if stem == "applicationframehost":
            if any(h in tl for h in title_hints):
                matches.append((1, hwnd, title))
        elif stem in stems:
            matches.append((0, hwnd, title))
        elif any(h in tl for h in title_hints):
            matches.append((2, hwnd, title))
        return True

    user32.EnumWindows(EnumWindowsProc(cb), 0)
    if not matches:
        return False, f"未找到已打开的 {app} 窗口"
    matches.sort(key=lambda item: item[0])
    _, hwnd, title = matches[0]
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)
    # Brief Alt tap unlocks SetForegroundWindow when called from a background console.
    if not user32.SetForegroundWindow(hwnd):
        user32.keybd_event(0x12, 0, 0, 0)
        user32.keybd_event(0x12, 0, 2, 0)
        user32.SetForegroundWindow(hwnd)
    return True, f"已切换到窗口：{title[:60]}"


def _send_chord(keys: tuple[str, ...]) -> None:
    from freefall.act.events import OSEvent
    from freefall.act.windows import WindowsBackend

    be = WindowsBackend()
    for k in keys:
        be.post(OSEvent("key_down", key=k))
    for k in reversed(keys):
        be.post(OSEvent("key_up", key=k))


def _send_vk(vk: int) -> None:
    from freefall.act.windows import WindowsBackend

    be = WindowsBackend()
    be._dispatch(be._vk_inputs(vk, up=False) + be._vk_inputs(vk, up=True))


def _send_scroll(dy: int) -> None:
    from freefall.act.events import OSEvent
    from freefall.act.windows import WindowsBackend

    WindowsBackend().post(OSEvent("scroll", dy=dy))


def execute_fast_tool(name: str, args: dict, *, live: bool) -> tuple[str, str]:
    """Execute one validated fast tool locally. Returns (status, detail)."""
    t0 = time.perf_counter()

    def done(msg: str) -> tuple[str, str]:
        ms = round((time.perf_counter() - t0) * 1000)
        prefix = "" if live else "[预演未执行] "
        return "done", f"{prefix}{msg} ({ms} ms)"

    if name == "open_app":
        app = args["app"]
        spec = _resolve_app_command(app)
        if spec is None:
            return "failed", f"本机未找到应用：{app}"
        if not live:
            return done(f"将启动应用 {app}")
        kind, target = spec
        if kind == "startfile":
            os.startfile(target)
        else:
            subprocess.Popen(target, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return done(f"已启动应用 {app}")

    if name == "switch_window":
        app = args["app"]
        if not live:
            return done(f"将切换到已打开窗口 {app}")
        ok, detail = _focus_window_win32(app)
        return ("done" if ok else "failed"), detail

    if name == "open_website":
        site = args["site"]
        url = SITES[site]
        if not live:
            return done(f"将打开网站 {site} ({url})")
        os.startfile(url)
        return done(f"已打开网站 {site}")

    if name == "open_domain":
        url = args["url"]
        if not live:
            return done(f"将打开域名 {url}")
        os.startfile(url)
        return done(f"已打开域名 {url}")

    if name == "scroll_page":
        direction, amount = args["direction"], args["amount"]
        if not live:
            return done(f"将向{('上' if direction == 'up' else '下')}滚动 ({amount})")
        if amount == "edge":
            _send_chord(("control", "home" if direction == "up" else "end"))
        else:
            notches = 3 if amount == "small" else 12
            _send_scroll(notches if direction == "up" else -notches)
        return done(f"已向{('上' if direction == 'up' else '下')}滚动 ({amount})")

    if name == "browser_tab":
        action = args["action"]
        chords = {
            "next": ("control", "tab"),
            "previous": ("control", "shift", "tab"),
            "new": ("control", "t"),
            "reopen": ("control", "shift", "t"),
        }
        if not live:
            return done(f"将执行标签页操作 {action}")
        _send_chord(chords[action])
        return done(f"已执行标签页操作 {action}")

    if name == "browser_nav":
        action = args["action"]
        chords = {
            "back": ("option", "left"),
            "forward": ("option", "right"),
            "reload": ("control", "r"),
            "find": ("control", "f"),
            "zoom_in": ("control", "="),
            "zoom_out": ("control", "-"),
            "zoom_reset": ("control", "0"),
        }
        if not live:
            return done(f"将执行浏览器导航 {action}")
        _send_chord(chords[action])
        return done(f"已执行浏览器导航 {action}")

    if name == "media_control":
        action = args["action"]
        if not live:
            return done(f"将执行媒体控制 {action}")
        if action == "play_pause":
            _send_vk(VK_MEDIA_PLAY_PAUSE)
        else:
            key_map = {"volume_up": "volumeup", "volume_down": "volumedown", "mute": "mute"}
            _send_chord((key_map[action],))
        return done(f"已执行媒体控制 {action}")

    return "failed", f"未知快工具：{name}"
