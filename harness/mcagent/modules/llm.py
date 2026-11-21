"""Model fallback: a direct DeepSeek chat call, no legacy planner involved.

The old version wrapped ``RuntimePlanner`` -> ``OpenAIPlanner`` ->
``strategy_hint`` -> ``strategy.describe``; that dragged the whole old strategy
layer into every model call.  This module talks to the API directly.
"""
from __future__ import annotations

import json
import os
import threading
import time
import urllib.error
import urllib.request

SYSTEM_PROMPT = (
    "You are controlling a Minecraft bot. Reply with ONE JSON object:\n"
    '{"action": "<dig|move_to|place|craft|attack|control|wait>", '
    '"args": {...}, "reason": "short"}\n'
    "Rules: dig needs pos [x,y,z]; move_to needs pos and range; craft needs "
    "item; attack needs entity_id. Only pick actions that make sense for the "
    "observation. Never invent block coordinates that are not near the bot."
)


class ModelFallback:
    """Rate-limited, hard-timeout LLM fallback used when the rules fail."""

    def __init__(self, planner=None, *, clock=None, min_interval_s: float = 10.0,
                 max_calls: int = 0, timeout_s: float = 12.0, model=None,
                 base_url=None, api_key=None):
        self.planner = planner        # kept for signature compatibility only
        self.clock = clock or time.monotonic
        self.min_interval_s = min_interval_s
        self.max_calls = max_calls
        self.timeout_s = timeout_s
        self.calls = 0
        self.last_call = -1e9
        self.last_error = None
        self.model = model or os.environ.get("LLM_MODEL", "deepseek-flash")
        self.base_url = (base_url or os.environ.get("LLM_BASE_URL")
                         or "https://api.deepseek.com/v1").rstrip("/")
        self.api_key = (api_key or os.environ.get("LLM_API_KEY")
                        or os.environ.get("OPENAI_API_KEY") or "")

    @property
    def available(self) -> bool:
        if not self.api_key:
            return False
        if self.max_calls and self.calls >= self.max_calls:
            return False
        return (self.clock() - self.last_call) >= self.min_interval_s

    # ---- the call ---------------------------------------------------------

    def _request(self, observation) -> dict | None:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user",
                 "content": json.dumps(observation, ensure_ascii=False,
                                       default=str)[:6000]},
            ],
            "temperature": 0.2,
            "max_tokens": 200,
        }
        req = urllib.request.Request(
            self.base_url + "/chat/completions",
            json.dumps(payload).encode(),
            {"Content-Type": "application/json",
             "Authorization": "Bearer " + self.api_key},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                body = json.loads(resp.read().decode())
        except (urllib.error.URLError, OSError, ValueError) as exc:
            self.last_error = str(exc)[:200]
            return None
        try:
            text = body["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            self.last_error = "bad response shape"
            return None
        return _parse_decision(text)

    def ask(self, observation):
        """Return a decision dict or None. Never raises, never blocks long."""
        if not self.available:
            return None
        self.calls += 1
        self.last_call = self.clock()
        box: list = []

        def call():
            try:
                box.append(self._request(observation))
            except Exception:  # noqa: BLE001
                box.append(None)

        worker = threading.Thread(target=call, name="model-ask", daemon=True)
        worker.start()
        worker.join(self.timeout_s + 1.0)
        if worker.is_alive():
            return None
        return box[0] if box else None


def _parse_decision(text: str) -> dict | None:
    if not text:
        return None
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get("action"):
        return None
    args = data.get("args")
    return {"action": str(data["action"]),
            "args": args if isinstance(args, dict) else {},
            "reason": str(data.get("reason") or "")}
