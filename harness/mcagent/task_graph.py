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
CRAFTING_TABLE_REACH = 5
FURNACE_FUELS = ("coal", "charcoal", *(prefix + "_planks" for prefix in WOOD_PREFIXES))

# abstract product -> {"inputs": {abstract: count}, "output": count,
#                      "station": None | "crafting_table" | "furnace"}
RECIPES = {
    "planks": {"inputs": {"log": 1}, "output": 4, "station": None},
    "stick": {"inputs": {"planks": 2}, "output": 4, "station": None},
    "crafting_table": {"inputs": {"planks": 4}, "output": 1, "station": None},
    "bread": {"inputs": {"wheat": 3}, "output": 1, "station": "crafting_table"},
    "wooden_pickaxe": {"inputs": {"planks": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "wooden_axe": {"inputs": {"planks": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "wooden_shovel": {"inputs": {"planks": 1, "stick": 2}, "output": 1, "station": "crafting_table"},
    "wooden_sword": {"inputs": {"planks": 2, "stick": 1}, "output": 1, "station": "crafting_table"},
    "stone_pickaxe": {"inputs": {"cobblestone": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "stone_axe": {"inputs": {"cobblestone": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "stone_sword": {"inputs": {"cobblestone": 2, "stick": 1}, "output": 1, "station": "crafting_table"},
    "stone_shovel": {"inputs": {"cobblestone": 1, "stick": 2}, "output": 1, "station": "crafting_table"},
    "iron_pickaxe": {"inputs": {"iron_ingot": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "iron_sword": {"inputs": {"iron_ingot": 2, "stick": 1}, "output": 1, "station": "crafting_table"},
    "diamond_pickaxe": {"inputs": {"diamond": 3, "stick": 2}, "output": 1, "station": "crafting_table"},
    "diamond_sword": {"inputs": {"diamond": 2, "stick": 1}, "output": 1, "station": "crafting_table"},
    "iron_chestplate": {"inputs": {"iron_ingot": 8}, "output": 1, "station": "crafting_table"},
    "iron_helmet": {"inputs": {"iron_ingot": 5}, "output": 1, "station": "crafting_table"},
    "iron_leggings": {"inputs": {"iron_ingot": 7}, "output": 1, "station": "crafting_table"},
    "iron_boots": {"inputs": {"iron_ingot": 4}, "output": 1, "station": "crafting_table"},
    # Smelting happens in a furnace window, not the crafting grid.
    "iron_ingot": {"inputs": {"raw_iron": 1, "coal": 1}, "output": 1,
                   "station": "furnace", "kind": "smelt"},
    "gold_ingot": {"inputs": {"raw_gold": 1, "coal": 1}, "output": 1,
                   "station": "furnace", "kind": "smelt"},
    "copper_ingot": {"inputs": {"raw_copper": 1, "coal": 1}, "output": 1,
                     "station": "furnace", "kind": "smelt"},
    "cooked_chicken": {"inputs": {"chicken": 1, "coal": 1}, "output": 1,
                       "station": "furnace", "kind": "smelt"},
    "furnace": {"inputs": {"cobblestone": 8}, "output": 1, "station": "crafting_table"},
    "chest": {"inputs": {"planks": 8}, "output": 1, "station": "crafting_table"},
    "torch": {"inputs": {"stick": 1, "coal": 1}, "output": 4, "station": None},
    # End chain: blaze rods become powder, powder plus pearls become eyes.
    "blaze_powder": {"inputs": {"blaze_rod": 1}, "output": 2, "station": None},
    "eye_of_ender": {"inputs": {"ender_pearl": 1, "blaze_powder": 1},
                     "output": 1, "station": None},
    # Small side quests that are genuinely cheap.
    "bed": {"inputs": {"wool": 3, "planks": 3}, "output": 1, "station": "crafting_table"},
    "bucket": {"inputs": {"iron_ingot": 3}, "output": 1, "station": "crafting_table"},
}

# Items collected from the world, never crafted.
GATHERED = {"log", "cobblestone", "coal", "iron_ore", "stone", "sand"}

# Items that only come from killing something.  "risk" is a rough danger weight
# used when pricing the detour; the ender dragon chain lives or dies by these.
KILL_DROPS = {
    "ender_pearl": {"target": "enderman", "count": 1, "risk": 4},
    "blaze_rod": {"target": "blaze", "count": 1, "risk": 4},
    "string": {"target": "spider", "count": 1, "risk": 2},
    "spider_eye": {"target": "spider", "count": 1, "risk": 2},
    "bone": {"target": "skeleton", "count": 1, "risk": 3},
    "gunpowder": {"target": "creeper", "count": 1, "risk": 3},
    "slime_ball": {"target": "slime", "count": 1, "risk": 1},
    "magma_cream": {"target": "magma_cube", "count": 1, "risk": 3},
    "leather": {"target": "cow", "count": 1, "risk": 0},
    "beef": {"target": "cow", "count": 1, "risk": 0},
    "wool": {"target": "sheep", "count": 1, "risk": 0},
    "mutton": {"target": "sheep", "count": 1, "risk": 0},
    "feather": {"target": "chicken", "count": 1, "risk": 0},
    "chicken": {"target": "chicken", "count": 1, "risk": 0},
    "porkchop": {"target": "pig", "count": 1, "risk": 0},
    "ink_sac": {"target": "squid", "count": 1, "risk": 0},
    "rotten_flesh": {"target": "zombie", "count": 1, "risk": 2},
    "phantom_membrane": {"target": "phantom", "count": 1, "risk": 3},
}

# Ordered short-game milestones.  ``next_task`` walks this list.
# iron_ore is a gather target, not a recipe: it is "done" once it is in the pack.
TASK_ROUTE = (
    "crafting_table",
    "wooden_pickaxe",
    "stone_pickaxe",
    "iron_ore",
    "furnace",
    "iron_pickaxe",
    "torch",
    # Diamond tier and the obsidian gate.  The chain is already modelled
    # (diamond_ore needs an iron pick, obsidian needs a diamond one); without
    # these entries next_task() would stop at a torch and never walk into it.
    "diamond",
    "diamond_pickaxe",
    "obsidian",
)

# Tools that can harvest each gathered material.  Missing entries light up as
# `blocked`, which is how "dig diamonds needs an iron pickaxe" turns into
# "build an iron pickaxe first".
TOOL_FOR_GATHER = {
    "cobblestone": "wooden_pickaxe",
    "coal": "wooden_pickaxe",
    "stone": "wooden_pickaxe",
    "lapis_ore": "stone_pickaxe",
    "iron_ore": "stone_pickaxe",
    "raw_iron": "stone_pickaxe",
    "raw_gold": "iron_pickaxe",
    "raw_copper": "stone_pickaxe",
    "copper_ore": "stone_pickaxe",
    "diamond_ore": "iron_pickaxe",
    "diamond": "iron_pickaxe",
    "redstone": "iron_pickaxe",
    "emerald": "iron_pickaxe",
    "lapis": "stone_pickaxe",
    "gold_ore": "iron_pickaxe",
    "redstone_ore": "iron_pickaxe",
    "emerald_ore": "iron_pickaxe",
    "ancient_debris": "diamond_pickaxe",
    "obsidian": "diamond_pickaxe",
    "sand": None,
    "gravel": None,
    "log": None,
}

GATHER_BLOCKS = {
    "log": tuple(p + "_log" for p in WOOD_PREFIXES),
    "cobblestone": ("stone", "andesite", "granite", "diorite"),
    "coal": ("coal_ore", "deepslate_coal_ore"),
    "iron_ore": ("iron_ore", "deepslate_iron_ore"),
    "raw_iron": ("iron_ore", "deepslate_iron_ore"),
    "raw_gold": ("gold_ore", "deepslate_gold_ore"),
    "raw_copper": ("copper_ore", "deepslate_copper_ore"),
    "coal": ("coal_ore", "deepslate_coal_ore"),
    "diamond_ore": ("diamond_ore", "deepslate_diamond_ore"),
    "gold_ore": ("gold_ore", "deepslate_gold_ore"),
    "redstone_ore": ("redstone_ore", "deepslate_redstone_ore"),
    "lapis_ore": ("lapis_ore", "deepslate_lapis_ore"),
    "emerald_ore": ("emerald_ore", "deepslate_emerald_ore"),
    "stone": ("stone", "andesite", "granite", "diorite"),
    "diamond": ("diamond_ore", "deepslate_diamond_ore"),
    "redstone": ("redstone_ore", "deepslate_redstone_ore"),
    "lapis": ("lapis_ore", "deepslate_lapis_ore"),
    "emerald": ("emerald_ore", "deepslate_emerald_ore"),
    "wheat": ("wheat",),
}

# 按任务图的工具要求校验实际方块，包括同类的深板岩矿石。
TOOL_FOR_BLOCK = {block: tool for material, tool in TOOL_FOR_GATHER.items() if tool
                  for block in GATHER_BLOCKS.get(material, (material,))}
TOOL_FOR_BLOCK.update({name: TOOL_FOR_GATHER["stone"]
                       for name in ("cobblestone", "deepslate", "cobbled_deepslate")})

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


PICKAXE_TIERS = {"wooden_pickaxe": 0, "golden_pickaxe": 0, "stone_pickaxe": 1,
                 "iron_pickaxe": 2, "diamond_pickaxe": 3, "netherite_pickaxe": 4}


def has_tool(counts, tool):
    """True when the inventory satisfies the tool requirement.

    Pickaxes are compared by tier: owning a wooden pickaxe does not open
    diamond ore, it only satisfies the wooden tier.
    """
    if not tool:
        return True
    if tool in PICKAXE_TIERS:
        required = PICKAXE_TIERS[tool]
        return any(rank >= required and int(counts.get(pickaxe, 0) or 0) > 0
                   for pickaxe, rank in PICKAXE_TIERS.items())
    return int(counts.get(tool, 0) or 0) > 0


def station_needed(item, counts, wood=DEFAULT_WOOD):
    """Station item that must exist before crafting, or None for hand recipes."""
    recipe = RECIPES.get(item)
    if not recipe or not recipe["station"]:
        return None
    return None if count_of(counts, recipe["station"]) > 0 else recipe["station"]


def plan_materials(goal, need=1, counts=None, wood=None, stations_placed=None):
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
    placed = set(stations_placed or ())
    remaining = dict(counts)
    crafts, gather, stations, blocked = [], {}, [], []
    kill_needed = {}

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
        kill = KILL_DROPS.get(item)
        if kill is not None:
            kill_needed[item] = kill_needed.get(item, 0) + want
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
        if station in placed:
            # Already standing in the world: crafting it again is waste.
            station = None
        if station and count_of(remaining, station) == 0:
            if station not in stations:
                stations.append(station)
            solve(station, 1, stack + (item,))
        batches = math.ceil(want / recipe["output"])
        produced = batches * recipe["output"]
        for ingredient, per_batch in recipe["inputs"].items():
            needed = per_batch * batches
            # The furnace can use fuel already in the bag. Otherwise gather coal.
            if recipe.get("kind") == "smelt" and ingredient == "coal":
                for fuel in FURNACE_FUELS:
                    used = min(needed, count_of(remaining, fuel))
                    _consume(remaining, fuel, used)
                    needed -= used
                    if not needed:
                        break
            solve(ingredient, needed, stack + (item,))
        craft_name = concrete_name(item, wood)
        if not any(c["item"] == craft_name for c in crafts):
            crafts.append({"item": craft_name, "count": produced,
                           "abstract": item, "batches": batches,
                           "kind": recipe.get("kind", "craft"),
                           "station": station})
        # The crafted units stay available for later siblings in this plan.
        remaining[craft_name] = int(remaining.get(craft_name, 0) or 0) + produced

    solve(goal, need)
    return {"goal": goal, "craft": crafts, "gather": gather,
            "stations": stations, "blocked": blocked, "kill": kill_needed}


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


def plan_next(counts, completed=(), wood=None, stations_placed=None):
    """Material plan for the next unfinished milestone."""
    task = next_task(counts, completed, wood)
    if task is None:
        return None
    return plan_materials(task, 1, counts, wood, stations_placed)


def describe_plan(plan):
    """One-line human summary of a material plan (prompt and log friendly)."""
    if not plan:
        return "no pending milestone"
    if plan.get("ready"):
        return f"goal {plan['goal']}: requirements already met"
    parts = [f"craft {c['item']} x{c['count']}" for c in plan.get("craft", [])]
    parts += [f"gather {name} x{count}" for name, count in plan.get("gather", {}).items()]
    if plan.get("stations"):
        parts.append("needs " + ", ".join(plan["stations"]))
    if plan.get("blocked"):
        parts.append("blocked on " + ", ".join(plan["blocked"]))
    return f"goal {plan['goal']}: " + "; ".join(parts)


# ---- advancement-driven planning ----------------------------------------
# What each scored advancement actually requires.  "items" are checked against
# the inventory; "action" is the final step that triggers the server's award.
# Only entries the public API can actually satisfy are listed; anything that
# needs the furnace GUI or a dimension change stays out of the first version.
ADVANCEMENT_PLANS = {
    "minecraft:story/mine_stone": {"items": {"cobblestone": 1}},
    "minecraft:story/upgrade_tools": {"items": {"stone_pickaxe": 1}},
    "minecraft:story/smelt_iron": {"items": {"iron_ingot": 1}, "furnace": True},
    "minecraft:story/iron_tools": {"items": {"iron_pickaxe": 1}, "furnace": True},
    "minecraft:story/obtain_armor": {"items": {"iron_chestplate": 1}, "furnace": True},
    "minecraft:story/mine_diamond": {"items": {"diamond": 1}, "furnace": True},
    "minecraft:adventure/kill_a_mob": {"items": {"wooden_sword": 1}, "action": "attack"},
    "minecraft:adventure/root": {"items": {}},
    # Cheap side quests: a bed is three sheep and three planks, breeding two
    # animals needs a little wheat, and a lava bucket is one iron trip.
    "minecraft:adventure/sleep_in_bed": {"items": {"bed": 1}, "action": "use_item"},
    "minecraft:husbandry/breed_an_animal": {"items": {"wheat": 2}, "action": "use_item"},
    "minecraft:husbandry/root": {"items": {"wheat": 2}, "action": "use_item"},
    "minecraft:story/lava_bucket": {"items": {"bucket": 1}, "action": "use_item"},
    # Reviewed candidates from tools/generate_side_plans.py.  Most proposals
    # were wrong (wheat for planting, attack for avoiding vibrations, a table
    # for the crafter achievement), so only verified ones are kept.
    "minecraft:husbandry/tame_an_animal": {"items": {"bone": 1}, "action": "use_item"},
    # More reviewed candidates.  Of 39 executable proposals from the model only
    # these four were semantically right; the rest misread the achievement
    # (four iron ingots for an iron golem, four diamonds for a full kit, wheat
    # for planting, a bucket for fishing).
    "minecraft:husbandry/axolotl_in_a_bucket": {"items": {"bucket": 1}, "action": "use_item"},
    "minecraft:husbandry/tadpole_in_a_bucket": {"items": {"bucket": 1}, "action": "use_item"},
    "minecraft:husbandry/wax_off": {"items": {"stone_axe": 1}, "action": "use_item"},
    "minecraft:adventure/lighten_up": {"items": {"torch": 1}, "action": "use_item"},
}

# Recipes that need the server's furnace window rather than `craft`.
# Furnace recipes use the *drop* names, matching RECIPES above and what mining
# actually puts in the bag.
SMELTING = {
    "iron_ingot": {"inputs": {"raw_iron": 1, "fuel": 1}, "output": 1},
    "gold_ingot": {"inputs": {"raw_gold": 1, "fuel": 1}, "output": 1},
    "copper_ingot": {"inputs": {"raw_copper": 1, "fuel": 1}, "output": 1},
}


def plan_for_advancement(advancement_id, counts=None, plans=None, *, stations_placed=None):
    """Material plan for one advancement, or None when it is out of reach.

    Returns ``{"goal": adv_id, "ready": True}`` when the requirement is already
    satisfied and only the triggering action is missing.
    """
    counts = dict(counts or {})
    spec = (plans or ADVANCEMENT_PLANS).get(advancement_id)
    if spec is None:
        return None
    items = spec.get("items") or {}
    missing = [(name, need) for name, need in items.items()
               if count_of(counts, name) < need]
    if not missing:
        return {"goal": advancement_id, "ready": True, "action": spec.get("action"),
                "craft": [], "gather": {}, "stations": [], "blocked": []}
    # Plan the first outstanding requirement; the rest follow in later rounds.
    item, need = missing[0]
    plan = plan_materials(item, need, counts, stations_placed=stations_placed)
    plan["goal"] = advancement_id
    plan["requirement"] = item
    return plan


def next_prerequisite_plan(plan, counts, stations_placed):
    """Return the lowest missing tool's material plan for the current goal."""
    visited = set()
    while plan and plan.get("blocked"):
        tool = plan["blocked"][0]
        if tool in visited:
            return None
        visited.add(tool)
        plan = plan_materials(tool, counts=counts, stations_placed=stations_placed)
    return plan


def estimate_cost(plan, counts=None, _depth=0):
    """Total action count a plan needs, prerequisites included.

    A goal that is "one dig away" but needs an iron pickaxe is not cheap: the
    pickaxe chain is recursively priced in, which is why digging diamonds does
    not outrank mining stone early on.  ``_depth`` stops tool cycles from
    recursing forever.
    """
    if not plan:
        return 0
    if plan.get("ready"):
        return 1
    crafts = sum(int(c.get("batches", 1)) for c in plan.get("craft", []))
    smelts = sum(1 for c in plan.get("craft", []) if c.get("kind") == "smelt")
    gathers = sum(int(v or 0) for v in plan.get("gather", {}).values())
    # A kill is a detour: find the mob, close in, swing, collect.  Priced with
    # its danger weight so hunting endermen never looks cheap.
    kills = sum(int(v or 0) for v in (plan.get("kill") or {}).values())
    kill_risk = sum(int((KILL_DROPS.get(name) or {}).get("risk", 2))
                    for name, amount in (plan.get("kill") or {}).items()
                    for _ in range(int(amount or 0)))
    cost = crafts + smelts * 3 + gathers * 2 + kills * 4 + kill_risk + 1
    blocked = plan.get("blocked") or []
    if _depth >= 3:
        return cost + len(blocked) * 6
    for tool in blocked:
        if tool in SMELTING:
            sub = plan_for_advancement("minecraft:story/smelt_iron", counts or {})
        else:
            sub = plan_materials(tool, 1, counts or {})
        cost += estimate_cost(sub, counts, _depth + 1) if sub else 6
    return cost
