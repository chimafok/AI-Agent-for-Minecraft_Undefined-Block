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
        """Return {kind, action, args, pause_s, reason}.

        Strategy is looked up in the POLICY table; the per-code if/elif chain
        that used to live here was the same knowledge spread over branches.
        """
        code = (error or {}).get("code", "unknown")
        # Simple top-level trigger: five failures in a row means whatever the
        # rules are doing is not working - ask the model.
        try:
            self.consecutive_failures = getattr(
                self, "consecutive_failures", 0) + 1
        except Exception:  # noqa: BLE001
            self.consecutive_failures = 1
        if self.consecutive_failures >= 5:
            self.consecutive_failures = 0
            return {"kind": "model",
                    "reason": f"{self.consecutive_failures or 5} consecutive failures"}
        # Death / disconnect are not "loops": the only correct response is to
        # wait for the respawn or re-login, and it must outrank the loop
        # detector (which used to turn every death into a model call).
        if code in ("dead", "death_detected", "not_connected"):
            return {"kind": "respawn", "pause_s": 2.0,
                    "reason": f"{code}; wait for respawn"}
        board.remember_loop(action, code)
        if self.is_loop(board):
            board.cache["loop_history"].clear()
            return {"kind": "model", "reason": f"loop detected on {code}"}
        if code in FATAL_ENV:
            return {"kind": "relogin", "reason": code}

        rule = POLICY.get(code)
        if rule is None:
            # Legacy sets still cover codes the table does not name yet.
            if code in RETARGET_CODES:
                rule = {"kind": "retarget"}
            elif code in RETRYABLE:
                rule = {"kind": "retry", "pause_s": 1.0}
            elif code in RETARGET:
                rule = {"kind": "retarget"}
            elif code in REPLAN:
                rule = {"kind": "replan"}
        if rule is None:
            return {"kind": "model", "reason": f"unhandled error {code}"}

        kind = rule.get("kind", "retarget")
        if kind == "retry":
            self.retries += 1
            if self.retries > self.max_retries:
                self.retries = 0
                return {"kind": "pause", "pause_s": 3.0,
                        "reason": f"{code} persisted, backing off"}
        return {"kind": kind,
                "pause_s": rule.get("pause_s", 0),
                "block": rule.get("block", ()),
                "reason": f"{kind} after {code}"}

    # ---- loop detection --------------------------------------------------

    def note_success(self) -> None:
        self.consecutive_failures = 0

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
        # 3) the same action failing 3 times in a row is already a loop: the
        # rules have had their chance, ask the model.
        if len(actions) >= 3 and len(set(actions[-3:])) == 1:
            return True
        return False


# ---------------------------------------------------------------------------
# Failure policy: the single place that maps (action, error code) to a
# strategy.  engine._handle_failure used to be an if/elif chain that grew a
# new branch per bug; this table is the same knowledge in one readable place.
# ---------------------------------------------------------------------------
# kind: "retry" (same action again), "retarget" (different target),
#       "replan" (rethink the task), "model" (ask the LLM), "respawn"
# block: action categories whose failing target must be blacklisted
POLICY = {
    # terrain refused a dig: never that cell again
    "unsafe_floor":  {"kind": "retarget", "block": ("dig", "tunnel")},
    "lava_nearby":   {"kind": "retarget", "block": ("dig", "tunnel")},
    "hazard_ahead":  {"kind": "retarget", "block": ("dig", "tunnel")},
    "cave_ahead":    {"kind": "retarget", "block": ("tunnel", "descend",
                                                    "dig")},
    "blocked":       {"kind": "retarget", "block": ("tunnel", "descend",
                                                    "dig")},
    "nothing_to_dig": {"kind": "retarget", "block": ("dig",)},
    "not_diggable":  {"kind": "retarget", "block": ("dig",)},
    "not_loaded":    {"kind": "retarget", "block": ("dig", "move_to")},
    "too_far":       {"kind": "retarget", "block": ("dig", "move_to")},
    "out_of_reach":  {"kind": "retarget", "block": ("dig",)},
    "invalid_target": {"kind": "retarget", "block": ("dig",)},
    "no_target":     {"kind": "retarget", "block": ("attack",)},
    "wrong_tool":    {"kind": "replan",   "block": ()},
    "no_fuel":       {"kind": "replan",   "block": ()},
    "no_furnace":    {"kind": "replan",   "block": ()},
    "missing_ingredients": {"kind": "replan", "block": ()},
    "need_move":     {"kind": "retarget", "block": ()},
    "need_crafting_table": {"kind": "retarget", "block": ()},
    "no_window":     {"kind": "retarget", "block": ()},
    "probe_unknown": {"kind": "retarget", "block": ("dig",)},
    "stalled":       {"kind": "retarget", "block": ("dig", "move_to")},
    "path_not_found": {"kind": "retarget", "block": ("move_to",)},
    "interrupted":   {"kind": "retry",    "pause_s": 1.0, "block": ()},
    "temporarily_unavailable": {"kind": "retry", "pause_s": 1.0, "block": ()},
    "server_error":  {"kind": "retry",    "pause_s": 1.0, "block": ()},
    "path_timeout":  {"kind": "retry",    "pause_s": 1.0, "block": ()},
    "dead":          {"kind": "respawn",  "pause_s": 2.0, "block": ()},
    "not_connected": {"kind": "respawn",  "pause_s": 2.0, "block": ()},
    "not_ready":     {"kind": "retry",    "pause_s": 1.0, "block": ()},
}

# codes that should wake the model only after the loop detector has spoken
DEFAULT_POLICY = {"kind": "model"}


def classify(exc: BaseException) -> dict:
    """Turn any exception into the error dict the handler expects."""
    if isinstance(exc, (MinecraftError, TransportError)):
        return {"code": getattr(exc, "code", type(exc).__name__),
                "message": str(exc)[:400],
                "details": getattr(exc, "details", {}) or {}}
    return {"code": type(exc).__name__, "message": str(exc)[:400]}
