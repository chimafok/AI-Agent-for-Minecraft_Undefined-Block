"""Progress module: what do we already have, what is already done.

This is the module that stops the bot from crafting a fifth crafting table: a
resource is considered held if it is in the bag, placed nearby, lying on the
ground, or already queued.  Achievements come from the advancements list, which
is also the competition's scoreboard.
"""
from __future__ import annotations

from .. import advancements as adv_mod


def counts(snapshot) -> dict:
    if snapshot is None:
        return {}
    return (snapshot.data.get("inventory") or {}).get("counts") or {}


def placed_nearby(snapshot, name: str, radius: int = 16) -> list[dict]:
    """Blocks of ``name`` observed around the bot (from the snapshot)."""
    if snapshot is None:
        return []
    home = (snapshot.data.get("status") or {}).get("pos")
    if not isinstance(home, list) or len(home) != 3:
        return []
    out = []
    for block in snapshot.data.get("blocks") or []:
        if block.get("name") != name:
            continue
        pos = block.get("pos")
        if not isinstance(pos, list):
            continue
        if max(abs(pos[0] - home[0]), abs(pos[1] - home[1]),
               abs(pos[2] - home[2])) <= radius:
            out.append(block)
    return out


def drops_on_ground(snapshot, name: str | None = None) -> list[dict]:
    """Item entities on the ground, optionally filtered by item name."""
    if snapshot is None:
        return []
    out = []
    for entity in snapshot.data.get("entities") or []:
        if not isinstance(entity, dict) or entity.get("name") != "item":
            continue
        item = entity.get("item")
        if name is None or item == name:
            out.append(entity)
    return out


def have(snapshot, item: str, *, queue=None, radius: int = 16) -> bool:
    """Bag OR placed nearby OR on the ground OR already queued."""
    if counts(snapshot).get(item, 0) > 0:
        return True
    if placed_nearby(snapshot, item, radius):
        return True
    if drops_on_ground(snapshot, item):
        return True
    if queue is not None and queue.contains(item):
        return True
    return False


def missing(snapshot, items, *, queue=None) -> list[str]:
    return [item for item in items if not have(snapshot, item, queue=queue)]


def completed_advancements(snapshot) -> set[str]:
    """Advancement ids the server reports as completed."""
    if snapshot is None:
        return set()
    world = snapshot.data
    try:
        return set(adv_mod.completed_from_world(world))
    except Exception:
        return set()


def score_of(advancement_id: str) -> int:
    meta = adv_mod.ADVANCEMENTS.get(advancement_id) or {}
    return int(meta.get("points") or 0)


def next_scoring(snapshot, limit: int = 10) -> list[str]:
    """Pending achievements, best score first (competition mode)."""
    done = completed_advancements(snapshot)
    try:
        return adv_mod.next_targets(done, limit=limit)
    except Exception:
        return []


class QueueView:
    """Minimal view over the action queue, for ``have(...)`` dedup checks."""

    def __init__(self, items=None):
        self._items = list(items or [])

    def add(self, item: str) -> None:
        if item not in self._items:
            self._items.append(item)

    def remove(self, item: str) -> None:
        if item in self._items:
            self._items.remove(item)

    def contains(self, item: str) -> bool:
        return item in self._items

    def __iter__(self):
        return iter(self._items)
