import math
from dataclasses import replace

from .achievement_branches import hunt_for, optional, window
from .achievement_chests import visit_chest
from .achievement_portals import build_portal, gravel, leave_portal, portal_travel
from .achievement_rules import (ANCIENT, BASTION, BLAZE, DIAMOND_ARMOR, FORTRESS, FORTRESS_BLOCKS,
                                NETHERITE_ARMOR, NETHERITE_HOE, NETHERITE_TEMPLATE, NETHER_BIOMES, PIGLIN_BARTER, PORTAL_TYPES,
                                SPYGLASS_GHAST, WITHER_SKULL)
from .actions import Action
from .probe import CARDINAL, TYPED_SCAN_MAX_RADIUS
from .strategy import MiningPassage, action_key
from .world import cell, stand_cell

TEMPLATE = NETHERITE_TEMPLATE
BASTION_BLOCKS = {"polished_blackstone_bricks", "cracked_polished_blackstone_bricks",
                  "polished_blackstone_brick_stairs", "polished_blackstone_brick_wall",
                  "chiseled_polished_blackstone", "gilded_blackstone"}
FORTRESS_MARKERS = FORTRESS_BLOCKS - {"spawner"}
STRUCTURE_BLOCKS = {FORTRESS: FORTRESS_MARKERS, BASTION: BASTION_BLOCKS}
STRUCTURE_SCAN_RADII = (16, 32, 64, TYPED_SCAN_MAX_RADIUS)
STRUCTURE_SEARCH_Y = 40
STRUCTURE_SEARCH_DEBRIS = 16


def missing_armor(inventory, bag):
    armor = inventory.get("armor") or {}
    return [(slot, destination, diamond, netherite) for slot, destination, diamond in DIAMOND_ARMOR
            if not bag.get(netherite := diamond.replace("diamond_", "netherite_", 1))
            and (armor.get(slot) or {}).get("name") != netherite]


def netherite_units(bag):
    return bag["ancient_debris"] + bag["netherite_scrap"] + 4 * bag["netherite_ingot"]


def needs_debris(inventory, bag, done):
    required = 4 * len(missing_armor(inventory, bag))
    if required and not bag[TEMPLATE]:
        required = max(required, STRUCTURE_SEARCH_DEBRIS)
    return ANCIENT not in done or netherite_units(bag) < required


def needs_template(inventory, bag, done):
    return not bag[TEMPLATE] and not needs_debris(inventory, bag, done)


def can_return(inventory, bag, done):
    if NETHERITE_ARMOR in done:
        return True
    return bag[TEMPLATE] > 0 and not needs_debris(inventory, bag, done)


async def structure_hits(route, snap, done, *, scan_goals=STRUCTURE_BLOCKS, refresh_distance=None):
    observed = route.probe.observed_blocks(snap, FORTRESS_MARKERS | BASTION_BLOCKS, STRUCTURE_SCAN_RADII[0])
    structures = {}
    confirmed = ANCIENT in done
    scans = route.state.setdefault("nether_structure_scans", {}) if confirmed else {}
    for goal, blocks in STRUCTURE_BLOCKS.items():
        hits = {(name, point) for name, point in observed if name in blocks}
        scan = scans.get(goal)
        if confirmed and goal in scan_goals:
            if scan is not None:
                distance = scan["radius"] if refresh_distance is None else min(scan["radius"], refresh_distance)
            if scan is None or math.dist(snap.pos, scan["center"]) > distance:
                for radius in STRUCTURE_SCAN_RADII:
                    found = await route.hits(snap, blocks, radius)
                    if found:
                        break
                scan = scans[goal] = {"center": list(snap.pos), "radius": radius,
                                      "hits": [[name, list(point)] for name, point in found]}
        if scan:
            hits.update((name, tuple(point)) for name, point in scan["hits"] if name in blocks)
        if hits:
            structures[goal] = sorted(hits, key=lambda hit: (math.dist(snap.pos, hit[1]), hit[1]))
    return structures


def remember_structure_sites(route, snap, structures, work):
    sites = work.setdefault("structure_sites", {})
    if "structure_order" not in work:
        work.pop("structure_target", None)
    order = work.setdefault("structure_order", [])
    for goal, site in sites.items():
        point = tuple(site["pos"])
        if (goal not in structures and site["block"] in STRUCTURE_BLOCKS.get(goal, ())
                and route.probe.inside(snap, point, 1)):
            structures[goal] = [(site["block"], point)]
    for goal in sorted(structures, key=lambda goal: math.dist(snap.pos, structures[goal][0][1])):
        name, point = structures[goal][0]
        sites.setdefault(goal, {"block": name, "pos": list(point)})
        if goal not in order:
            order.append(goal)


async def advance_structure_passage(route, snap, inv, bag, work, *, toward=None):
    strategy = route.strategy
    home = stand_cell(snap)
    x, y, z = home
    if y != STRUCTURE_SEARCH_Y:
        distances = strategy.mine_exit.distances(home)
        stand = min((point for point in distances if point[1] == STRUCTURE_SEARCH_Y),
                    key=lambda point: (distances[point], point), default=None)
        if stand is not None and (action := await strategy.follow_mine_route(snap, stand, repair_with=bag)):
            return action
        if y < STRUCTURE_SEARCH_Y:
            return await strategy.climb_surface(snap, inv, bag, (x, STRUCTURE_SEARCH_Y, z), stand_goal=True)
        return await strategy.descend(snap, inv, bag, item="ancient_debris", passage_only=True)

    heading = tuple(work.get("structure_heading", ()))
    if heading in CARDINAL:
        directions = (heading,)
    elif toward is not None:
        directions = sorted(CARDINAL, key=lambda direction: math.dist((x + direction[0], y, z + direction[1]), toward))
    else:
        directions = CARDINAL
    for dx, dz in directions:
        landing = x + dx, y, z + dz
        if not route.probe.waypoint_available(snap, landing):
            continue
        if action := await strategy.continue_mining_passage(
                snap, inv, bag, step=MiningPassage(home, landing), supply_target=toward,
                dig_summary="沿 Y=40 开挖通道寻找下界结构"):
            work["structure_heading"] = [dx, dz]
            return action
    strategy.blocked_reason = strategy.blocked_reason or "Y=40 的勘探方向暂无可安全施工的下一段"
    return None


async def approach_structure(route, snap, inv, bag, hits, *, enter=False):
    points = [point for _, point in hits[:8]]
    if enter:
        stands = [(x, y + 1, z) for _, (x, y, z) in hits]
        if action := await route.strategy.resource_route(
                snap, points[0], stands, "前往已核验的下界要塞站位", avoid=route.probe.walked):
            return action
    for point in points:
        if action := await route.strategy.move_toward(
                snap, point, "靠近已发现的下界结构", detour=True, work_block=True):
            if not route.probe.deferred(action.name, action_key(action)):
                return action
    return await route.strategy.plan_mining_approach(
        snap, inv, bag, points, can_interact=route.strategy.work_block_reachable, liquid=None)


async def search_structures(route, snap, inv, bag, done, scores, structures, work):
    current = work.get("structure_target")
    if FORTRESS in done:
        goal = BASTION
    elif current in structures:
        goal = current
    else:
        goal = next((site for site in work["structure_order"] if site in structures), None)
    if current != goal:
        work["structure_target"] = goal
        work.pop("structure_heading", None)
        route.strategy.mining_route = None
    hits = structures.get(goal, ())
    if goal == BASTION and hits:
        if work["bastion_near"]:
            if action := await visit_chest(
                    route, snap, inv, bag, done, scores, len(missing_armor(inv, bag)),
                    surface_allowed=False, structure=True, search_bastion=True):
                return route.choice("寻找堡垒遗迹的升级模板", action)
        if math.dist(snap.pos, hits[0][1]) <= 5:
            return route.choice("在堡垒遗迹中寻找宝箱", await route.scout(snap))
    if hits:
        action = await approach_structure(route, snap, inv, bag, hits, enter=goal == FORTRESS)
        if action is None:
            action = await advance_structure_passage(route, snap, inv, bag, work, toward=hits[0][1])
        return route.choice(goal, action)
    objective = "沿 Y=40 寻找堡垒遗迹" if goal == BASTION else "沿 Y=40 寻找下界要塞或堡垒遗迹"
    return route.choice(objective, await advance_structure_passage(route, snap, inv, bag, work))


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


async def return_from_nether(route, snap, inv, bag, *, kind="nether_return"):
    if kind == "nether_return":
        route.state["nether_returning"] = True
    if route.strategy.mine_exit.entrance and route.in_mine(snap):
        if action := await route.strategy.return_to_mine_entrance(snap, bag, direct=True):
            return action
    if not route.state["portals"].get("nether", {}).get("valid"):
        # Reconcile a legacy checkpoint whose previous route already dismantled its portal.
        return await build_portal(route, snap, inv, bag)
    return await portal_travel(route, snap, "overworld", kind)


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
    home = stand_cell(snap)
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

    work = route.state.setdefault("nether_work", {})
    need_debris = needs_debris(inv, bag, done)
    seeking_template = not need_debris and not bag[TEMPLATE]
    target = work.get("structure_target")
    if seeking_template and FORTRESS in done:
        scan_goals = (BASTION,)
    elif seeking_template and target in work.get("structure_order", ()):
        scan_goals = (target,)
    else:
        scan_goals = STRUCTURE_BLOCKS
    structures = await structure_hits(route, snap, done, scan_goals=scan_goals,
                                      refresh_distance=STRUCTURE_SCAN_RADII[0] if seeking_template else None)
    remember_structure_sites(route, snap, structures, work)
    nearby_structures = {label for label, hits in structures.items() if math.dist(snap.pos, hits[0][1]) <= 16}
    work["structure_near"] = bool(nearby_structures)
    work["bastion_near"] = BASTION in nearby_structures
    if seeking_template:
        return await search_structures(route, snap, inv, bag, done, scores, structures, work)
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
    if choices := await optional(route, snap, inv, bag, done, scores, remaining, only=scores.keys() - {ANCIENT}):
        return choices
    objective = ("寻找未探索的下界群系" if NETHER_BIOMES in scores and NETHER_BIOMES not in done
                 else "沿安全路线继续勘探")
    return route.choice(objective, await route.scout(snap))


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
