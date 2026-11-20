"""Thinking module: decide what to work on next and how.

Two modes:
- competition (default): pick the highest-scoring pending achievement and expand
  it into a task chain;
- directed (debug): a pinned goal item (diamond / iron_ingot / survival) goes
  through the material task graph.

The module never acts; it only produces a Task that the resource module turns
into candidate actions.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from . import progress


@dataclass
class Task:
    objective: str                 # advancement id or goal item
    kind: str = "achievement"      # achievement | item | survival
    steps: list[str] = field(default_factory=list)
    needs: dict = field(default_factory=dict)
    priority: float = 0.0
    reason: str = ""


# Which milestone a pinned item belongs to, so the task chain starts in the
# right place instead of always at "craft a crafting table".
ITEM_ROUTES = {
    "wooden_pickaxe": ["log", "crafting_table", "wooden_pickaxe"],
    "stone_pickaxe": ["log", "crafting_table", "wooden_pickaxe", "stone",
                      "stone_pickaxe"],
    "iron_ingot": ["log", "crafting_table", "wooden_pickaxe", "stone",
                   "stone_pickaxe", "iron_ore", "furnace", "raw_iron",
                   "iron_ingot"],
    "iron_pickaxe": ["log", "crafting_table", "wooden_pickaxe", "stone",
                     "stone_pickaxe", "iron_ore", "furnace", "raw_iron",
                     "iron_ingot", "iron_pickaxe"],
    "diamond": ["log", "crafting_table", "wooden_pickaxe", "stone",
                "stone_pickaxe", "iron_ore", "furnace", "raw_iron",
                "iron_ingot", "iron_pickaxe", "diamond"],
}


def plan(snapshot, *, goal_item: str | None = None,
         completed: set | None = None) -> Task:
    """Produce the next task."""
    if goal_item:
        return _directed(snapshot, goal_item, completed or set())
    return _competition(snapshot, completed or set())


def _competition(snapshot, completed: set) -> Task:
    """Competition mode: score achievements, take the best reachable one."""
    candidates = progress.next_scoring(snapshot, limit=10)
    if not candidates:
        return Task(objective="explore", kind="achievement", steps=["explore"],
                    priority=1.0, reason="no pending scored advancement")
    best = max(candidates, key=progress.score_of)
    meta = {}
    try:
        from .. import advancements as adv_mod
        meta = adv_mod.ADVANCEMENTS.get(best) or {}
    except Exception:
        pass
    return Task(
        objective=best,
        kind="achievement",
        steps=[best],
        needs={"advancement": best},
        priority=float(progress.score_of(best)),
        reason=f"highest scoring pending achievement ({meta.get('title', best)})",
    )


def _directed(snapshot, goal_item: str, completed: set) -> Task:
    """Directed mode: walk the material route for the pinned item."""
    route = ITEM_ROUTES.get(goal_item)
    if route is None:
        return Task(objective=goal_item, kind="item", steps=[goal_item],
                    priority=50.0, reason="directed goal")
    counts = progress.counts(snapshot)
    remaining = [step for step in route if counts.get(step, 0) <= 0]
    if not remaining:
        remaining = [goal_item]
    return Task(
        objective=goal_item,
        kind="item",
        steps=remaining,
        needs={"item": goal_item, "next": remaining[0]},
        priority=50.0,
        reason=f"directed route for {goal_item}: next {remaining[0]}",
    )


def underground_alternative(task: Task, snapshot) -> Task:
    """Surface work is unsafe (night/mobs) -> switch to a mine-able objective.

    Mining iron/diamond is still progress toward most technology achievements,
    so when the surface is hostile the thought module redirects to the mine.
    """
    status = (snapshot.data.get("status") or {}) if snapshot else {}
    pos = status.get("pos")
    if not isinstance(pos, list) or len(pos) != 3:
        return task
    if pos[1] <= 56:
        return task          # already underground: keep going
    counts = progress.counts(snapshot)
    if counts.get("iron_pickaxe") or counts.get("diamond_pickaxe"):
        target = "diamond"
    elif counts.get("stone_pickaxe"):
        target = "iron_ingot"
    else:
        return task
    return Task(objective=target, kind="item", steps=ITEM_ROUTES.get(target, []),
                needs={"item": target}, priority=task.priority * 0.8,
                reason="surface unsafe: descent objectives instead")
