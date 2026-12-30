"""Hotword correction utility shared by Dictation Mode (`user.text.refined`) and voice delegation.

Loads user-editable `titan/hotwords.json` with mtime-based hot reload so users can add domain
vocabulary at any time without restarting Freefall.
"""
from __future__ import annotations

import json
from pathlib import Path
import re

DEFAULT_HOTWORDS_PATH = Path(__file__).resolve().with_name("hotwords.json")

_CACHE_PATH: Path | None = None
_CACHE_MTIME: float = -1.0
_CACHE_DATA: dict = {"asr_context": "", "replacements": {}}


def load_hotwords(path: Path | None = None) -> dict:
    global _CACHE_PATH, _CACHE_MTIME, _CACHE_DATA
    target = Path(path) if path is not None else DEFAULT_HOTWORDS_PATH
    try:
        st = target.stat()
        if _CACHE_PATH == target and st.st_mtime == _CACHE_MTIME:
            return _CACHE_DATA
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {"asr_context": "", "replacements": {}}
        ctx = str(raw.get("asr_context") or "").strip()
        reps = raw.get("replacements")
        clean_reps: dict[str, str] = {}
        if isinstance(reps, dict):
            for k, v in reps.items():
                ks, vs = str(k or "").strip(), str(v or "").strip()
                if ks and vs and ks != vs:
                    clean_reps[ks] = vs
        _CACHE_PATH = target
        _CACHE_MTIME = st.st_mtime
        _CACHE_DATA = {"asr_context": ctx, "replacements": clean_reps}
        return _CACHE_DATA
    except (OSError, ValueError, TypeError):
        return {"asr_context": "", "replacements": {}}


def apply_hotwords(text: str, *, path: Path | None = None) -> str:
    """Apply boundary-safe phrase replacements from `hotwords.json` (longest keys first)."""
    if not text:
        return text
    reps = load_hotwords(path).get("replacements") or {}
    if not reps:
        return text
    out = str(text)
    for src in sorted(reps.keys(), key=len, reverse=True):
        dst = reps[src]
        if src.isascii() and src.isalnum():
            # Case-insensitive word-boundary replace for pure ASCII tokens (lambda prevents backslash-escape errors in dst)
            out = re.sub(rf"(?<![A-Za-z0-9]){re.escape(src)}(?![A-Za-z0-9])", lambda _m, _d=dst: _d, out, flags=re.I)
        else:
            if src in out:
                out = out.replace(src, dst)
    return out
