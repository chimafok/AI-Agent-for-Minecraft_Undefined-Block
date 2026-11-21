"""Failure policy: data-driven decisions from the 33-log analysis.

Numbers that shaped this file (3050 steps, 1758 failures):
  * same action + same args retried 1336 times -> 0% success
  * same action with different args       -> ~10% success
  * a DIFFERENT action                    -> ~60% success
  * step success after k consecutive failures: 93%(k=0) 33%(k=1) 18%(k=2) 9%(k=3)
So: never repeat the same (action, args); after 2 failures blacklist and change
the action type; after 3 ask the model; some codes are hopeless from the start.
"""
from __future__ import annotations

# kind: retry | change_args | retarget | replan | model | respawn
# block: action categories whose (action, args) must be blacklisted
# no_same_args: do not re-issue the exact same arguments
POLICY = {
    # ---- terrain refused: never same args, blacklist, change action ----------
    "unsafe_floor":  {"kind": "retarget", "no_same_args": True,
                      "block": ("dig", "tunnel", "descend")},
    "lava_nearby":   {"kind": "retarget", "no_same_args": True,
                      "block": ("dig", "tunnel", "descend")},
    "hazard_ahead":  {"kind": "retarget", "no_same_args": True,
                      "block": ("dig", "tunnel")},
    "hazard_below":  {"kind": "retarget", "no_same_args": True,
                      "block": ("dig", "tunnel", "descend")},
    "cave_ahead":    {"kind": "retarget", "no_same_args": True,
                      "block": ("tunnel", "descend", "dig")},
    "void_below":    {"kind": "retarget", "no_same_args": True,
                      "block": ("dig",)},
    "drop_unreachable": {"kind": "model", "no_same_args": True,
                         "block": ("dig",)},
    # ---- path/target problems ----------------------------------------------
    "nothing_to_dig": {"kind": "retarget", "no_same_args": True,
                       "block": ("dig", "descend", "tunnel")},
    "not_diggable":   {"kind": "retarget", "no_same_args": True,
                       "block": ("dig",)},
    # Placing into thin air: the server refuses every time (83 identical
    # attempts in one run).  The spot must be blacklisted, not retried.
    "no_support":     {"kind": "retarget", "no_same_args": True,
                       "block": ("place",)},
    "occupied":       {"kind": "retarget", "no_same_args": True,
                       "block": ("place",)},
    "too_high":       {"kind": "retarget", "no_same_args": True,
                       "block": ("place",)},
    # Composite actions that completed without moving: the target cell is
    # unreachable, not "unhandled" - retarget instead of asking the model.
    "no_progress":    {"kind": "retarget", "no_same_args": True,
                       "block": ("dig", "descend", "tunnel")},
    "no_result":      {"kind": "retarget", "no_same_args": True,
                       "block": ("dig", "descend", "tunnel")},
    "bad_status":     {"kind": "retarget", "no_same_args": True, "block": ()},
    "bad_error":      {"kind": "retarget", "no_same_args": True, "block": ()},
    "descend_no_result": {"kind": "retarget", "no_same_args": True,
                          "block": ("descend",)},
    "not_loaded":     {"kind": "retry_pause", "pause_s": 2.0,
                       "no_same_args": True, "block": ("dig",)},
    "too_far":        {"kind": "retarget", "no_same_args": True,
                       "block": ("dig", "move_to")},
    "out_of_reach":   {"kind": "retarget", "no_same_args": True,
                       "block": ("dig",)},
    "invalid_target": {"kind": "retarget", "no_same_args": True,
                       "block": ("dig",)},
    "no_target":      {"kind": "retarget", "block": ("attack",)},
    "stalled":        {"kind": "retry", "max_retry": 1, "pause_s": 0.5,
                       "no_same_args": True, "block": ("dig", "move_to")},
    "path_not_found": {"kind": "retarget", "no_same_args": True,
                       "block": ("move_to",)},
    "blocked":        {"kind": "model", "no_same_args": True,
                       "block": ("tunnel", "descend", "dig")},
    # ---- craft/smelt/support -----------------------------------------------
    "wrong_tool":    {"kind": "replan", "block": ()},
    "no_fuel":       {"kind": "replan", "block": ()},
    "no_furnace":    {"kind": "replan", "block": ()},
    "missing_ingredients": {"kind": "replan", "block": ()},
    "need_move":     {"kind": "retarget", "block": ()},
    # Only THIS recipe needs the table: blacklisting the whole craft action
    # also blocked planks/sticks (2x2, no table needed), which broke the entire
    # tool chain - the regression that made every later run worse than the
    # earlier one.
    "need_crafting_table": {"kind": "retarget", "no_same_args": True,
                            "block": ()},
    "no_window":     {"kind": "retarget", "no_same_args": True, "block": ()},
    "probe_unknown": {"kind": "retarget", "no_same_args": True,
                      "block": ("dig",)},
    # ---- transient / terminal ----------------------------------------------
    "interrupted":   {"kind": "retry", "max_retry": 1, "pause_s": 1.0,
                      "block": ()},
    "temporarily_unavailable": {"kind": "retry", "max_retry": 1,
                                "pause_s": 1.0, "block": ()},
    "server_error":  {"kind": "retry", "max_retry": 1, "pause_s": 1.0,
                      "block": ()},
    "path_timeout":  {"kind": "retry", "max_retry": 1, "pause_s": 1.0,
                      "block": ()},
    "not_ready":     {"kind": "retry", "max_retry": 1, "pause_s": 1.0,
                      "block": ()},
    "dead":          {"kind": "respawn", "pause_s": 2.0, "block": ()},
    "not_connected": {"kind": "respawn", "pause_s": 2.0, "block": ()},
}

# Codes whose "retry" has never worked in 33 logs: skip straight to model on
# the second occurrence (blocked / drop_unreachable showed 0% for both retry
# and changed actions, only a new plan can help).
HOPELESS = {"blocked", "drop_unreachable"}

# Escalation ladder (consecutive failures on the same code):
#   1 -> never same args
#   2 -> blacklist + change action type (rules)
#   3 -> model
ESCALATE_AFTER = (1, 2, 3)

FATAL_ENV = {"minecraft_not_found", "java_not_found", "no_display",
             "auth_failed", "invalid_session", "banned"}

# When a METHOD keeps failing, do not just blacklist the target - switch to a
# different method.  Each entry is an ordered fallback chain: the engine picks
# the first alternative whose own failure count is lower.
METHOD_CHAINS = {
    "descend": ("staircase", "jump", "relocate"),
    "tunnel": ("dig_around", "change_heading", "wander"),
    "dig": ("approach", "tunnel", "relocate"),
    "mine": ("staircase", "shaft", "fishbone"),
}

RETARGET_CODES = {code for code, rule in POLICY.items()
                  if rule.get("kind") in ("retarget", "change_args")}
RETRYABLE = {code for code, rule in POLICY.items()
             if rule.get("kind") in ("retry", "retry_pause")}
REPLAN = {code for code, rule in POLICY.items() if rule.get("kind") == "replan"}
RETARGET = RETARGET_CODES


class FailureHandler:
    def __init__(self, *, max_retries: int = 3, sleep=None, clock=None):
        self.max_retries = max_retries
        self.retries = 0
        self.consecutive_failures = 0
        self.last_action = None
        self.last_args_key = None
        self.same_code_streak = 0
        self.last_code = None

    # ---- helpers ---------------------------------------------------------

    def note_success(self) -> None:
        self.consecutive_failures = 0
        self.same_code_streak = 0
        self.last_code = None

    def args_key(self, action: str, args: dict | None) -> str:
        try:
            return f"{action}|{sorted((args or {}).items())}"
        except Exception:  # noqa: BLE001
            return f"{action}|?"

    def handle(self, action: str, error: dict | None, board,
               args: dict | None = None) -> dict:
        """Return {kind, pause_s, block, reason} for one failure."""
        code = (error or {}).get("code", "unknown")
        self.consecutive_failures += 1

        if code in ("dead", "death_detected", "not_connected"):
            return {"kind": "respawn", "pause_s": 2.0,
                    "reason": f"{code}; wait for respawn"}

        # same-code streak
        if code == self.last_code:
            self.same_code_streak += 1
        else:
            self.same_code_streak = 1
            self.last_code = code

        board.remember_loop(action, code)
        if self.is_loop(board):
            board.cache["loop_history"].clear()
            return {"kind": "model", "reason": f"loop detected on {code}"}

        # escalation ladder: 3 same-code failures -> model
        if self.same_code_streak >= 3 or self.consecutive_failures >= 5:
            self.consecutive_failures = 0
            self.same_code_streak = 0
            return {"kind": "model",
                    "reason": f"{code} failed {self.same_code_streak or 3}+ "
                              f"times in a row"}

        rule = POLICY.get(code)
        if rule is None:
            # Unknown code: change the target first (cheap, always available),
            # and only ask the model when the same unknown code repeats.  The
            # model is a fallback, not the first responder - it may be slow or
            # unreachable.
            if self.same_code_streak >= 2:
                return {"kind": "model",
                        "reason": f"unknown error {code} repeated "
                                  f"{self.same_code_streak}x"}
            return {"kind": "retarget", "no_same_args": True,
                    "block": (), "reason": f"retarget after unknown {code}"}

        kind = rule.get("kind", "retarget")

        # same (action,args) is a guaranteed no-op: 1336 attempts, 0 successes
        if rule.get("no_same_args") and args is not None:
            key = self.args_key(action, args)
            if key == self.last_args_key and kind == "retry":
                kind = "retarget"
        self.last_action = action
        self.last_args_key = self.args_key(action, args) if args else None

        if code in HOPELESS and self.same_code_streak >= 2:
            return {"kind": "model",
                    "reason": f"{code} is hopeless after {self.same_code_streak} tries"}

        if kind in ("retry", "retry_pause"):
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

    def is_loop(self, board) -> bool:
        """True when the recent history already looks like a dead loop."""
        try:
            history = [entry for entry in board.loop_history() if entry[1]]
        except Exception:  # noqa: BLE001
            return False
        if len(history) < 3:
            return False
        actions = [entry[0] for entry in history]
        # 1) same action repeating 3 times
        if len(set(actions[-3:])) == 1:
            return True
        # 2) periodic pattern: smallest period repeating twice
        recent = actions[-8:]
        for period in range(2, len(recent) // 2 + 1):
            tail = recent[-period:]
            prev = recent[-2 * period:-period]
            if tail == prev:
                return True
        return False


def classify(exc: BaseException) -> dict:
    """Turn any exception into the error dict the handler expects."""
    from ..api import MinecraftError, TransportError
    if isinstance(exc, (MinecraftError, TransportError)):
        return {"code": getattr(exc, "code", type(exc).__name__),
                "message": str(exc)[:400],
                "details": getattr(exc, "details", {}) or {}}
    return {"code": type(exc).__name__, "message": str(exc)[:400]}
