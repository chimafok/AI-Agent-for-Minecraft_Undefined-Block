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
# Route steps name categories, but the bag holds concrete items (oak_log,
# birch_log...).  Counting only the literal step name made "log" look forever
# missing even with a full stack of oak logs, so the route never advanced.
STEP_GROUPS = {
    "log": ("oak_log", "birch_log", "spruce_log", "jungle_log", "acacia_log",
            "dark_oak_log", "mangrove_log", "cherry_log", "pale_oak_log"),
    "planks": ("oak_planks", "birch_planks", "spruce_planks", "jungle_planks",
               "acacia_planks", "dark_oak_planks", "mangrove_planks",
               "cherry_planks", "pale_oak_planks"),
    "stone": ("stone", "cobblestone", "deepslate"),
    "cobblestone": ("cobblestone",),
}


_PICKAXES = ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe",
             "diamond_pickaxe", "netherite_pickaxe")


def step_count(counts: dict, step: str) -> int:
    """How many of a route step the bag holds, category aware.

    Material steps are also considered done once the tool they gate exists:
    holding a wooden pickaxe means the log stage is behind us even with an
    empty log stack, otherwise the route would walk back to logging forever.
    """
    names = STEP_GROUPS.get(step)
    if names:
        total = sum(int(counts.get(n, 0) or 0) for n in names)
        if total == 0 and step == "log":
            if any(counts.get(t) for t in _PICKAXES):
                total = 1
        if total == 0 and step in ("stone", "cobblestone"):
            if any(counts.get(t) for t in _PICKAXES[1:]):
                total = 1
        return total
    total = int(counts.get(step, 0) or 0)
    # crafting_table / furnace are placed into the world and stay there: an
    # empty bag does NOT mean the step is unfinished (that caused infinite
    # "craft crafting_table -> place -> craft again" loops).  Once the tool/
    # product they gate exists, the station step is behind us.
    if step == "crafting_table" and total == 0:
        if any(counts.get(t) for t in _PICKAXES):
            total = 1
    if step == "furnace" and total == 0:
        if counts.get("iron_ingot"):
            total = 1
    if step == "wooden_pickaxe":
        total += sum(int(counts.get(p, 0) or 0) for p in
                     ("stone_pickaxe", "iron_pickaxe", "diamond_pickaxe"))
    if step == "stone_pickaxe":
        total += sum(int(counts.get(p, 0) or 0) for p in
                     ("iron_pickaxe", "diamond_pickaxe"))
    return total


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
    # Single-goal route: dig ONE iron and stop (no smelting/crafting after).
    "iron": ["log", "crafting_table", "wooden_pickaxe", "stone",
             "stone_pickaxe", "iron_ore", "raw_iron"],
    "diamond": ["log", "crafting_table", "wooden_pickaxe", "stone",
                "stone_pickaxe", "iron_ore", "furnace", "raw_iron",
                "iron_ingot", "iron_pickaxe", "diamond"],
}


def plan(snapshot, *, goal_item: str | None = None,
         completed: set | None = None, surface_failed: bool = False) -> Task:
    """Produce the next task.

    ``surface_failed`` lets the engine say "I could not find it above ground":
    the directed route then switches to its underground variant instead of
    walking the same surface search forever.
    """
    if goal_item:
        task = _directed(snapshot, goal_item, completed or set())
        if surface_failed:
            alt = underground_alternative(task, snapshot)
            if alt is not None:
                return alt
        return task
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
    # Walk from the LAST satisfied step forward, not from the first unsatisfied
    # one: holding iron ingots means the ore and smelting stages are behind us
    # even though the bag has no ore left.
    last_done = -1
    for index, step in enumerate(route):
        if step_count(counts, step) > 0:
            last_done = index
    remaining = route[last_done + 1:]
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
