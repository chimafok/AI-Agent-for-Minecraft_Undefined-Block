"""Member B: task dependency graph, recipes and material planning.

Pure data and pure functions: no network, no Minecraft client, no file I/O.
Every decision this module produces is grounded in the inventory counts the
caller passes in, so it can be exercised without a live server.

Naming convention
-----------------
Recipes are written against *abstract* names ("log", "planks") because the game
spells them per wood family ("oak_log", "oak_planks").  ``concrete_name``
resolves an abstract name into the item a ``craft`` action must actually use.
Inventory counts are matched through ``count_of`` so a player holding birch
planks still satisfies a recipe written for planks.
"""
from __future__ import annotations

import math

# Wood families whose logs/planks are interchangeable in the base recipes.
WOOD_PREFIXES = (
    "oak", "birch", "spruce", "jungle", "acacia",
    "dark_oak", "mangrove", "cherry", "pale_oak",
)
DEFAULT_WOOD = "oak"

# abstract product -> {"inputs": {abstract: count}, "output": count,
#                      "station": None | "crafting_table" | "furnace"}
RECIPES = {
    "planks": {"inputs": {"log": 1}, "output": 4, "station": None},
    "stick": {"inputs": {"planks": 2}, "output": 4, "station": None},
    "crafting_table": {"inputs": {"planks": 4}, "output": 1, "station": None},
    "wooden_pickaxe": {"inputs": {"planks": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "wooden_axe": {"inputs": {"planks": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "wooden_shovel": {"inputs": {"planks": 1, "stick": 2}, "output": 1, "station": "crafting_table"},
    "wooden_sword": {"inputs": {"planks": 2, "stick": 1}, "output": 1, "station": "crafting_table"},
    "stone_pickaxe": {"inputs": {"cobblestone": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "stone_axe": {"inputs": {"cobblestone": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "stone_sword": {"inputs": {"cobblestone": 2, "stick": 1}, "output": 1, "station": "crafting_table"},
    "stone_shovel": {"inputs": {"cobblestone": 1, "stick": 2}, "output": 1, "station": "crafting_table"},
    "furnace": {"inputs": {"cobblestone": 8}, "output": 1, "station": "crafting_table"},
    "chest": {"inputs": {"planks": 8}, "output": 1, "station": "crafting_table"},
    "torch": {"inputs": {"stick": 1, "coal": 1}, "output": 4, "station": None},
}

# Items collected from the world, never crafted.
GATHERED = {"log", "cobblestone", "coal", "iron_ore", "stone", "sand"}

# Ordered short-game milestones.  ``next_task`` walks this list.
TASK_ROUTE = (
    "crafting_table",
    "wooden_pickaxe",
    "stone_pickaxe",
    "furnace",
    "torch",
)

# Tools that can harvest each gathered material (informational, not enforced).
TOOL_FOR_GATHER = {
    "cobblestone": "wooden_pickaxe",
    "coal": "wooden_pickaxe",
    "stone": "wooden_pickaxe",
    "iron_ore": "stone_pickaxe",
    "sand": None,
}

PICKAXES = ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe",
            "golden_pickaxe", "diamond_pickaxe", "netherite_pickaxe")


def wood_prefix(counts):
    """Pick the wood family the player already holds; default to oak."""
    best, best_count = None, 0
    for prefix in WOOD_PREFIXES:
        count = int(counts.get(prefix + "_log", 0) or 0)
        count += int(counts.get(prefix + "_planks", 0) or 0)
        if count > best_count:
            best, best_count = prefix, count
    return best or DEFAULT_WOOD


def concrete_name(abstract, wood=DEFAULT_WOOD):
    """Resolve an abstract recipe name into the item a craft action must use."""
    if abstract == "log":
        return wood + "_log"
    if abstract == "planks":
        return wood + "_planks"
    return abstract


def count_of(counts, abstract):
    """How many units of an abstract item the inventory holds."""
    if abstract == "log":
        return sum(int(counts.get(p + "_log", 0) or 0) for p in WOOD_PREFIXES)
    if abstract == "planks":
        return sum(int(counts.get(p + "_planks", 0) or 0) for p in WOOD_PREFIXES)
    return int(counts.get(abstract, 0) or 0)


def _consume(remaining, abstract, amount):
    """Remove ``amount`` units of an abstract item from a mutable copy."""
    if amount <= 0:
        return
    if abstract in ("log", "planks"):
        suffix = "_log" if abstract == "log" else "_planks"
        for prefix in WOOD_PREFIXES:
            if amount <= 0:
                break
            key = prefix + suffix
            have = int(remaining.get(key, 0) or 0)
            taken = min(have, amount)
            if taken:
                remaining[key] = have - taken
                amount -= taken
        return
    remaining[abstract] = max(0, int(remaining.get(abstract, 0) or 0) - amount)


def craft_batches(item, need):
    """How many craft calls are required to produce at least ``need`` units."""
    recipe = RECIPES.get(item)
    if not recipe or need <= 0:
        return 0
    return math.ceil(need / recipe["output"])


def has_tool(counts, tool):
    """True when the inventory (or a better tier) satisfies the tool requirement."""
    if not tool:
        return True
    if tool in PICKAXES:
        return any(int(counts.get(p, 0) or 0) > 0 for p in PICKAXES)
    return int(counts.get(tool, 0) or 0) > 0


def station_needed(item, counts, wood=DEFAULT_WOOD):
    """Station item that must exist before crafting, or None for hand recipes."""
    recipe = RECIPES.get(item)
    if not recipe or not recipe["station"]:
        return None
    return None if count_of(counts, recipe["station"]) > 0 else recipe["station"]


def plan_materials(goal, need=1, counts=None, wood=None):
    """Expand a goal item into the crafts and raw materials still missing.

    Returns::

        {
          "goal": "stone_pickaxe",
          "craft": [{"item": "oak_planks", "count": 4, "abstract": "planks"},
                    {"item": "stick", "count": 4, "abstract": "stick"},
                    ...],
          "gather": {"oak_log": 1, "cobblestone": 3},
          "stations": ["crafting_table"],
          "blocked": ["wooden_pickaxe"],
        }

    ``craft`` is ordered bottom-up, so it can be executed as written.
    ``blocked`` lists tools the player lacks for a gather step; an empty list
    means the plan is executable with the current inventory.
    """
    counts = dict(counts or {})
    wood = wood or wood_prefix(counts)
    remaining = dict(counts)
    crafts, gather, stations, blocked = [], {}, [], []

    def add_gather(name, count):
        gather[name] = gather.get(name, 0) + count

    def add_blocked(name):
        if name not in blocked:
            blocked.append(name)

    def solve(item, want, stack=()):
        if want <= 0:
            return
        if item in stack:
            return  # dependency cycle guard; recipes here are acyclic anyway
        have = count_of(remaining, item)
        if have:
            taken = min(have, want)
            _consume(remaining, item, taken)
            want -= taken
        if want <= 0:
            return
        recipe = RECIPES.get(item)
        if recipe is None:
            concrete = concrete_name(item, wood)
            add_gather(concrete, want)
            tool = TOOL_FOR_GATHER.get(item)
            if tool and not has_tool(counts, tool):
                add_blocked(tool)
            return
        station = recipe["station"]
        if station and count_of(remaining, station) == 0:
            if station not in stations:
                stations.append(station)
            solve(station, 1, stack + (item,))
        batches = math.ceil(want / recipe["output"])
        produced = batches * recipe["output"]
        for ingredient, per_batch in recipe["inputs"].items():
            solve(ingredient, per_batch * batches, stack + (item,))
        craft_name = concrete_name(item, wood)
        if not any(c["item"] == craft_name for c in crafts):
            crafts.append({"item": craft_name, "count": produced,
                           "abstract": item, "batches": batches})
        # The crafted units stay available for later siblings in this plan.
        remaining[craft_name] = int(remaining.get(craft_name, 0) or 0) + produced

    solve(goal, need)
    return {"goal": goal, "craft": crafts, "gather": gather,
            "stations": stations, "blocked": blocked}


def next_task(counts, completed=(), wood=None):
    """First milestone on TASK_ROUTE the player has not finished yet.

    Holding a higher tier tool proves the earlier stations were built, even
    when the table itself was consumed or left behind.  Without this the plan
    loops back to "make a crafting table" forever on a bot that already owns a
    pickaxe and cannot see any wood.
    """
    counts = counts or {}
    done = set(completed or ())
    if counts.get("stone_pickaxe") or counts.get("iron_pickaxe"):
        done |= {"crafting_table", "wooden_pickaxe"}
    elif counts.get("wooden_pickaxe"):
        done |= {"crafting_table"}
    for item in TASK_ROUTE:
        if item in done:
            continue
        if count_of(counts, item) > 0:
            continue
        return item
    return None


def plan_next(counts, completed=(), wood=None):
    """Material plan for the next unfinished milestone."""
    task = next_task(counts, completed, wood)
    if task is None:
        return None
    return plan_materials(task, 1, counts, wood)


def describe_plan(plan):
    """One-line human summary of a material plan (prompt and log friendly)."""
    if not plan:
        return "no pending milestone"
    parts = [f"craft {c['item']} x{c['count']}" for c in plan.get("craft", [])]
    parts += [f"gather {name} x{count}" for name, count in plan.get("gather", {}).items()]
    if plan.get("stations"):
        parts.append("needs " + ", ".join(plan["stations"]))
    if plan.get("blocked"):
        parts.append("blocked on " + ", ".join(plan["blocked"]))
    return f"goal {plan['goal']}: " + "; ".join(parts)
