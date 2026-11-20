"""One exclusive action lock shared by mining, combat and navigation.

The server performs one state-changing action at a time, so the three executors
(mine/smelt/craft, fight, path correction) must never overlap.  Safety can
request a preemption: the current holder is asked to stop (the API action was
issued with ``stop_on`` so the server interrupts it on damage) and releases the
lock so combat or escape can run immediately.
"""
from __future__ import annotations

import threading
import time


KINDS = ("action", "combat", "navigate")


class ActionLock:
    """Mutual exclusion between the three executors, with preemption."""

    def __init__(self):
        self._lock = threading.Lock()
        self._holder: str | None = None
        self._since = 0.0
        self._preempt = threading.Event()

    @property
    def holder(self) -> str | None:
        return self._holder

    def acquire(self, kind: str, timeout: float = 5.0) -> bool:
        """Take the lock. Returns False when another executor still holds it."""
        if kind not in KINDS:
            raise ValueError(f"unknown action kind: {kind}")
        deadline = time.monotonic() + timeout
        while True:
            with self._lock:
                if self._holder is None:
                    self._holder = kind
                    self._since = time.monotonic()
                    self._preempt.clear()
                    return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def release(self, kind: str) -> None:
        with self._lock:
            if self._holder == kind:
                self._holder = None
                self._since = 0.0

    def request_preempt(self) -> None:
        """Safety calls this; the holder should stop and release soon."""
        self._preempt.set()

    def preempt_requested(self) -> bool:
        return self._preempt.is_set()

    def blocked_seconds(self) -> float:
        with self._lock:
            if self._holder is None:
                return 0.0
            return time.monotonic() - self._since

    def __enter__(self):
        raise NotImplementedError("use acquire/release with an explicit kind")

    def __exit__(self, *exc):
        raise NotImplementedError
