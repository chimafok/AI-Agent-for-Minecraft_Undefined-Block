"""Failure handler: classify, retry, replan — and never end the session.

Merges the old "detection process" and "post-check" responsibilities.  Two loop
detectors run here:

- simple repetition (same action N times in a row);
- periodic patterns (A B C A B C), detected by comparing the recent action
  sequence against its own shifts.
"""
from __future__ import annotations

import time

from ..api import MinecraftError, TransportError


RETARGET_CODES = {
    # Terrain hazards (water/lava under the target) are not "unknown": forget
    # the coordinate and pick another, do not waste a model call on them.
    "unsafe_floor", "hazard_below", "lava_nearby", "hazard_ahead",
    "cave_ahead", "blocked",
    # The table click was ignored because we stand too far from it; retrying
    # the same craft just burns steps, so retarget and let the loop walk there.
    "no_window", "need_move", "need_crafting_table",
    # A chunk we are not standing in never loads by retrying: forget the
    # coordinate and pick a target in reach.
    "not_loaded", "too_far", "path_not_found",
    # The pickaxe/axe snapped: the tool chain will simply craft a new one, so
    # retarget instead of retrying the same dig with a missing tool.
    "tool_broke", "tool_broken", "no_tool", "tool_required",
    # The dig was refused because the pickaxe tier is too low: do not repeat
    # the same dig, switch to crafting/another target instead.
    "wrong_tool", "nothing_to_dig", "not_diggable", "invalid_target",
}
RETRYABLE = {
    "busy", "timeout", "transport_error", "not_ready", "not_loaded",
    "interrupted", "temporarily_unavailable", "server_error",
}
RETARGET = {
    "path_not_found", "stalled", "nothing_to_dig", "out_of_reach",
    "out_of_range", "no_station", "invalid_target", "postcondition_failed",
    "dig_unconfirmed",
}
REPLAN = {
    "missing_ingredients", "no_recipe", "need_crafting_table", "missing_item",
    "inventory_full", "no_support", "occupied", "ungrounded_target",
}
FATAL_ENV = {"invalid_token", "http_401", "http_403", "wrong_server"}


class FailureHandler:
    def __init__(self, *, sleep=time.sleep, clock=time.monotonic):
        self.sleep = sleep
        self.clock = clock
        self.retries = 0
        self.max_retries = 2
        self.last_retry_at = 0.0

    def handle(self, action: str, error: dict | None, board) -> dict:
        """Return {kind, action, args, pause_s, reason}."""
        code = (error or {}).get("code", "unknown")
        board.remember_loop(action, code)
        if self.is_loop(board):
            board.cache["loop_history"].clear()
            return {"kind": "model", "reason": f"loop detected on {code}"}
        if code in FATAL_ENV:
            return {"kind": "relogin", "reason": code}
        if code in RETARGET_CODES:
            return {"kind": "retarget", "pause_s": 0,
                    "reason": f"retarget after {code}"}
        if code in RETRYABLE:
            self.retries += 1
            if self.retries <= self.max_retries:
                return {"kind": "retry", "pause_s": 1.0,
                        "reason": f"retryable {code}"}
            self.retries = 0
            return {"kind": "pause", "pause_s": 3.0,
                    "reason": f"{code} persisted, backing off"}
        if code in RETARGET:
            return {"kind": "retarget", "reason": f"target failed: {code}"}
        if code in REPLAN:
            return {"kind": "replan", "reason": f"plan needs rework: {code}"}
        if code in ("dead", "death_detected"):
            return {"kind": "respawn", "pause_s": 2.0,
                    "reason": "died; wait for respawn"}
        # Unknown: ask the model once, then keep going.
        return {"kind": "model", "reason": f"unhandled error {code}"}

    # ---- loop detection --------------------------------------------------

    def is_loop(self, board) -> bool:
        history = [entry for entry in board.loop_history() if entry[1]]
        if len(history) < 4:
            return False
        actions = [entry[0] for entry in history]
        # 1) same action repeating
        if len(set(actions[-4:])) == 1:
            return True
        # 2) periodic pattern: find the smallest period p that repeats twice
        recent = actions[-8:]
        for period in range(2, len(recent) // 2 + 1):
            tail = recent[-period:]
            prev = recent[-2 * period:-period]
            if tail == prev:
                return True
        return False


def classify(exc: BaseException) -> dict:
    """Turn any exception into the error dict the handler expects."""
    if isinstance(exc, (MinecraftError, TransportError)):
        return {"code": getattr(exc, "code", type(exc).__name__),
                "message": str(exc)[:400],
                "details": getattr(exc, "details", {}) or {}}
    return {"code": type(exc).__name__, "message": str(exc)[:400]}
