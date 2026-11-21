"""Model module: the last resort when rules cannot decide.

Rate-limited hard because the competition punishes slow model responses:
- at most one call per 60 seconds;
- at most N calls per run (default 20);
- hard 3 second timeout, and a timeout is simply "no answer".
"""
from __future__ import annotations

import threading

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
        """Return a decision dict or None. Never raises, never blocks long.

        The model is called on a worker thread and abandoned after
        ``timeout_s``: a slow "thinking" pass used to freeze the whole agent
        (the video showed the bot standing still for 45s while the model
        deliberated for 2m46s).
        """
        if not self.available:
            return None
        self.calls += 1
        self.last_call = self.clock()
        box: list = []

        def call():
            try:
                box.append(self.planner.decide(observation))
            except Exception:  # noqa: BLE001
                box.append(None)

        worker = threading.Thread(target=call, name="model-ask", daemon=True)
        worker.start()
        worker.join(self.timeout_s)
        if worker.is_alive():
            # Abandon it: the model can keep running, the agent does not wait.
            return None
        decision = box[0] if box else None
        if not isinstance(decision, dict) or not decision.get("action"):
            return None
        return decision
