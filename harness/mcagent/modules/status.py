"""State module: the only writer of the blackboard.

Every tick it reads the world (status/inventory/events/advancements) through
member A's perception layer and publishes one immutable snapshot.  All other
modules read that snapshot instead of hitting the API themselves, which keeps
the parallel readers consistent and cheap.
"""
from __future__ import annotations

from ..perception import observe_world
from .blackboard import Blackboard, Snapshot


OBSERVE_RADIUS = 64
OBSERVE_BLOCK_LIMIT = 80


def tick(api, board: Blackboard, *, since: int = 0, step: int = 1,
         block_types=None, radius: int | None = None,
         include_blocks: bool = True) -> Snapshot:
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
    return board.publish(world)


def status(snapshot: Snapshot | None) -> dict:
    """Shorthand: the status block of a snapshot."""
    if snapshot is None:
        return {}
    return snapshot.data.get("status") or {}


def counts(snapshot: Snapshot | None) -> dict:
    """Shorthand: item counts of a snapshot."""
    if snapshot is None:
        return {}
    return (snapshot.data.get("inventory") or {}).get("counts") or {}


def position(snapshot: Snapshot | None):
    return (status(snapshot) or {}).get("pos")
