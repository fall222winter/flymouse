"""Stateless JSON-Schema Semantic Intent Router (Dedicated llama-server Slot 1).

Pure 3-enum classification on `id_slot=1` (completely isolated from FocusBrain's
visual `id_slot=0` KV cache). Never paraphrases, rewrites, or strips the user's
utterance — the verbatim (hotword-normalized) utterance flows straight to FocusBrain.

Contract:
  Input:  {state, active_task, recent_tasks, utterance}
  Output: RouteDecision(intent, goal_type, complexity, task)
  Downstream immutable task contract: GoalSpec(text, goal_type, complexity, source)
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import http.client
import json
import os
import threading
import time
from typing import Sequence
from urllib.parse import urlparse

VALID_INTENTS = frozenset({"ignore", "new_task", "append", "redirect", "cancel", "enter_dictation"})
VALID_GOAL_TYPES = frozenset({"act", "annotate", "answer", "dictate"})
VALID_COMPLEXITIES = frozenset({"simple", "complex"})

ROUTER_SLOT_ID = 1

ROUTE_JSON_SCHEMA: dict = {
    "type": "json_schema",
    "json_schema": {
        "name": "freefall_voice_route",
        "strict": True,
        "schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "intent": {
                    "type": "string",
                    "enum": ["ignore", "new_task", "append", "redirect", "cancel", "enter_dictation"],
                },
                "goal_type": {
                    "type": "string",
                    "enum": ["act", "annotate", "answer", "dictate"],
                },
                "complexity": {
                    "type": "string",
                    "enum": ["simple", "complex"],
                },
            },
            "required": ["intent", "goal_type", "complexity"],
        },
    },
}

ROUTER_SYSTEM_PROMPT = (
    "Stateless intent classifier for a Windows desktop voice agent. Output ONLY the 3-enum JSON object.\n"
    "`intent`:\n"
    "- `ignore`: no computer request (casual remarks, approval/backchannel while watching, venting/profanity/rhetorical scolding like '谁让你关的'/'怎么点错了'/'很难吗' with no new action, noise).\n"
    "- `cancel`: stop/abort/freeze the current action.\n"
    "- `enter_dictation`: enter live speech-to-text typing into a text box.\n"
    "- `append`: ONLY when `state`==`VISUAL_AGENT`; finish current task first, then run a follow-up step.\n"
    "- `redirect`: ONLY when `state`==`VISUAL_AGENT`; explicit actionable mid-flight correction or new target overriding the running step.\n"
    "- `new_task`: actionable desktop request (including referring back to `recent_tasks` to continue/finish/retry).\n"
    "`goal_type`: `annotate` (overlay highlight/circle/box/arrow only), `answer` (read/explain/summarize screen only), "
    "`dictate` (live typing), `act` (click/open/switch/type/browse/scroll).\n"
    "`complexity`: `simple` (1-step action, window switch, single annotation, brief Q&A) or `complex` (multi-step workflow/comparison)."
)


@dataclass(frozen=True)
class GoalSpec:
    text: str
    goal_type: str = "act"
    complexity: str = "simple"
    source: str = "model"

    def normalized(self) -> "GoalSpec":
        gt = self.goal_type if self.goal_type in VALID_GOAL_TYPES else "act"
        cx = self.complexity if self.complexity in VALID_COMPLEXITIES else "simple"
        return GoalSpec(
            text=" ".join(str(self.text or "").split()).strip(),
            goal_type=gt,
            complexity=cx,
            source=str(self.source or "model"),
        )

    def to_dict(self) -> dict:
        n = self.normalized()
        return {
            "text": n.text,
            "goal_type": n.goal_type,
            "complexity": n.complexity,
            "source": n.source,
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":"))

    @classmethod
    def from_dict(cls, data: dict | None, *, default_text: str = "", default_source: str = "model") -> "GoalSpec":
        if not isinstance(data, dict):
            return cls(text=default_text, source=default_source).normalized()
        return cls(
            text=str(data.get("text") or default_text),
            goal_type=str(data.get("goal_type") or "act"),
            complexity=str(data.get("complexity") or "simple"),
            source=str(data.get("source") or default_source),
        ).normalized()

    @classmethod
    def from_json(cls, raw: str | None, *, default_text: str = "", default_source: str = "model") -> "GoalSpec":
        if not raw:
            return cls(text=default_text, source=default_source).normalized()
        try:
            obj = json.loads(raw)
        except ValueError:
            return cls(text=default_text, source=default_source).normalized()
        return cls.from_dict(obj, default_text=default_text, default_source=default_source)


@dataclass(frozen=True)
class RouteDecision:
    intent: str
    goal_type: str
    complexity: str
    task: str
    latency_ms: int = 0
    cached_tokens: int | None = None
    raw_source: str = "llm"

    def to_goal_spec(self, *, source: str = "model") -> GoalSpec:
        return GoalSpec(
            text=self.task,
            goal_type=self.goal_type,
            complexity=self.complexity,
            source=source,
        ).normalized()


def _parse_route_json(raw_content: str, *, state: str, utterance: str) -> tuple[str, str, str, str]:
    text = (raw_content or "").strip()
    if text.startswith("```"):
        lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
        text = "\n".join(lines).strip()
    obj = json.loads(text)
    if not isinstance(obj, dict):
        raise ValueError("router output is not a JSON object")
    intent = str(obj.get("intent") or "").strip().lower()
    goal_type = str(obj.get("goal_type") or "act").strip().lower()
    complexity = str(obj.get("complexity") or "simple").strip().lower()

    if intent not in VALID_INTENTS:
        raise ValueError(f"invalid intent {intent!r}")
    if goal_type not in VALID_GOAL_TYPES:
        goal_type = "act"
    if complexity not in VALID_COMPLEXITIES:
        complexity = "simple"

    # Enforce state invariants regardless of model output; never rewrite user's verbatim utterance.
    if state != "VISUAL_AGENT" and intent in ("append", "redirect"):
        intent = "new_task"
    if intent in ("ignore", "cancel"):
        task = ""
    elif intent == "enter_dictation":
        goal_type = "dictate"
        task = ""
    else:
        task = utterance
    return intent, goal_type, complexity, task


class IntentRouter:
    """Persistent Keep-Alive client to local llama-server slot 1 for stateless semantic routing."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        api_key: str | None = None,
        model: str = "qwen4-35b-a3b",
        slot_id: int = ROUTER_SLOT_ID,
        timeout_s: float = 6.0,
    ) -> None:
        self._explicit_base_url = base_url
        self._explicit_api_key = api_key
        self.model = model
        self.slot_id = int(slot_id)
        self.timeout_s = float(timeout_s)
        self._lock = threading.Lock()
        self._conn: http.client.HTTPConnection | None = None
        self._conn_host: tuple[str, int] | None = None

    def _resolve_endpoint(self) -> tuple[str, str]:
        base = (self._explicit_base_url or os.environ.get("FREEFALL_OPENAI_COMPATIBLE_BASE_URL") or "").strip()
        key = (self._explicit_api_key or os.environ.get("OPENAI_COMPATIBLE_API_KEY") or "").strip()
        return base, key

    def is_configured(self) -> bool:
        base, key = self._resolve_endpoint()
        return bool(base and key)

    def _build_payload(
        self,
        *,
        utterance: str,
        state: str,
        active_task: str,
        recent_tasks: Sequence[tuple[str, str, str]],
    ) -> dict:
        recent_list = [
            {"task": t[:120], "status": code, "summary": summ[:80]}
            for (t, code, summ) in list(recent_tasks)[-2:]
        ]
        user_obj = {
            "state": state,
            "active_task": active_task[:160] if state == "VISUAL_AGENT" else "",
            "recent_tasks": recent_list,
            "utterance": utterance[:400],
        }
        return {
            "model": self.model,
            "messages": [
                {"role": "system", "content": ROUTER_SYSTEM_PROMPT},
                {"role": "user", "content": json.dumps(user_obj, ensure_ascii=False, separators=(",", ":"))},
            ],
            "temperature": 0.0,
            "max_tokens": 40,
            "stream": False,
            "cache_prompt": True,
            "id_slot": self.slot_id,
            "reasoning_budget_tokens": 0,
            "response_format": ROUTE_JSON_SCHEMA,
        }

    def _close_conn_locked(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
            self._conn_host = None

    def _post_sync(self, base_url: str, api_key: str, payload: dict, *, timeout_s: float | None = None) -> dict:
        parsed = urlparse(base_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        path = parsed.path.rstrip("/") + "/chat/completions"
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req_timeout = float(timeout_s) if timeout_s is not None else self.timeout_s
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            "Connection": "keep-alive",
        }
        with self._lock:
            for attempt in range(2):
                if self._conn is None or self._conn_host != (host, port):
                    self._close_conn_locked()
                    cls = http.client.HTTPSConnection if parsed.scheme == "https" else http.client.HTTPConnection
                    self._conn = cls(host, port, timeout=req_timeout)
                    self._conn_host = (host, port)
                else:
                    self._conn.timeout = req_timeout
                    if getattr(self._conn, "sock", None) is not None:
                        self._conn.sock.settimeout(req_timeout)
                try:
                    self._conn.request("POST", path, body=body, headers=headers)
                    resp = self._conn.getresponse()
                    raw = resp.read().decode("utf-8", "replace")
                    if resp.status != 200:
                        raise RuntimeError(f"HTTP {resp.status}: {raw[:180]}")
                    return json.loads(raw)
                except Exception:
                    self._close_conn_locked()
                    if attempt == 0:
                        continue
                    raise
        raise RuntimeError("unreachable")

    def warmup_sync(self, *, timeout_s: float = 12.0) -> bool:
        """Prime slot 1's static system-prompt KV cache & JSON-Schema grammar once at startup."""
        base_url, api_key = self._resolve_endpoint()
        if not base_url or not api_key:
            return False
        t0 = time.perf_counter()
        payload = self._build_payload(utterance="嗯", state="IDLE", active_task="", recent_tasks=())
        try:
            data = self._post_sync(base_url, api_key, payload, timeout_s=timeout_s)
            ms = round((time.perf_counter() - t0) * 1000)
            usage = data.get("usage") if isinstance(data, dict) else {}
            ptok = usage.get("prompt_tokens") if isinstance(usage, dict) else None
            print(f"[语义路由/预热] slot={self.slot_id} ready in {ms} ms (prompt_tokens={ptok})", flush=True)
            return True
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000)
            print(f"[语义路由/预热降级] {type(exc).__name__}: {exc} ({ms} ms)", flush=True)
            return False

    async def warmup(self, *, timeout_s: float = 12.0) -> bool:
        return await asyncio.to_thread(self.warmup_sync, timeout_s=timeout_s)

    def route_sync(
        self,
        *,
        utterance: str,
        state: str = "IDLE",
        active_task: str = "",
        recent_tasks: Sequence[tuple[str, str, str]] = (),
    ) -> RouteDecision:
        clean = " ".join(str(utterance or "").split()).strip()
        if not clean:
            return RouteDecision("ignore", "act", "simple", "", latency_ms=0, raw_source="empty")
        base_url, api_key = self._resolve_endpoint()
        if not base_url or not api_key:
            fallback_intent = "redirect" if state == "VISUAL_AGENT" else "new_task"
            return RouteDecision(fallback_intent, "act", "simple", clean, latency_ms=0, raw_source="fallback")

        t0 = time.perf_counter()
        payload = self._build_payload(
            utterance=clean,
            state=state,
            active_task=active_task,
            recent_tasks=recent_tasks,
        )
        try:
            data = self._post_sync(base_url, api_key, payload)
            content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
            intent, goal_type, complexity, task = _parse_route_json(content, state=state, utterance=clean)
            cached = None
            usage = data.get("usage")
            if isinstance(usage, dict):
                det = usage.get("prompt_tokens_details")
                if isinstance(det, dict) and det.get("cached_tokens") is not None:
                    cached = int(det["cached_tokens"])
            if cached is None and isinstance(data.get("timings"), dict) and data["timings"].get("cache_n") is not None:
                cached = int(data["timings"]["cache_n"])
            ms = round((time.perf_counter() - t0) * 1000)
            return RouteDecision(
                intent=intent,
                goal_type=goal_type,
                complexity=complexity,
                task=task,
                latency_ms=ms,
                cached_tokens=cached,
                raw_source="llm",
            )
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000)
            print(f"[语义路由/降级] {type(exc).__name__}: {exc} ({ms} ms)", flush=True)
            fallback_intent = "redirect" if state == "VISUAL_AGENT" else "new_task"
            return RouteDecision(fallback_intent, "act", "simple", clean, latency_ms=ms, raw_source="fallback")

    async def route(
        self,
        *,
        utterance: str,
        state: str = "IDLE",
        active_task: str = "",
        recent_tasks: Sequence[tuple[str, str, str]] = (),
    ) -> RouteDecision:
        return await asyncio.to_thread(
            self.route_sync,
            utterance=utterance,
            state=state,
            active_task=active_task,
            recent_tasks=recent_tasks,
        )

    def close(self) -> None:
        with self._lock:
            self._close_conn_locked()
