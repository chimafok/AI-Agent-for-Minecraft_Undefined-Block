import math
import time
from dataclasses import replace

from .achievement_branches import hunt_for, optional, window
from .achievement_portals import build_portal, gravel, leave_portal, portal_travel
from .achievement_rules import (ANCIENT, BASTION, BLAZE, DIAMOND_ARMOR, FORTRESS, FORTRESS_BLOCKS,
                                NETHERITE_ARMOR, NETHERITE_HOE, NETHERITE_TEMPLATE, NETHER_BIOMES, PIGLIN_BARTER, PORTAL_TYPES,
                                SPYGLASS_GHAST, WITHER_SKULL)
from .actions import Action
from .probe import CARDINAL, TYPED_SCAN_MAX_RADIUS
from .strategy import action_key
from .world import cell

TEMPLATE = NETHERITE_TEMPLATE
BASTION_BLOCKS = {"polished_blackstone_bricks", "cracked_polished_blackstone_bricks",
                  "polished_blackstone_brick_stairs", "polished_blackstone_brick_wall",
                  "chiseled_polished_blackstone", "gilded_blackstone"}
STRUCTURE_BLOCKS = {FORTRESS: FORTRESS_BLOCKS, BASTION: BASTION_BLOCKS}
STRUCTURE_SCAN_RADII = (16, 32, 64, TYPED_SCAN_MAX_RADIUS)
BIOMES = {"nether_wastes", "crimson_forest", "warped_forest", "soul_sand_valley", "basalt_deltas"}
NETHER_ROUND_SECONDS = 90
NETHER_STALLED_ROUNDS = 3


def missing_armor(inventory, bag):
    armor = inventory.get("armor") or {}
    return [(slot, destination, diamond, netherite) for slot, destination, diamond in DIAMOND_ARMOR
            if not bag.get(netherite := diamond.replace("diamond_", "netherite_", 1))
            and (armor.get(slot) or {}).get("name") != netherite]


def netherite_units(bag):
    return bag["ancient_debris"] + bag["netherite_scrap"] + 4 * bag["netherite_ingot"]


def can_return(inventory, bag, done):
    if NETHERITE_ARMOR in done:
        return True
    return ANCIENT in done and bag[TEMPLATE] > 0 and netherite_units(bag) >= 4 * len(missing_armor(inventory, bag))


async def structure_hits(route, snap, done):
    observed = route.probe.observed_blocks(snap, FORTRESS_BLOCKS | BASTION_BLOCKS, STRUCTURE_SCAN_RADII[0])
    structures = {}
    confirmed = ANCIENT in done
    scans = route.state.setdefault("nether_structure_scans", {}) if confirmed else {}
    for goal, blocks in STRUCTURE_BLOCKS.items():
        hits = {(name, point) for name, point in observed if name in blocks}
        if confirmed:
            scan = scans.get(goal)
            if scan is None or math.dist(snap.pos, scan["center"]) > scan["radius"]:
                for radius in STRUCTURE_SCAN_RADII:
                    found = await route.hits(snap, blocks, radius)
                    if found:
                        break
                scan = scans[goal] = {"center": list(snap.pos), "radius": radius,
                                      "hits": [[name, list(point)] for name, point in found]}
            hits.update((name, tuple(point)) for name, point in scan["hits"])
        if hits:
            structures[goal] = sorted(hits, key=lambda hit: (math.dist(snap.pos, hit[1]), hit[1]))
    return structures


def track_exploration(route, snap, bag, done, structures):
    now = time.time()
    work = route.state.setdefault("nether_work", {})
    seen_biomes = work.setdefault("biomes", [])
    biome = snap.status.get("biome")
    if isinstance(biome, str):
        biome = biome.removeprefix("minecraft:")
        if biome in BIOMES and biome not in seen_biomes:
            seen_biomes.append(biome)
    discovered = work.setdefault("structures", [])
    for label in structures:
        if label not in discovered:
            discovered.append(label)
    progress = [netherite_units(bag), bag[TEMPLATE], len(seen_biomes), len(discovered), len(done)]
    previous = work.get("progress", ())
    if not previous or any(value > old for value, old in zip(progress, previous)):
        work.update(until=now + NETHER_ROUND_SECONDS, stalled=0,
                    progress=[max(value, old) for value, old in zip(progress, previous)] if previous else progress)
    elif now >= work["until"]:
        work["until"] = now + NETHER_ROUND_SECONDS
        work["stalled"] += 1
        if work["stalled"] >= NETHER_STALLED_ROUNDS:
            work["stalled"] = 0
            work["direction"] = (work.get("direction", -1) + 1) % len(CARDINAL)
            route.strategy.tunnel_anchor = None
            route.strategy.detour_heading = None
    return work


async def spot_ghast(route, snap, bag):
    if not bag["spyglass"]:
        return None
    for entity, point in await route.entities(snap, {"ghast"}, 32):
        action = Action("use_item", {"item": "spyglass", "target": {"entity_id": entity["id"]}, "ms": 800},
                        "用望远镜观察恶魂", "route_receipt", "spyglass",
                        evidence=cell(point), target_entity=entity["id"], purpose="route_spyglass")
        if not route.probe.deferred(action.name, action_key(action)):
            return action
    return None


async def return_from_nether(route, snap, inv, bag):
    route.state["nether_returning"] = True
    if route.strategy.mine_exit.entrance and route.in_mine(snap):
        if action := await route.strategy.return_to_mine_entrance(snap, bag, direct=True):
            return action
    if not route.state["portals"].get("nether", {}).get("valid"):
        # Reconcile a legacy checkpoint whose previous route already dismantled its portal.
        return await build_portal(route, snap, inv, bag)
    return await portal_travel(route, snap, "overworld", "nether_return")


async def explore_nether(route, snap, inv, bag, done, scores, remaining):
    dim = snap.scope[2]
    if route.state.get("outside_island"):
        return []
    if dim == "overworld":
        if route.state.get("nether_returned") or route.state.get("nether_died"):
            route.state["stage"] = 13
            return await route.finish(snap, inv, bag, done, scores, remaining)
        if not route.probe.dimension_allowed("nether"):
            route.state["stage"] = 13
            return await route.finish(snap, inv, bag, done, scores, remaining)
        if SPYGLASS_GHAST in scores and SPYGLASS_GHAST not in done and not bag["spyglass"]:
            if bag["amethyst_shard"] and (bag["copper_ingot"] + bag["raw_copper"] >= 2):
                if action := await route.need(snap, inv, bag, "spyglass"):
                    return route.choice("准备观察恶魂的望远镜", action)
        if not bag["flint_and_steel"]:
            return route.choice("准备打火石", await gravel(route, snap, inv, bag))
        return route.choice("第二次进入下界", await portal_travel(route, snap, "nether", "nether_enter"))
    if dim != "nether":
        return []

    route.state["nether_entered"] = True
    home = cell(snap.pos)
    if can_return(inv, bag, done):
        # Bring available blocks for copying the acquired template in the Overworld.
        required = max(0, len(missing_armor(inv, bag)) - bag[TEMPLATE])
        if bag["netherrack"] < required and not route.state.get("nether_returning"):
            for _, point in await route.hits(snap, {"netherrack"}, 4):
                if action := await route.dig(snap, bag, point, "netherrack", "netherrack", nearby=True, tier=1):
                    if not route.probe.deferred(action.name, action_key(action)):
                        return route.choice("带回复制锻造模板用的下界岩", action)
        return route.choice("用原下界门返回主世界", await return_from_nether(route, snap, inv, bag))
    if (await route.probe.block(snap, home)).get("name") in PORTAL_TYPES:
        return route.choice("离开下界传送门", await leave_portal(route, snap, "离开下界传送门"))
    route.state.pop("nether_returning", None)
    site = route.state.get("nether_mine_entrance")
    if site is None and not route.strategy.mine_exit.entrance:
        portal = (route.state["portals"].get("nether") or {}).get("pos")
        if portal and math.dist(home, portal) <= 6 and (await route.probe.floor_check(snap, home)).safe:
            site = route.state["nether_mine_entrance"] = list(home)
    if site and not route.strategy.mine_exit.entrance and (await route.probe.floor_check(snap, tuple(site))).safe:
        route.strategy.mine_exit.entrance = tuple(site)

    structures = await structure_hits(route, snap, done)
    work = track_exploration(route, snap, bag, done, structures)
    nearby_structures = {label for label, hits in structures.items() if math.dist(snap.pos, hits[0][1]) <= 16}
    work["structure_near"] = bool(nearby_structures)
    work["bastion_near"] = BASTION in nearby_structures
    for goal, item, mobs in ((BLAZE, "blaze_rod", {"blaze"}),
                             (WITHER_SKULL, "wither_skeleton_skull", {"wither_skeleton"})):
        if goal in scores and goal not in done:
            if action := await hunt_for(route, snap, item, mobs):
                return route.choice(goal, action)
            if route.mob:
                return []
    if SPYGLASS_GHAST in scores and SPYGLASS_GHAST not in done:
        if action := await spot_ghast(route, snap, bag):
            return route.choice(SPYGLASS_GHAST, action)
    if (PIGLIN_BARTER in scores and PIGLIN_BARTER not in done and not bag["gold_ingot"]
            and bag["gold_nugget"] >= 9 and await route.entities(snap, {"piglin"}, 5)):
        station = await route.strategy.station(snap, inv, bag, "crafting_table", nearby_only=True)
        if isinstance(station, Action):
            return route.choice(PIGLIN_BARTER, station)
        if station:
            return route.choice(PIGLIN_BARTER, Action("craft", {"item": "gold_ingot", "count": 1},
                                                       "合成交易用金锭", "gain", "gold_ingot", evidence=station))
    if choices := await optional(route, snap, inv, bag, done, scores, remaining, nearby=True,
                                 only=scores.keys() - {ANCIENT}):
        return choices

    need_debris = ANCIENT not in done or netherite_units(bag) < 4 * len(missing_armor(inv, bag))
    if need_debris:
        if not route.strategy.mine_exit.entrance and (await route.probe.floor_check(snap, home)).safe:
            route.state["nether_mine_entrance"] = list(home)
            route.strategy.mine_exit.entrance = home
        if action := await route.strategy.gather(snap, inv, bag, "ancient_debris"):
            if not route.probe.deferred(action.name, action_key(action)):
                return route.choice("按矿物流程开采远古残骸", action)
    for goal, targets in ((BASTION, {BASTION, "minecraft:nether/loot_bastion"}),
                          (FORTRESS, {FORTRESS, BLAZE, WITHER_SKULL})):
        if goal not in structures or not ((targets & scores.keys()) - done or goal == BASTION and not bag[TEMPLATE]):
            continue
        for _, point in structures[goal]:
            if math.dist(snap.pos, point) > 5:
                if action := await route.strategy.move_toward(snap, point, "靠近已发现的下界结构", detour=True):
                    if not route.probe.deferred(action.name, action_key(action)):
                        return route.choice(goal, action)
    if not need_debris and not bag[TEMPLATE] and route.in_mine(snap):
        if action := await route.strategy.return_to_mine_entrance(snap, bag, direct=True):
            return route.choice("返回矿口寻找堡垒遗迹", action)
    if choices := await optional(route, snap, inv, bag, done, scores, remaining, only=scores.keys() - {ANCIENT}):
        return choices
    direction = work.get("direction")
    action = await route.scout(snap, direction=CARDINAL[direction]) if direction is not None else None
    if not action:
        action = await route.scout(snap)
    objective = ("寻找堡垒遗迹的升级模板" if not bag[TEMPLATE] and not need_debris
                 else "寻找未探索的下界群系" if NETHER_BIOMES in scores and NETHER_BIOMES not in done
                 else "沿安全路线继续勘探")
    return route.choice(objective, action)


async def smith(route, snap, inv, bag, base, product, slot=None):
    if not bag[TEMPLATE]:
        return None
    if not bag[base]:
        if slot and ((inv.get("armor") or {}).get(slot[0]) or {}).get("name") == base:
            # The controller can swap an equipped piece for another one, but only
            # exposes main inventory when placing a base into the smithing window.
            spare = base.replace("diamond_", "iron_", 1)
            if not bag[spare]:
                return await route.need(snap, inv, bag, spare)
            return Action("equip", {"item": spare, "slot": slot[1]}, "换下待升级的钻石护甲", "armor", spare)
        return await route.need(snap, inv, bag, base)
    if not bag["netherite_ingot"]:
        return await route.need(snap, inv, bag, "netherite_ingot")
    station = await route.strategy.station(snap, inv, bag, "smithing_table")
    if isinstance(station, Action):
        return station
    if station is None:
        return await route.need(snap, inv, bag, "smithing_table")
    reach = await route.reach(snap, station, "靠近锻造台")
    if reach is not True:
        return reach
    ops = [{"op": "put", "item": name, "count": 1, "to": section}
           for name, section in ((TEMPLATE, "template"), (base, "base"), ("netherite_ingot", "addition"))]
    ops.append({"op": "take", "from": "output", "count": 1})
    return replace(window({"pos": list(station)}, "升级为下界合金装备", block="smithing_table",
                          point=station, ops=ops, verify="gain"), item=product)


async def finish_upgrades(route, snap, inv, bag, done, scores):
    armor = inv.get("armor") or {}
    for slot, destination, base in DIAMOND_ARMOR:
        product = base.replace("diamond_", "netherite_", 1)
        if bag[product] and (armor.get(slot) or {}).get("name") != product:
            return Action("equip", {"item": product, "slot": destination}, "穿上下界合金护甲", "armor", product)
    missing = missing_armor(inv, bag)
    armor_goal = NETHERITE_ARMOR not in done and bool(missing)
    hoe_goal = NETHERITE_HOE in scores and NETHERITE_HOE not in done and not bag["netherite_hoe"]
    if not (armor_goal or hoe_goal) or not bag[TEMPLATE]:
        return None
    amount = len(missing) if armor_goal else 1
    if netherite_units(bag) < 4 * amount:
        return None
    if bag[TEMPLATE] < amount:
        return await route.need(snap, inv, bag, TEMPLATE, amount)
    if armor_goal:
        observed, destination, base, product = missing[0]
        return await smith(route, snap, inv, bag, base, product, (observed, destination))
    return await smith(route, snap, inv, bag, "diamond_hoe", "netherite_hoe")
