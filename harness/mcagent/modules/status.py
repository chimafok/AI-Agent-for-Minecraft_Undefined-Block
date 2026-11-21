"""State module: the only writer of the blackboard.

Every tick it reads the world (status/inventory/events/advancements) through
member A's perception layer and publishes one immutable snapshot.  All other
modules read that snapshot instead of hitting the API themselves, which keeps
the parallel readers consistent and cheap.
"""
from __future__ import annotations

import threading

from ..perception import observe_world
from .blackboard import Blackboard, Snapshot


OBSERVE_RADIUS = 64
OBSERVE_BLOCK_LIMIT = 80


def tick(api, board: Blackboard, *, since: int = 0, step: int = 1,
         block_types=None, radius: int | None = None,
         include_blocks: bool = True, resources=None,
         force_inventory: bool = False) -> Snapshot:
    """Observe the world and publish a snapshot."""
    world = observe_world(
        api,
        since=since,
        radius=radius if radius is not None else (32 if step <= 1 else OBSERVE_RADIUS),
        limit=60 if step <= 1 else OBSERVE_BLOCK_LIMIT,
        block_types=block_types,
        include_blocks=include_blocks,
        include_events=True,
        include_advancements=step % 5 == 1,
    )
    _normalize_inventory(world)
    if resources is not None:
        # Single writer: the state module decides what the published inventory
        # is, sourced from the shared resource cache when one is provided.
        try:
            world["inventory"] = resources.get(force=force_inventory)
        except Exception:  # noqa: BLE001
            pass
    return board.publish(world)


def normalize_inventory(raw: dict) -> dict:
    """Rebuild item counts from an inventory payload (counts or None)."""
    inventory = dict(raw or {})
    counts = {}
    for item in inventory.get("items") or []:
        if isinstance(item, dict) and item.get("name"):
            key = str(item["name"])
            counts[key] = counts.get(key, 0) + int(item.get("count") or 0)
    inventory["counts"] = counts
    return inventory


def _normalize_inventory(world: dict) -> None:
    """Derive item counts from the item list.

    The server returns ``inventory.counts`` as an empty object on this build
    and only ``items`` carries the truth.  Every planner reads counts, so build
    them here once instead of trusting the (empty) field.
    """
    inventory = world.get("inventory")
    if not isinstance(inventory, dict):
        return
    counts = dict(inventory.get("counts") or {})
    for item in inventory.get("items") or []:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not name:
            continue
        key = str(name)
        counts[key] = counts.get(key, 0) + int(item.get("count") or 0)
    inventory["counts"] = counts
    world["inventory"] = inventory


class LiveObserver(threading.Thread):
    """Poll status+entities every ``interval`` seconds, off the main loop.

    The tick already reads a snapshot, but it does so synchronously between
    actions; while a dig runs there is no new observation at all.  This thread
    keeps ``board.cache["live_status"]`` fresh so the swim/magma/hurt checks
    and the planner can read a current view while the action is in flight.
    Observation calls take no action lock, so this is free parallelism.
    """

    def __init__(self, api, board, *, interval: float = 0.5, radius: int = 16):
        super().__init__(name="live-observer", daemon=True)
        self.api = api
        self.board = board
        self.interval = interval
        self.radius = radius
        self._stop = threading.Event()
        self.last_status = None

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                self.last_status = self.api.observe("status", None) or {}
                with self.board._lock:
                    self.board.cache["live_status"] = self.last_status
            except Exception:  # noqa: BLE001 - observer must never die
                pass
            self._stop.wait(self.interval)


class ResourceCache:
    """Inventory read on a timer instead of on every tick.

    Polling the bag every loop kept producing half-updated views and cost an
    HTTP call per step.  Read it at most once per ``interval`` seconds; a
    planner that needs the exact truth (right before crafting) calls
    ``get(force=True)``.
    """

    def __init__(self, api, *, interval: float = 30.0, clock=None):
        import time as _time
        self.api = api
        self.interval = interval
        self.clock = clock or _time.monotonic
        self._data = None
        self._stamp = -1e9

    def get(self, force: bool = False) -> dict:
        now = self.clock()
        if force or self._data is None or (now - self._stamp) >= self.interval:
            try:
                raw = self.api.observe("inventory", None) or {}
                self._data = normalize_inventory(raw)
                self._stamp = now
            except Exception:  # noqa: BLE001 - keep the last good copy
                if self._data is None:
                    self._data = {"items": [], "counts": {}}
        return self._data

    def age(self) -> float:
        return self.clock() - self._stamp


def status(snapshot: Snapshot | None) -> dict:
    """Shorthand: the status block of a snapshot."""
    if snapshot is None:
        return {}
    return snapshot.data.get("status") or {}


def counts(snapshot: Snapshot | None) -> dict:
    """Shorthand: item counts of a snapshot."""
    if snapshot is None:
        return {}
    inventory = snapshot.data.get("inventory") or {}
    counts = inventory.get("counts") or {}
    if counts:
        return counts
    derived = {}
    for item in inventory.get("items") or []:
        if isinstance(item, dict) and item.get("name"):
            key = str(item["name"])
            derived[key] = derived.get(key, 0) + int(item.get("count") or 0)
    return derived


def position(snapshot: Snapshot | None):
    return (status(snapshot) or {}).get("pos")
