"""Member B: high-confidence shortcuts in front of the full strategy.

The main strategy derives a plan from the achievement tables, which is correct
but indirect.  Most steps in the iron chain are actually unambiguous once you
look at the bag:

    log -> planks -> table -> wooden pick -> cobble -> stone pick -> ...

This module pattern-matches those steps and returns the action directly.  It is
a *fast path*, not a replacement: every function returns None when the situation
is not exactly the well-known one, and the caller then falls through to
``strategy.decide``.  Nothing here bypasses member C's executor -- the decision
is returned to the same loop and validated the same way.
"""
from __future__ import annotations

import math

from . import task_graph as tg

WOODS = ("oak", "birch", "spruce", "jungle", "acacia", "dark_oak",
         "mangrove", "cherry", "pale_oak")
LOG_NAMES = tuple(w + "_log" for w in WOODS)
PLANK_NAMES = tuple(w + "_planks" for w in WOODS)


def _counts(world):
    counts = ((world or {}).get("inventory") or {}).get("counts")
    return counts if isinstance(counts, dict) else {}


def _pos(world):
    raw = ((world or {}).get("status") or {}).get("pos")
    if isinstance(raw, list) and len(raw) == 3:
        return [math.floor(v) for v in raw]
    return None


def _first(counts, names):
    for name in names:
        if counts.get(name):
            return name, counts[name]
    return None, 0


# Crafting needs the table within arm's reach (the executor enforces 4.5), not
# merely somewhere in the observed chunk.  Using the same radius here stops the
# strategy from insisting "the table is placed" while C rejects every craft.
TABLE_REACH = 4.0


def _table_in_reach(world):
    return _placed(world, "crafting_table", max_distance=TABLE_REACH)


def _placed(world, name, max_distance=64):
    """True when an observed block of ``name`` is reasonably close."""
    home = _pos(world)
    if home is None:
        return False
    for block in (world or {}).get("blocks") or []:
        if block.get("name") != name:
            continue
        pos = block.get("pos")
        if isinstance(pos, list) and len(pos) == 3:
            if max(abs(pos[0] - home[0]), abs(pos[1] - home[1]),
                   abs(pos[2] - home[2])) <= max_distance:
                return True
    return False


def chain_steps(goal_item):
    """Abstract steps the chain to ``goal_item`` actually needs, or None.

    ``None`` means "no constraint": the caller did not pin a goal, so any
    obviously useful step is allowed.
    """
    if not goal_item:
        return None
    plan = tg.plan_materials(goal_item, 1, {})
    if not plan:
        return None
    steps = set()
    for craft in plan.get("craft") or []:
        for key in ("abstract", "item"):
            if craft.get(key):
                steps.add(craft[key])
    gather = plan.get("gather") or {}
    if isinstance(gather, dict):
        steps.update(gather)
    # plan_materials expands to raw materials and leaves the *tools* in
    # `blocked`; the route prefix gives us those prerequisites explicitly
    # (wooden pick -> stone pick before any ore is diggable).
    for item in tg.TASK_ROUTE:
        if item in steps:
            break
        steps.add(item)
    for item in plan.get("blocked") or []:
        if isinstance(item, str):
            steps.add(item)
    # Tools have their own inputs (sticks, planks); include one level of those
    # so the quick path can craft them instead of falling through every time.
    for tool in tuple(steps):
        recipe = tg.RECIPES.get(tool) or {}
        for ingredient in (recipe.get("inputs") or {}):
            steps.add(ingredient)
    return steps


def _allows(allowed, *names):
    """True when this step is part of the pinned chain (or unpinned)."""
    return allowed is None or any(name in allowed for name in names)


def quick_action(world, goal_item=None):
    """One obvious next step, or None to let the full strategy decide."""
    world = world or {}
    counts = _counts(world)
    allowed = chain_steps(goal_item)

    # Everything on the route is already in the bag: there is no quick step to
    # take, and pushing another craft here would fight the main strategy.
    if all(counts.get(item) for item in tg.TASK_ROUTE):
        return None

    # --- logs -> planks -------------------------------------------------
    log_name, logs = _first(counts, LOG_NAMES)
    total_planks = sum(counts.get(name, 0) for name in PLANK_NAMES)
    total_logs = sum(counts.get(name, 0) for name in LOG_NAMES)
    if logs and total_planks < 4 and _allows(allowed, "planks"):
        wood = log_name[:-len("_log")]
        return {"reason": "quick: turn logs into planks",
                "action": "craft", "args": {"item": wood + "_planks", "count": 4}}

    # --- planks -> table ------------------------------------------------
    table_item = counts.get("crafting_table", 0)
    table_placed = _placed(world, "crafting_table")
    if (total_planks >= 4 and not table_item and not table_placed
            and _allows(allowed, "crafting_table")):
        return {"reason": "quick: craft a crafting table",
                "action": "craft", "args": {"item": "crafting_table", "count": 1}}

    # --- table in the bag but not on the ground -------------------------
    if table_item and not _table_in_reach(world) and _allows(allowed, "crafting_table"):
        return {"reason": "quick: place the carrying crafting table",
                "action": "place", "args": {"item": "crafting_table"}}

    # --- sticks for tools ----------------------------------------------
    # Only while a wooden tier is still the best we have.
    has_any_pick = any(counts.get(tool) for tool in
                       ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe", "diamond_pickaxe"))
    if (total_planks >= 2 and counts.get("stick", 0) < 2 and not has_any_pick
            and _allows(allowed, "stick")):
        return {"reason": "quick: craft sticks",
                "action": "craft", "args": {"item": "stick", "count": 4}}

    # --- wooden pickaxe -------------------------------------------------
    if (_allows(allowed, "wooden_pickaxe") and not has_any_pick
            and _table_in_reach(world)
            and total_planks >= 3 and counts.get("stick", 0) >= 2):
        return {"reason": "quick: craft the wooden pickaxe",
                "action": "craft", "args": {"item": "wooden_pickaxe", "count": 1}}

    # --- iron pickaxe ---------------------------------------------------
    # Upgrade as soon as iron is affordable: wooden sets waste logs, and a
    # stone pickaxe cannot mine the ores the later goals need.
    if (_allows(allowed, "iron_pickaxe") and counts.get("iron_ingot", 0) >= 3
            and not counts.get("iron_pickaxe") and _table_in_reach(world)):
        return {"reason": "quick: upgrade to an iron pickaxe",
                "action": "craft", "args": {"item": "iron_pickaxe", "count": 1}}

    # --- stone pickaxe --------------------------------------------------
    has_stone_or_better = any(counts.get(tool) for tool in
                              ("stone_pickaxe", "iron_pickaxe", "diamond_pickaxe"))
    if (_allows(allowed, "stone_pickaxe") and counts.get("wooden_pickaxe")
            and not has_stone_or_better
            and counts.get("cobblestone", 0) >= 3 and _table_in_reach(world)):
        return {"reason": "quick: craft the stone pickaxe",
                "action": "craft", "args": {"item": "stone_pickaxe", "count": 1}}

    # --- torches (spawn-proofing while mining) --------------------------
    if (_allows(allowed, "torch") and counts.get("coal", 0) >= 1
            and counts.get("stick", 0) >= 1 and counts.get("torch", 0) < 8):
        return {"reason": "quick: craft torches so the mine stays lit",
                "action": "craft", "args": {"item": "torch", "count": 4}}

    # --- furnace --------------------------------------------------------
    furnace_placed = _placed(world, "furnace")
    if (_allows(allowed, "furnace") and counts.get("stone_pickaxe")
            and not counts.get("furnace") and not furnace_placed
            and counts.get("cobblestone", 0) >= 8 and _table_in_reach(world)):
        return {"reason": "quick: craft the furnace",
                "action": "craft", "args": {"item": "furnace", "count": 1}}

    return None
