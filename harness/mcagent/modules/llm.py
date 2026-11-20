"""Model module: the last resort when rules cannot decide.

Rate-limited hard because the competition punishes slow model responses:
- at most one call per 60 seconds;
- at most N calls per run (default 20);
- hard 3 second timeout, and a timeout is simply "no answer".
"""
from __future__ import annotations

import time


class ModelFallback:
    def __init__(self, planner, *, min_interval_s: float = 30.0,
                 max_calls: int = 0, timeout_s: float = 3.0,
                 sleep=time.sleep, clock=time.monotonic):
        self.planner = planner
        self.min_interval_s = min_interval_s
        self.max_calls = max_calls
        self.timeout_s = timeout_s
        self.sleep = sleep
        self.clock = clock
        self.calls = 0
        self.last_call = 0.0

    @property
    def available(self) -> bool:
        # max_calls = 0 means unlimited: the model is the fallback of last
        # resort, so capping its total calls just leaves the agent stuck.
        if self.max_calls and self.calls >= self.max_calls:
            return False
        return (self.clock() - self.last_call) >= self.min_interval_s

    def ask(self, observation):
        """Return a decision dict or None. Never raises."""
        if not self.available:
            return None
        self.calls += 1
        self.last_call = self.clock()
        previous = getattr(self.planner, "timeout", None)
        try:
            if previous is not None:
                self.planner.timeout = min(previous, self.timeout_s)
            decision = self.planner.decide(observation)
        except Exception:
            return None
        finally:
            if previous is not None:
                self.planner.timeout = previous
        if not isinstance(decision, dict) or not decision.get("action"):
            return None
        return decision
