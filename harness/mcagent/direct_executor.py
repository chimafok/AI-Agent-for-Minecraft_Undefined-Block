"""Pass-through adapter for direct API diagnostics with explicit construction."""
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
        """No autonomous emergency handling: the strategy layer owns danger."""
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
        self.last_result = result
        self.execution_error = None
        return {"status": "success", "result": result, "error": None}


def make_executor(api, *, sleep=None, clock=None):
    """Factory used by the runner when direct execution is requested."""
    return DirectExecutor(api, sleep=sleep, clock=clock)
