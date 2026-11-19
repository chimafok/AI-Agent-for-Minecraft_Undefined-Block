"""Member B: pass-through executor.

The default executor (member C) validates every decision twice -- the target
must come from a fresh observation, and the post-condition is checked against
the inventory.  That is the right default for an unattended bot, but while the
strategy layer is being brought up those checks reject most of what the planner
produces (free-form escape bearings, pickups from a ledge, first moves after a
respawn), so the run dies before it can do anything.

This executor keeps the Runner loop, the budgets and the JSONL trace, and only
swaps the validation for a direct API call.  It is opt-in through
``MC_AGENT_DIRECT_EXEC=1``; the strict executor stays the default.
"""
from __future__ import annotations

from .api import OBSERVE, QUERY_POST, MinecraftError, TransportError


class DirectExecutor:
    """Issue the action exactly as decided, then report what came back."""

    def __init__(self, api, *, sleep=None, clock=None):
        self.api = api
        self.sleep = sleep
        self.clock = clock
        self.last_result = None
        self.execution_error = None

    @property
    def has_pending(self):
        return False

    @property
    def emergency(self):
        return None

    def inspect_safety(self, world, *, interruption=None):
        """Layer 4 pre-execution check: a liquid under the feet, lethal health or
        an adjacent hostile aborts the planned action."""
        if not isinstance(world, dict):
            return None
        status = world.get("status") or {}
        health = status.get("health")
        if isinstance(health, (int, float)) and health <= 4:
            return {"code": "low_health", "life_changed": False,
                    "message": f"health {health}"}
        for cell in world.get("below") or []:
            name = str((cell or {}).get("name") or "")
            if "lava" in name or "water" in name:
                return {"code": "hazard_below", "life_changed": False,
                        "message": f"{name} under the feet"}
        home = status.get("pos")
        for entity in world.get("entities") or []:
            if not isinstance(entity, dict) or entity.get("type") != "hostile":
                continue
            pos = entity.get("pos")
            gap = entity.get("dist")
            if isinstance(gap, (int, float)) and gap <= 3:
                return {"code": "nearby_hostile", "life_changed": False,
                        "message": f"hostile {gap} blocks away"}
        return None

    def pending_decision(self):
        return None

    def reconcile(self, world, *, deadline=None):
        """Nothing is ever left half-executed here, so there is nothing to fix."""
        return {"status": "success", "result": None, "error": None}

    def poll_safety(self, world):
        """No background safety polling: the strategy layer answers first."""
        return None

    def complete_survival_recovery(self, world, *args, **kwargs):
        return None

    def invalidate_life_context(self, *args, **kwargs):
        """A respawn changes everything; the strategy starts from the new world."""
        self.last_result = None
        self.execution_error = None
        return None

    def execute(self, decision, world, deadline=None):
        name = decision.get("action")
        args = decision.get("args") or {}
        if not isinstance(name, str) or not isinstance(args, dict):
            return {"status": "failed", "result": None,
                    "error": {"code": "invalid_decision", "message": "action/args 格式不合法"}}
        # "wait" is a local harness operation, not a server action: sending it
        # to api.act raised "not an action endpoint" and crashed the run.
        if name == "wait":
            seconds = args.get("seconds", 1)
            try:
                seconds = max(0.0, min(float(seconds), 5.0))
            except (TypeError, ValueError):
                seconds = 1.0
            if self.sleep is not None:
                self.sleep(seconds)
            else:
                import time as _time
                _time.sleep(seconds)
            self.last_result = {"waited": seconds}
            self.execution_error = None
            return {"status": "success", "result": {"waited": seconds}, "error": None}
        # Layer 4: safety can interrupt any planned action.  The strategy built
        # the plan a step earlier; the world may have changed since.
        emergency = self.inspect_safety(world)
        if emergency is not None and name not in {"wait", "move_to", "use_item"}:
            return {"status": "failed", "result": None,
                    "error": {"code": emergency["code"],
                              "message": emergency.get("message", "")}}
        try:
            if name in OBSERVE | QUERY_POST:
                result = self.api.observe(name, args)
            else:
                result = self.api.act(name, args)
        except MinecraftError as exc:
            self.execution_error = exc.code
            return {"status": "failed", "result": None,
                    "error": {"code": exc.code, "message": str(exc)[:400],
                              "details": getattr(exc, "details", {}) or {}}}
        except TransportError as exc:
            self.execution_error = "transport_error"
            return {"status": "failed", "result": None,
                    "error": {"code": "transport_error", "message": str(exc)[:400]}}
        except ValueError as exc:
            # api.act raises ValueError for non-action endpoints (or bad args);
            # report it as a failed action instead of crashing the loop.
            self.execution_error = "invalid_decision"
            return {"status": "failed", "result": None,
                    "error": {"code": "invalid_decision", "message": str(exc)[:400]}}
        self.last_result = result
        self.execution_error = None
        return {"status": "success", "result": result, "error": None}


def make_executor(api, *, sleep=None, clock=None):
    """Factory used by the runner when direct execution is requested."""
    return DirectExecutor(api, sleep=sleep, clock=clock)
