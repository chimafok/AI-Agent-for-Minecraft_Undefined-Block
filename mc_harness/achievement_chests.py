import math
from collections import Counter
from dataclasses import replace

from .achievement_branches import cached_window, window
from .achievement_rules import (ADVENTURE, ANCIENT, BLAZE, BREED_ANIMAL, BREW, BUCKET_FISH, CRYING,
                                DIAMOND_ARMOR, EARLY_DIAMOND_PICKAXES, ENCHANT, FISH, HUSBANDRY, LODESTONE,
                                NETHERITE_ARMOR, NETHERITE_HOE, NETHERITE_TEMPLATE, PIGLIN_BARTER, PLANT,
                                RESPAWN_ANCHOR, SLEEP, SPYGLASS_GHAST, WITHER_SKULL)
from .inventory import FOOD_POINTS, FOOD_PRIORITY, stock
from .strategy import RECIPES, SMELTS, action_key
from .world import stand_cell, stand_position

CHESTS = {"chest", "trapped_chest"}
DETECT_RADIUS = 12
ROUTE_RADIUS = 8
BASTION_SCAN_CELL = 6
BASTION_SCAN_RETRY_SECONDS = 10
TEMPLATE = NETHERITE_TEMPLATE
EARLY_SUPPLIES = {
    "crafting_table": 1, "stone_pickaxe": 1, "furnace": 1, "iron_pickaxe": 1, "shield": 1,
    "iron_boots": 1, "bucket": 2, "diamond_pickaxe": EARLY_DIAMOND_PICKAXES, "diamond_sword": 1, "diamond": 2,
    **{item: 1 for _, _, item in DIAMOND_ARMOR},
}
GOAL_SUPPLIES = {
    ENCHANT: {"enchanting_table": 1, "lapis_lazuli": 1},
    FISH: {"fishing_rod": 1}, PLANT: {"wheat_seeds": 1, "wooden_hoe": 1},
    BREED_ANIMAL: {"wheat": 2, "carrot": 2}, ANCIENT: {"diamond_pickaxe": 1},
    CRYING: {"crying_obsidian": 1}, PIGLIN_BARTER: {"gold_ingot": 1},
    RESPAWN_ANCHOR: {"respawn_anchor": 1, "glowstone": 4},
    SPYGLASS_GHAST: {"spyglass": 1}, NETHERITE_HOE: {"diamond_hoe": 1},
    BUCKET_FISH: {"water_bucket": 1}, LODESTONE: {"compass": 1, "lodestone": 1},
    HUSBANDRY + "tame_an_animal": {"bone": 1},
    HUSBANDRY + "make_a_sign_glow": {"glow_ink_sac": 1},
    ADVENTURE + "trade": {"emerald": 1},
    BLAZE: {"blaze_rod": 1}, WITHER_SKULL: {"wither_skeleton_skull": 1},
    BREW: {"nether_wart": 1, "blaze_powder": 1},
}


def remaining_supplies(stage, inventory, bag, done, scores, armor_left, *, portal_ready=False):
    """Expand missing goal supplies through the same recipes used by the planner."""
    held = Counter(bag)
    held.update(entry["name"] for entry in (inventory.get("armor") or {}).values()
                if entry and entry.get("name"))
    wanted = Counter()
    if stage < 6:
        wanted.update(EARLY_SUPPLIES)
        for stone, better in (("stone_pickaxe", "iron_pickaxe"), ("iron_pickaxe", "diamond_pickaxe")):
            if held[better] or held["diamond_pickaxe"]:
                wanted.pop(stone, None)
    if stage <= 7 and not portal_ready:
        obsidian = 14 if stage <= 6 and (ENCHANT not in scores or ENCHANT in done) else 10
        wanted.update({"flint_and_steel": 1, "obsidian": obsidian})
    if bag.get("torch", 0) <= 4:
        wanted["torch"] = 8
    for goal, supplies in GOAL_SUPPLIES.items():
        if goal not in done and goal in scores:
            wanted.update(supplies)
    if SLEEP in scores and SLEEP not in done and not any(item.endswith("_bed") for item in held):
        wanted["white_bed"] = 1
    if stage <= 13 and NETHERITE_ARMOR not in done and armor_left:
        wanted["netherite_ingot"] += armor_left
        wanted["smithing_table"] = 1
        missing_templates = armor_left - held[TEMPLATE]
        if missing_templates > 0:
            wanted[TEMPLATE] = armor_left
            copies = armor_left - max(1, held[TEMPLATE])
            wanted.update({"diamond": copies * 7, "netherrack": copies})
    # Each missing recipe adds to shared ingredient demand before comparing stock.
    # Parents must expand before their ingredients, including smelt inputs.
    def depth(item, visited=()):
        if item in visited or item == TEMPLATE:
            return 0
        recipes = RECIPES.get(item, (1, {}, False))[1]
        children = recipes or ({SMELTS[item]: 1} if item in SMELTS else {})
        return 1 + max((depth(child, (*visited, item)) for child in children), default=-1)

    while wanted:
        item = max(wanted, key=depth)
        amount = wanted.pop(item)
        missing = amount - stock(held, item)
        if missing <= 0:
            continue
        yield item
        if item in SMELTS:
            wanted[SMELTS[item]] += missing
            if item != "charcoal":
                wanted["@coal"] = max(wanted["@coal"], math.ceil(missing / 8))
        elif item in RECIPES and item != TEMPLATE:
            output, materials, _ = RECIPES[item]
            batches = math.ceil(missing / output)
            wanted.update({child: count * batches for child, count in materials.items()})


def supplies_to_take(inventory, bag, contents, wanted):
    food_missing = not any(bag.get(name, 0) for name in FOOD_POINTS)
    wanted = set(wanted)
    if bag.get("torch", 0) <= 4:
        wanted.add("torch")
    if food_missing:
        wanted.update(FOOD_POINTS)
    # Match recipe aliases and equivalent bed/wool variants to real stacks.
    candidates = []
    counts = Counter()
    for name, amount in contents.items():
        if (name in wanted or any(alias.startswith("@") and stock({name: 1}, alias) for alias in wanted)
                or ("white_bed" in wanted and name.endswith("_bed"))
                or ("white_wool" in wanted and name.endswith("_wool"))):
            if inventory.get("empty_slots") == 0:
                stackable = not (name.endswith(("_pickaxe", "_sword", "_helmet", "_boots", "_chestplate",
                                               "_leggings", "_hoe", "_axe", "_rod", "_bed"))
                                 or name in {"bow", "crossbow", "spyglass", "shield", "water_bucket"})
                slots = inventory.get("items") or ()
                if not stackable or not any(item.get("name") == name and item.get("count", 64) < 64 for item in slots):
                    continue
            counts[name] = amount
            candidates.append(name)
    food_order = {name: rank for rank, name in enumerate(FOOD_PRIORITY)}
    candidates.sort(key=lambda name: (food_order.get(name, len(food_order)) if food_missing else 0,
                                      name != TEMPLATE, name != "torch", name))
    return [(name, counts[name]) for name in candidates]


def surface_milestones(route, inv, bag, done):
    worn = {entry["name"] for entry in (inv.get("armor") or {}).values() if entry and entry.get("name")}
    milestones = set(done)
    for name, quantity in EARLY_SUPPLIES.items():
        if name in worn or stock(bag, name) >= quantity or route.strategy.station_reserved(name):
            milestones.add(name)
    return milestones


def remember_chests(route, snap):
    records = route.state.setdefault("chests", {}).setdefault(snap.scope[2], {})
    for _, point in route.probe.observed_blocks(snap, CHESTS, DETECT_RADIUS):
        key = ",".join(map(str, point))
        records.setdefault(key, {"pos": list(point)})
    return records


def chest_candidates(route, snap, records, active, radius):
    candidates = []
    for key, record in records.items():
        point = tuple(record["pos"])
        distance = math.dist(snap.pos, stand_position(point))
        resuming = active == [snap.scope[2], key]
        if not resuming and (record.get("opened") or distance > radius):
            continue
        if not route.probe.inside(snap, point) or route.probe.deferred("chest", point):
            continue
        candidates.append((not resuming, distance, key, point, record))
    return sorted(candidates)


async def visit_chest(route, snap, inv, bag, done, scores, armor_left, *,
                      surface_allowed, structure=False, search_bastion=False):
    dim = snap.scope[2]
    records = remember_chests(route, snap)
    active = route.state.get("chest_visit")
    if dim == "overworld":
        if not (active and active[0] == dim) and not (surface_allowed or route.in_mine(snap)):
            return None
    radius = DETECT_RADIUS if structure or search_bastion else ROUTE_RADIUS
    candidates = chest_candidates(route, snap, records, active, radius)
    if not candidates and search_bastion:
        area = tuple(axis // BASTION_SCAN_CELL for axis in stand_cell(snap))
        if not route.probe.deferred("bastion_chest_scan", area):
            route.probe.defer("bastion_chest_scan", area, BASTION_SCAN_RETRY_SECONDS)
            for _, point in await route.hits(snap, CHESTS, DETECT_RADIUS):
                records.setdefault(",".join(map(str, point)), {"pos": list(point)})
            candidates = chest_candidates(route, snap, records, active, radius)

    for _, _, key, point, record in candidates:
        block = await route.probe.block(snap, point)
        if block.get("name") not in CHESTS:
            if block.get("name"):
                del records[key]
            continue
        target = {"pos": list(point)}
        if await route.strategy.work_block_reachable(snap, point):
            view = cached_window(route, snap, target)
            if view:
                contents = Counter()
                for item in (view.get("sections") or {}).get("container", ()):
                    if item.get("name") and isinstance(item.get("count"), int):
                        contents[item["name"]] += item["count"]
                portal_ready = bool((route.state["portals"].get("overworld") or {}).get("valid"))
                wanted = remaining_supplies(route.state["stage"], inv, bag, done, scores, armor_left,
                                            portal_ready=portal_ready)
                action = None
                for name, count in supplies_to_take(inv, bag, contents, wanted):
                    take = window(target, "取出目标所需物品", block=block["name"], point=point,
                                  ops=[{"op": "take", "from": "container", "item": name, "count": count}],
                                  verify="gain")
                    take = replace(take, item=name)
                    if not route.probe.deferred(take.name, action_key(take)):
                        action = take
                        break
                if action is None:
                    record["opened"] = True
                    continue
            else:
                action = window(target, "打开已记录的宝箱", block=block["name"], point=point)
        else:
            action = await route.reach(snap, point, "沿安全路线靠近宝箱")
            if not action and (dim == "nether" or route.in_mine(snap)):
                action = await route.strategy.plan_mining_approach(
                    snap, inv, bag, (point,), can_interact=route.strategy.work_block_reachable, liquid="chest")
        if action and not route.probe.deferred(action.name, action_key(action)):
            route.state["chest_visit"] = [dim, key]
            return action
        route.probe.defer("chest", point, 20)
    route.state.pop("chest_visit", None)
    return None
