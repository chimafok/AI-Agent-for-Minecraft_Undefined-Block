"""有次数和时间边界的恢复策略，以及运行日志脱敏。"""
from __future__ import annotations

import json
import re
from collections import Counter
from math import floor

from .api import valid_position


GATHER_FAILURE_LIMIT = 2


def gathering_target(decision):
    if not decision:
        return None
    skill = decision.get("reason", "").partition(" ")[0]
    args = decision.get("args", {})
    if skill == "pick_up" and "entity_id" in args:
        return "entity", (args["entity_id"],)
    if skill in {"approach_resource", "collect"} and "pos" in args:
        return "block", tuple(args["pos"])
    return None


def local_route(decision):
    if not decision:
        return False
    args = decision["args"]
    if decision["action"] == "control":
        return "land_at" in args
    if decision["action"] != "move_to":
        return False
    return ("arrive_within" in args or ("entity_id" in args and decision.get("reason", "").startswith("pick_up ")))


def spatial_attempt(decision):
    """Identify a dig or move across retries, independent of its reason."""
    if not decision:
        return None
    name, args = decision["action"], decision["args"]
    if name == "control" and "land_at" in args:
        return name, tuple(args["land_at"]), None
    if name not in {"move_to", "dig"}:
        return None
    if name == "move_to" and "entity_id" in args:
        return name, (args["entity_id"],), max(2, args.get("range", 1))
    pos = args.get("pos", [args.get(axis) for axis in ("x", "y", "z")])
    return name, tuple(pos), args.get("range", 1) if name == "move_to" else None


def movement_cell(decision):
    """A destination cell independent of which movement command requests it."""
    if decision["action"] not in {"move_to", "control"}:
        return None
    attempt = spatial_attempt(decision)
    return tuple(map(floor, attempt[1])) if attempt and valid_position(attempt[1]) else None


def sanitize(value, secrets=()):
    if isinstance(value, dict):
        sensitive = {"password", "passwd", "token", "authorization", "api_key", "access_token",
                     "refresh_token", "mc_agent_password", "llm_api_key"}
        return {key: "[REDACTED]" if str(key).lower().replace("-", "_") in sensitive
                else sanitize(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize(item, secrets) for item in value]
    if isinstance(value, str):
        for secret in secrets:
            if isinstance(secret, str) and secret:
                value = value.replace(secret, "[REDACTED]")
        return re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*", "Bearer [REDACTED]", value)
    return value


class RecoveryPolicy:
    """恢复只安排等待、重查或停止，从不重放游戏动作。"""

    def __init__(self, *, max_attempts=3, max_seconds=30):
        if not isinstance(max_attempts, int) or isinstance(max_attempts, bool) or max_attempts < 1:
            raise ValueError("max_attempts 必须是正整数")
        if not isinstance(max_seconds, (int, float)) or isinstance(max_seconds, bool) or not 0 < max_seconds < float("inf"):
            raise ValueError("max_seconds 必须是有限正数")
        self.max_attempts, self.max_seconds = max_attempts, max_seconds
        self.attempts, self.started = Counter(), {}

    @staticmethod
    def key(error, decision):
        return json.dumps([error.get("code"), (decision or {}).get("action"),
                           (decision or {}).get("args", {})], sort_keys=True, ensure_ascii=False)

    def handle(self, error, *, decision=None, now=0, remaining_seconds=float("inf"), retry_until_deadline=False):
        code = error.get("code", "unknown_error")
        key = self.key(error, decision)
        self.attempts[key] += 1
        self.started.setdefault(key, now)
        if code in {"dead", "death_loop_cooldown", "invalid_token", "http_401", "http_403", "wrong_server"}:
            return {"action": "stop", "reason": code, "delay": 0}
        if not retry_until_deadline and (self.attempts[key] >= self.max_attempts
                                         or now - self.started[key] >= self.max_seconds):
            return {"action": "stop", "reason": "recovery_exhausted", "delay": 0}
        delay = 0
        if code in {"busy", "not_ready", "not_connected", "not_loaded"}:
            delay = 1
        elif code in {"transport_error", "uncertain_transport", "http_429", "http_500", "http_502", "http_503", "http_504", "planner_error"}:
            delay = 2 ** min(self.attempts[key] - 1, 2)
        if remaining_seconds <= 0 or delay >= remaining_seconds:
            return {"action": "stop", "reason": "time_budget", "delay": 0}
        return {"action": "observe" if delay else "replan", "reason": code, "delay": delay}

    def resolved(self, decision):
        """相同动作得到验证成功后，清除它的旧失败记录。"""
        action, args = decision.get("action"), decision.get("args", {})
        for key in list(self.attempts):
            _, prior_action, prior_args = json.loads(key)
            if prior_action == action and prior_args == args:
                self.attempts.pop(key, None)
                self.started.pop(key, None)

    def observed(self, *, idle):
        """必要观察已恢复后重置该恢复周期，模型错误另行计数。"""
        codes = {"not_ready", "not_connected", "transport_error", "not_loaded"}
        if idle:
            codes.add("busy")
        for key in list(self.attempts):
            code, action, _ = json.loads(key)
            if action is None and code in codes:
                self.attempts.pop(key, None)
                self.started.pop(key, None)
