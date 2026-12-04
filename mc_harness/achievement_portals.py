import asyncio
import math
import time
from dataclasses import replace

from .actions import Action
from .achievement_rules import ANCIENT, FORTRESS, FORTRESS_BLOCKS, LAVA_BUCKET, PORTAL_TYPES, add
from .inventory import BRIDGE_BLOCKS, meets_pick_requirement
from .navigation import HORIZONTAL_RANGE, VERTICAL_RANGE, Terrain, dry_air, return_cell_protected
from .probe import (
    AIR, CARDINAL, PLACEMENT_OFFSETS, TYPED_SCAN_MAX_RADIUS, solid_ground, solid_placement_support,
    standing_support, thin_snow, walk_clearance, wet_block,
)
from .strategy import RECIPES, interaction_stands
from .surface_search import find_surface_block, scout_surface, surface_dig
from .world import cell, stand_position


def _typed_scan_radii(start):
    return (*range(start, TYPED_SCAN_MAX_RADIUS, 16), TYPED_SCAN_MAX_RADIUS)


PORTAL_OBSIDIAN = 10
PORTAL_CROSSING_TIMEOUT = 18
OBSIDIAN_RESERVE = PORTAL_OBSIDIAN + RECIPES["enchanting_table"][1]["obsidian"]
LIQUID_SCAN_RADIUS = 32
LAVA_SCAN_RADII = _typed_scan_radii(LIQUID_SCAN_RADIUS)
GRAVEL_SCAN_RADII = _typed_scan_radii(24)
LAVA_SEARCH_LEVEL = -54
LOW_FLOOR_HEIGHTS = {"soul_sand": 0.875}


def site_point(base, axis, side, height):
    return add(base, side if axis == "x" else 0, height, side if axis == "z" else 0)


def portal_layout(base, axis):
    # Base is the first of the two bottom obsidian blocks.
    frame = [(0, 0), (1, 0), *((side, y) for y in (1, 2, 3) for side in (-1, 2)), (0, 4), (1, 4)]
    inside = [(side, y) for y in (1, 2, 3) for side in (0, 1)]
    return ([site_point(base, axis, *offset) for offset in frame],
            [site_point(base, axis, *offset) for offset in inside],
            [site_point(base, axis, side, 0) for side in (-1, 2)])


async def sources(route, snap, name, *, nearby=False, radius=LIQUID_SCAN_RADIUS, **scan):
    if name == "lava" and not await route.probe.underground_cover(snap, cell(snap.pos)):
        return []
    hits = await route.hits(snap, {name}, 5 if nearby else radius, properties={"level": 0}, **scan)
    if name != "lava":
        return [point for _, point in hits]
    return [point for _, point in hits if await route.probe.underground_cover(snap, point)]


async def lava_bucket_surfaces(route, snap, points, *, enclosed=False):
    points = tuple(points)
    overhead = await asyncio.gather(*(route.probe.block(snap, add(point, dy=1)) for point in points))
    exposed = [point for point, above in zip(points, overhead) if dry_air(above)]
    if not enclosed:
        return exposed
    terrain = Terrain(route.probe, snap)
    stands = await asyncio.gather(*(terrain.lava_compartment_stands(point, {}) for point in exposed))
    return [point for point, approaches in zip(exposed, stands) if approaches]


async def collect_lava(route, snap, points, *, refresh=False):
    for point in await lava_bucket_surfaces(route, snap, points):
        if route.probe.deferred("interact", point):
            continue
        if refresh:
            block = await route.probe.block(snap, point, renewed=True)
            if (block.get("name") != "lava" or str((block.get("properties") or {}).get("level")) != "0"
                    or not await route.probe.underground_cover(snap, point)):
                continue
        if action := await route.interact(snap, point, "lava", "bucket", "装取一桶岩浆",
                                         "gain", expected="lava_bucket"):
            route.state["lava_source"] = list(point)
            return action
    return None


async def collect_water(route, snap, inv, bag, *, nearby=False, surface=False):
    scan = {"limit": 256} if surface else {}
    points = [point for point in await sources(route, snap, "water", nearby=nearby, **scan)
              if not route.probe.deferred("interact", point)]
    label = "装取造黑曜石的水"
    for point in points:
        if action := await route.interact(snap, point, "water", "bucket", label,
                                         "gain", expected="water_bucket", nearby=True):
            route.state["obsidian_water_source"] = list(point)
            return action
    if nearby:
        return None
    # The bucket must be able to aim down at the top of a source.
    exposed = [point for point, above in zip(points, await asyncio.gather(
        *(route.probe.block(snap, add(point, dy=1)) for point in points))) if dry_air(above)]
    if surface:
        return await approach_shore(route, snap, exposed, label)
    for point in exposed[:4]:
        if action := await route.approach_water(snap, point, label, nearby=False):
            return action
    if exposed:
        return await route.strategy.plan_mining_approach(snap, inv, bag, exposed,
                                                       can_interact=route.water_bucket_from_tunnel, liquid="water")
    return None


async def approach_shore(route, snap, sources, label):
    home = cell(snap.pos)
    liquid = set(sources)
    by_stand = {}
    for point in sources:
        for stand in interaction_stands(point):
            x, y, z = stand
            if (abs(y - home[1]) <= VERTICAL_RANGE and max(abs(x - home[0]), abs(z - home[2])) <= HORIZONTAL_RANGE
                    and stand not in liquid and add(stand, dy=-1) not in liquid):
                by_stand.setdefault(stand, []).append(point)
    terrain = Terrain(route.probe, snap)
    stands = tuple(by_stand)
    floors = await terrain.read([add(stand, dy=-1) for stand in stands], {})
    supported = [stand for stand, floor in zip(stands, floors) if standing_support(floor) and not wet_block(floor)]
    body = await terrain.read([p for stand in supported for p in (stand, add(stand, dy=1))], {})
    dry_stands = [stand for stand, feet, head in zip(supported, body[::2], body[1::2])
                  if walk_clearance(feet) and walk_clearance(head)]

    async def reachable(state, terrain):
        for point in by_stand[state.point]:
            if await route.bucket_reachable(snap, point, origin=stand_position(state.point), terrain=terrain):
                return True
        return False

    return await route.strategy.resource_route(snap, None, dry_stands, label, check=reachable)


async def mine_obsidian(route, snap, inv, bag, *, opportunistic):
    strategy = route.strategy
    if strategy.allow_pickup and (action := await strategy.pickup(snap, "obsidian")):
        if not opportunistic or (action.destination and math.dist(snap.pos, action.destination) <= 5):
            return action
    dim = snap.scope[2]
    record = route.state["portals"].get(dim) or {}
    if record.get("valid"):
        site = route.state.get("portal_sites", {}).get(dim)
        if site:
            frame, _, _ = portal_layout(tuple(site["base"]), site["axis"])
            excluded = set(frame)
        else:
            x, y, z = record["pos"]
            # A crossing records one interior cell, which may not be the lowest one.
            excluded = {(x + dx, y + dy, z + dz) for dx in range(-2, 3)
                        for dy in range(-3, 4) for dz in range(-2, 3)}
        return await strategy.gather_mineral(snap, inv, bag, "obsidian", local_only=opportunistic, exclude=excluded)
    return await strategy.gather_mineral(snap, inv, bag, "obsidian", local_only=opportunistic)


async def pour_obsidian(route, snap, inv, bag, lava, terrain, *, opportunistic, keep_lava):
    placements = []
    home = cell(snap.pos)
    candidates = dict.fromkeys(add(source, dx, dy, dz) for source in lava
                               for dy in (0, 1) for dx, dz in CARDINAL)
    for point in candidates:
        if (point in {home, add(home, dy=-1)} or return_cell_protected(route.strategy, point)
                or route.probe.deferred("interact", point)):
            continue
        if keep_lava and keep_lava[1] <= point[1] and sum(abs(keep_lava[i] - point[i]) for i in (0, 2)) <= 8:
            continue
        block, below = await terrain.read((point, add(point, dy=-1)), {})
        if block.get("name") not in AIR or not solid_ground(below.get("name")):
            continue
        if await route.pour_from_tunnel(snap, point, origin=snap.pos, terrain=terrain, edits={}):
            if action := await route.interact(snap, point, "air", "water_bucket", "让水流接触岩浆源",
                                             "route_pour", expected="bucket", nearby=True):
                route.state["water_placement"] = list(point)
                route.state["obsidian_batch"] = [list(source) for source in lava if math.dist(source, point) <= 8]
                return action
        if not opportunistic and meets_pick_requirement(bag, 1) and (port := await route.obsidian_pour_port(
                snap, point, origin=snap.pos, terrain=terrain, edits={})):
            opening, name = port
            return route.strategy.dig_action(opening, name, "", "开出倒水的单格作业口",
                                             stationary=True, purpose="route_obsidian_port")
        placements.append(point)
    if not opportunistic and placements:
        return await route.strategy.plan_mining_approach(
            snap, inv, bag, placements, can_interact=route.plan_obsidian_pour, liquid="water_pour", build_shell=True)
    return None


async def liquids(route, snap, inv, bag, done, *, opportunistic, reserve=OBSIDIAN_RESERVE, lava_only=False):
    route.state.pop("obsidian_advance", None)
    if bag["lava_bucket"]:
        route.state["lava_banked"] = True
        if not route.state.get("lava_retained"):
            point = route.state.get("lava_source")
            if point and (action := await route.interact(
                    snap, tuple(point), "air", "lava_bucket", "倒回原位并收回空桶", "route_pour", expected="bucket")):
                return action
            if opportunistic:
                return None
            route.state["lava_retained"] = True
        if not (bag["bucket"] or bag["water_bucket"]):
            return await route.need(snap, inv, bag, "bucket")
    if lava_only:
        return None
    pending = route.state.get("water_placement")
    if pending and (bag["bucket"] or bag["water_bucket"]):
        point = tuple(pending)
        block = await route.probe.block(snap, point, renewed=True)
        if (block.get("name") == "water" and str((block.get("properties") or {}).get("level")) == "0"
                and bag["bucket"]):
            route.state["obsidian_poured"] = True
            poured_at = route.state.setdefault("water_poured_at", time.time())
            if time.time() - poured_at < 2:
                return None
            return await route.interact(snap, point, "water", "bucket", "收回造黑曜石的水源",
                                       "gain", expected="water_bucket", nearby=True)
        if (not bag["water_bucket"] or block.get("name") not in AIR
                or route.state.get("water_poured_at")):
            route.state.pop("water_placement", None)
            route.state.pop("water_poured_at", None)
        elif action := await route.interact(snap, point, "air", "water_bucket", "让水流接触岩浆源",
                                           "route_pour", expected="bucket", nearby=True):
            return action
    if not opportunistic and (trip := route.state.get("obsidian_water_trip")):
        home = cell(snap.pos)
        entrance = route.strategy.mine_exit.entrance
        if bag["water_bucket"]:
            trip.pop("search", None)
            if trip["surface"] and entrance:
                if home != entrance:
                    return (await route.strategy.resource_route(snap, entrance, {entrance}, "带水返回矿道入口",
                                                                partial=True)
                            or await route.strategy.follow_mine_route(snap, entrance, repair_with=bag))
                trip["surface"] = False
            stand = tuple(trip["stand"])
            if home != stand:
                return await route.strategy.follow_mine_route(snap, stand, repair_with=bag)
            route.state.pop("obsidian_water_trip")
        elif bag["bucket"]:
            if not trip["surface"] and home != entrance:
                return await route.strategy.return_to_mine_entrance(snap, bag)
            trip["surface"] = True
            return (await collect_water(route, snap, inv, bag, surface=True)
                    or await scout_surface(route, snap, inv, bag, trip.setdefault("search", {})))
    lava_done = LAVA_BUCKET in done or route.state.get("lava_banked")
    lava = await sources(route, snap, "lava", nearby=opportunistic) if not lava_done or bag["obsidian"] < reserve else []
    if not lava_done and bag["bucket"]:
        if action := await collect_lava(route, snap, lava):
            return action
        if not opportunistic and not bag["water_bucket"]:
            targets = await route.mine_lava_targets(snap, lava)
            if action := await route.approach_mine_lava(snap, inv, bag, targets):
                return action
    if not lava_done and bag["water_bucket"] and bag["obsidian"] >= reserve:
        if source := route.state.get("obsidian_water_source"):
            point = tuple(source)
            if action := await route.interact(snap, point, "air", "water_bucket", "倒回原水源并收回空桶",
                                             "route_pour", expected="bucket", nearby=opportunistic):
                return action
    if bag["obsidian"] >= reserve or not meets_pick_requirement(bag, 4):
        return None
    usable_lava = lava if lava_done else lava[1:]
    keep_lava = None if lava_done or not lava else lava[0]
    first_pour = (not opportunistic and bag["water_bucket"] and usable_lava
                  and not route.state.get("obsidian_poured"))
    if first_pour and (action := await pour_obsidian(route, snap, inv, bag, usable_lava,
                                                    Terrain(route.probe, snap), opportunistic=False, keep_lava=keep_lava)):
        return action
    if action := await mine_obsidian(route, snap, inv, bag, opportunistic=opportunistic):
        return action
    if not usable_lava or first_pour:
        return None
    if not bag["water_bucket"]:
        if bag["bucket"]:
            if action := await collect_water(route, snap, inv, bag, nearby=opportunistic):
                return action
            if lava_done and not opportunistic and route.in_mine(snap):
                if action := await route.strategy.return_to_mine_entrance(snap, bag):
                    route.state["obsidian_water_trip"] = {"stand": list(cell(snap.pos)), "surface": False}
                    return action
        return None

    return await pour_obsidian(route, snap, inv, bag, usable_lava, Terrain(route.probe, snap),
                               opportunistic=opportunistic, keep_lava=keep_lava)


async def observe_crossing(route, snap):
    crossing = route.state.get("crossing")
    if not crossing or snap.scope[2] == crossing["from"]:
        return
    route.state.pop("crossing", None)
    if snap.scope[2] != crossing["to"]:
        return
    dim = snap.scope[2]
    if not route.probe.inside(snap, snap.pos):
        route.state["outside_island"] = True
        return
    route.state.pop("outside_island", None)
    if dim == "end":
        route.state["end_landing"] = list(snap.pos)
        route.state["stage"] = 12
        return
    if crossing["kind"] == "end_exit":
        return
    portals = route.state["portals"]
    portals[dim] = {"pos": list(cell(snap.pos)), "valid": True}
    if crossing["kind"] == "first_return":
        route.state["stage"] = 8
        route.state["overworld_scout"] = list(cell(snap.pos))
    elif crossing["kind"] == "nether_return":
        route.state["nether_returned"] = True
        route.state.pop("overworld_work", None)
    elif crossing["kind"] == "food_return":
        route.state["resume_nether_after_food"] = True
    elif crossing["kind"] == "nether_enter":
        route.state["nether_entered"] = True
        route.state.pop("resume_nether_after_food", None)


async def gravel(route, snap, inv, bag):
    if bag["flint"] or bag["gravel"]:
        route.state.pop("gravel_search", None)
    if bag["flint"]:
        route.state.pop("gravel_work", None)
        return (await route.need(snap, inv, bag, "flint_and_steel")
                or await route.scout(snap, surface=True, inventory=inv, bag=bag))
    if route.strategy.allow_pickup and (action := await route.strategy.pickup(snap, "flint")):
        return action
    dim = snap.scope[2]
    work = route.state.get("gravel_work")
    if work and work["dimension"] == dim:
        point = tuple(work["pos"])
        if abs(point[1] - cell(snap.pos)[1]) <= VERTICAL_RANGE + 1:
            action = await route.dig(snap, bag, point, "gravel", "@gravel_drop", tier=0)
            if action and (action.name == "dig" or (action.route and action.route.get("complete"))):
                return action
        route.state.pop("gravel_work")
    if bag["gravel"]:
        home = cell(snap.pos)
        points = [add(home, dx, dy, dz) for dy in (0, -1, 1) for dx, dz in PLACEMENT_OFFSETS]
        sites = [point for point in points
                 if not return_cell_protected(route.strategy, point) and not route.probe.deferred("dig", point)]
        for nearby in (True, False):
            for point in sites:
                if action := await place(route, snap, point, "gravel", nearby=nearby):
                    if action.name == "place":
                        route.state["gravel_work"] = {"dimension": dim, "pos": list(point)}
                    return action
    else:
        if route.strategy.allow_pickup and (action := await route.strategy.pickup(snap, "gravel")):
            return action

        async def dig_gravel(point, block):
            return await surface_dig(route, snap, point, block, "@gravel_drop")

        search = route.state.setdefault("gravel_search", {})
        if action := await find_surface_block(route, snap, {"gravel"}, GRAVEL_SCAN_RADII, dig_gravel, search=search):
            return action
        if action := await scout_surface(route, snap, inv, bag, search):
            return action
        route.strategy.blocked_reason = "128 格内没有可采的沙砾，附近也没有可安全到达的新探路点"
        return None
    if action := await route.scout(snap, surface=True, inventory=inv, bag=bag):
        return action
    if bag["gravel"]:
        route.strategy.blocked_reason = "背包有沙砾，附近未找到可安全放置再挖的位置"
    return None


async def choose_portal_site(route, snap):
    home = cell(snap.pos)
    for spacing in (2, 3, 4):
        for dx, dz in CARDINAL:
            base = add(home, dx * spacing, 0, dz * spacing)
            if snap.scope[2] == "nether" and not route.probe.inside_dimension(
                    "overworld", (base[0] * 8, base[1], base[2] * 8), 24):
                continue
            axis = "x" if dz else "z"
            frame, inside, corners = portal_layout(base, axis)
            ramp = add(base, -dx, 0, -dz)
            walkup = add(ramp, -dx, 0, -dz)
            brace = site_point(base, axis, -1, 4)
            if any(return_cell_protected(route.strategy, p) for p in (*frame, *corners, brace, ramp)):
                continue
            clearance = [*frame, *inside, *corners, brace, ramp, add(ramp, dy=1), add(ramp, dy=2),
                         walkup, add(walkup, dy=1), add(walkup, dy=2)]
            if not all(route.probe.inside(snap, p, 1) for p in clearance):
                continue
            ground = [add(p, dy=-1) for p in (*frame[:2], *corners, ramp, walkup)]
            points = [*ground, *clearance]
            blocks = dict(zip(points, await asyncio.gather(*(route.probe.block(snap, p) for p in points))))
            if (all(solid_placement_support(blocks[p].get("name")) and not wet_block(blocks[p]) for p in ground)
                    and all(walk_clearance(blocks[p]) for p in clearance)):
                return {"base": list(base), "axis": axis, "ramp": list(ramp)}
    return None


async def place(route, snap, point, item, purpose="route_place", *, nearby=False):
    if route.probe.deferred("place", point):
        return None
    label = "走到可安全放置的位置"
    if purpose == "route_portal_frame":
        if cell(snap.pos)[::2] == point[::2] or not await route.strategy.work_block_reachable(snap, point):
            stands = {add(point, dx, dy, dz) for dx, dz in PLACEMENT_OFFSETS for dy in (-3, -2, -1, 0, 1)}

            async def reachable(state, terrain):
                return await route.strategy.work_block_reachable(
                    snap, point, origin=stand_position(state.point), terrain=terrain)

            return await route.strategy.resource_route(snap, point, stands, label, check=reachable)
    if not await route.probe.place_check(snap, point, any_support=True, item=item):
        return None
    if purpose != "route_portal_frame":
        approach = await route.reach(snap, point, label, nearby=nearby)
        if approach is not True:
            return approach
    return Action("place", {"pos": list(point), "item": item}, "放置 " + item, "place", item,
                  evidence=point, purpose=purpose)


async def build_portal(route, snap, inv, bag):
    dim = snap.scope[2]
    sites = route.state.setdefault("portal_sites", {})
    site = sites.get(dim)
    if site is None:
        site = await choose_portal_site(route, snap)
        if site is None:
            return await route.scout(snap, surface=dim == "overworld", bag=bag)
        sites[dim] = site
    frame, inside, corners = portal_layout(tuple(site["base"]), site["axis"])
    entry = inside[0]
    brace = site_point(tuple(site["base"]), site["axis"], -1, 4)
    ramp = tuple(site.get("ramp", ()))
    points = [*inside, *frame, *corners, brace, *([ramp] if ramp else [])]
    blocks = dict(zip(points, await asyncio.gather(*(route.probe.block(snap, p) for p in points))))
    if blocks[entry].get("name") in PORTAL_TYPES:
        route.state["portals"][dim] = {"pos": list(entry), "valid": True}
        return None
    if any((blocks[p].get("name") in AIR or thin_snow(blocks[p])) and return_cell_protected(route.strategy, p)
           for p in (*frame, *corners, brace, *([ramp] if ramp else []))):
        sites.pop(dim, None)
        return None
    if any(not blocks[p] for p in points):
        return await route.strategy.move_toward(snap, entry, "返回在建传送门", detour=True)
    if any(blocks[p].get("name") not in AIR | {"obsidian"} and not thin_snow(blocks[p]) for p in frame):
        sites.pop(dim, None)
        return None
    snow = [point for point in points if thin_snow(blocks[point])]
    if snow:
        for point in snow:
            if action := await route.dig(snap, bag, point, "snow", "", tier=0, purpose="route_portal_clear_snow"):
                return replace(action, summary="清理传送门位置的薄雪") if action.name == "dig" else action
        return None
    support = next((item for item in BRIDGE_BLOCKS if bag[item]), None)
    if ramp and not solid_ground(blocks[ramp].get("name")):
        if not support:
            return await route.need(snap, inv, bag, "cobblestone")
        if ramp == cell(snap.pos):
            return await route.strategy.move_toward(snap, frame[0], "让出传送门踏步位置")
        return await place(route, snap, ramp, support, "route_portal_frame")
    for point in (*frame[:2], *corners, *frame[2:-2], brace, *frame[-2:]):
        needs_support = point in corners or point == brace
        if (solid_ground(blocks[point].get("name")) and needs_support
                or blocks[point].get("name") == "obsidian"):
            continue
        item = support if needs_support else "obsidian"
        if not item:
            return await route.need(snap, inv, bag, "cobblestone")
        if not bag[item]:
            return None
        return await place(route, snap, point, item, "route_portal_frame")
    return await route.interact(snap, frame[0], "obsidian", "flint_and_steel", "点燃下界传送门", "route_ignite")


async def first_round_trip(route, snap, inv, bag, done, scores):
    dim = snap.scope[2]
    if route.state.get("outside_island"):
        return None
    if dim == "nether":
        if "nether_leads" not in route.state:
            leads = {}
            for advancement, types in ((ANCIENT, {"ancient_debris"}), (FORTRESS, FORTRESS_BLOCKS)):
                if advancement in done or advancement not in scores:
                    continue
                for _, point in await route.hits(snap, types, 6):
                    if await route.strategy.work_block_reachable(snap, point):
                        leads[advancement] = list(point)
                        break
            route.state["nether_leads"] = leads
        return await portal_travel(route, snap, "overworld", "first_return")
    if dim != "overworld":
        return None
    if not route.state["portals"].get(dim, {}).get("valid") and route.in_mine(snap):
        if route.strategy.mine_exit.entrance is not None:
            return await route.strategy.return_to_mine_entrance(snap, bag, direct=True)
        home = cell(snap.pos)
        return await route.strategy.climb_surface(snap, inv, bag, add(home, dy=16), stand_goal=True)
    if not bag["flint_and_steel"]:
        return await gravel(route, snap, inv, bag)
    if not route.state["portals"].get(dim, {}).get("valid"):
        if action := await build_portal(route, snap, inv, bag):
            return action
    if route.state["portals"].get(dim, {}).get("valid"):
        return await portal_travel(route, snap, "nether", "first_enter")
    return None


async def portal_travel(route, snap, destination, kind, *, point=None, names=PORTAL_TYPES):
    dim = snap.scope[2]
    if point is None:
        record = route.state["portals"].get(dim) or {}
        if not record.get("valid"):
            return None
        point = tuple(record["pos"])
    home = cell(snap.pos)
    hits = await route.hits(snap, names, 10)
    current_block = await route.probe.block(snap, home)
    nether_portal = names == PORTAL_TYPES
    now = time.time()
    if current_block.get("name") in names:
        # Step out of the arrival portal before starting a return crossing.
        crossing = route.state.get("crossing")
        if crossing and crossing["kind"] == kind:
            route.strategy.blocked_reason = "等待传送门切换维度"
            if now - crossing["at"] < PORTAL_CROSSING_TIMEOUT:
                return None
            route.state.pop("crossing", None)
        action = await leave_portal(route, snap, "离开落点传送门，准备回程", allow_low_floor=nether_portal)
        if action and nether_portal:
            route.state["portal_exiting"] = dim
        return action
    if nether_portal:
        if route.state.pop("portal_exiting", None) == dim:
            route.state["portal_clear_after"] = now + 2
        if now < route.state.get("portal_clear_after", 0):
            route.strategy.blocked_reason = "离开传送门，等待冷却"
            return None
        route.state.pop("portal_clear_after", None)
    targets = [p for _, p in hits if math.dist(p, point) <= 4]
    if not targets:
        block = await route.probe.block(snap, point, renewed=True)
        if block.get("name") in names:
            targets = [point]
        else:
            return await route.strategy.move_toward(snap, point, "返回已记录的传送门", detour=True)
    for portal in targets:
        jump = names == {"end_portal"} and (
            abs(home[0] - portal[0]) + abs(home[2] - portal[2]) == 2)
        if not await portal_step_safe(route, snap, portal, names, jump=jump):
            continue
        dx, dz = portal[0] + .5 - snap.pos[0], portal[2] + .5 - snap.pos[2]
        distance = math.hypot(dx, dz)
        if nether_portal:
            # The vertical portal is a thin plane. Aim for its center and release before crossing it.
            duration = max(100, round(distance * 1000 / 4.3))
        else:
            dx, dz = portal[0] - home[0], portal[2] - home[2]
            duration = round(160 + 115 * distance)
        yaw = math.atan2(-dx, -dz)
        route.state["crossing"] = {"from": dim, "to": destination, "kind": kind,
                                  "pos": list(portal), "at": time.time()}
        if dim in {"overworld", "nether"} and nether_portal:
            route.state["portals"][dim] = {"pos": list(portal), "valid": True}
        args = {"forward": True, "yaw": yaw, "ms": duration, "wait": True}
        if jump:
            args.update(jump=True, ms=470)
        return Action("control", args,
                      "穿过已确认的传送门", "route_crossing", destination,
                      block=(await route.probe.block(snap, portal)).get("name", ""), evidence=portal)
    stands = set()
    steps = (1, 2) if names == {"end_portal"} else (1,)
    for portal in targets:
        for distance in steps:
            for dx, dz in CARDINAL:
                for dy in (0, 1):
                    stand = add(portal, dx * distance, dy, dz * distance)
                    if stand not in stands and stand != home and await portal_step_safe(
                            route, snap, portal, names, jump=distance == 2, stand=stand):
                        if (await route.probe.floor_check(snap, stand)).safe:
                            stands.add(stand)
    return await route.strategy.resource_route(snap, point, stands, "靠近传送门入口",
                                               partial=True, uphill=True)


def low_floor_landing(pos, stand, floor):
    height = LOW_FLOOR_HEIGHTS.get(floor)
    return (pos is not None and height is not None and cell(pos)[::2] == stand[::2]
            and abs(pos[1] - (stand[1] - 1 + height)) <= 0.06)


async def portal_exit_floor(route, snap, stand, *, renewed=False):
    home = cell(snap.pos)
    distance = abs(home[0] - stand[0]) + abs(home[2] - stand[2])
    if (distance != 1 or home[1] != stand[1] or not snap.status.get("on_ground")
            or not route.probe.inside(snap, stand, 1)):
        return None
    origin, floor, feet, head = await asyncio.gather(*(route.probe.block(snap, p, renewed=renewed)
        for p in (home, add(stand, dy=-1), stand, add(stand, dy=1))))
    name = floor.get("name")
    if (origin.get("name") in PORTAL_TYPES and name in LOW_FLOOR_HEIGHTS
            and not wet_block(floor) and dry_air(feet) and dry_air(head)):
        return name
    return None


async def leave_portal(route, snap, label, *, allow_low_floor=True):
    home = cell(snap.pos)
    for dx, dz in CARDINAL:
        for dy in (0, -1):
            stand = add(home, dx, dy, dz)
            if (await route.probe.floor_check(snap, stand)).safe:
                if action := await route.strategy.move_toward(snap, stand, label):
                    return action
        if not allow_low_floor:
            continue
        stand = add(home, dx, 0, dz)
        if not route.probe.deferred("control", stand) and (floor := await portal_exit_floor(route, snap, stand)):
            x, _, z = stand_position(stand)
            off_x, off_z = x - snap.pos[0], z - snap.pos[2]
            duration = max(100, round(math.hypot(off_x, off_z) * 1000 / 4.3))
            return Action("control", {"forward": True, "yaw": math.atan2(-off_x, -off_z),
                                     "ms": duration, "wait": True}, label, "route_portal_exit",
                          block=floor, evidence=stand)
    route.strategy.blocked_reason = "传送门内未找到可安全离开的落脚点"
    return None


async def portal_step_safe(route, snap, point, names, *, jump=False, renewed=False, stand=None):
    home = stand if stand is not None else cell(snap.pos)
    distance = abs(home[0] - point[0]) + abs(home[2] - point[2])
    if stand is None and names <= PORTAL_TYPES and distance == 1 and home[1] == point[1] - 1:
        floor = await route.probe.block(snap, home, renewed=renewed)
        nominal = add(home, dy=1)
        if low_floor_landing(snap.pos, nominal, floor.get("name")):
            home = nominal
    if (distance != (2 if jump else 1)
            or home[1] - point[1] not in (0, 1)
            or not route.probe.inside(snap, point, 1)
            or (stand is None and not snap.status.get("on_ground"))):
        return False
    actual, head, ground = await asyncio.gather(*(route.probe.block(snap, p, renewed=renewed)
                                                for p in (point, add(point, dy=1), add(point, dy=-1))))
    if not (actual.get("name") in names and (dry_air(head) or head.get("name") in names)
            and (actual.get("name") == "end_portal" or solid_ground(ground.get("name")))):
        return False
    if not jump:
        return True
    if names != {"end_portal"} or (home[0] != point[0] and home[2] != point[2]):
        return False
    middle = (home[0] + point[0]) // 2, point[1], (home[2] + point[2]) // 2
    points = (middle, add(middle, dy=1), add(middle, dy=2), add(point, dy=2), add(home, dy=2))
    blocks = await asyncio.gather(*(route.probe.block(snap, p, renewed=renewed) for p in points))
    return blocks[0].get("name") in {"end_portal_frame", "bedrock"} and all(map(dry_air, blocks[1:]))


async def dismantle(route, snap, inv, bag):
    record = route.state["portals"].get("nether") or {}
    home = cell(snap.pos)
    if (await route.probe.block(snap, home, renewed=True)).get("name") in PORTAL_TYPES:
        return await leave_portal(route, snap, "先离开下界门再拆框")
    saved = route.state.get("salvage")
    if not saved:
        hits = await route.hits(snap, PORTAL_TYPES, 12)
        known = tuple(record.get("pos", ()))
        local = {p for _, p in hits if not known or math.dist(known, p) <= 5}
        for point in sorted(local):
            for axis in ("x", "z"):
                frame, inside, corners = portal_layout(add(point, dy=-1), axis)
                if not set(inside) <= local:
                    continue
                base = add(point, dy=-1)
                corners += [site_point(base, axis, side, 4) for side in (-1, 2)]
                blocks = await asyncio.gather(*(route.probe.block(snap, p) for p in (*frame, *corners)))
                if all(b.get("name") == "obsidian" for b in blocks[:len(frame)]):
                    saved = [list(p) for p, b in zip((*frame, *corners), blocks) if b.get("name") == "obsidian"]
                    route.state["salvage"] = saved
                    break
            if saved:
                break
    if saved:
        points = list(map(tuple, saved))
        blocks = await asyncio.gather(*(route.probe.block(snap, p, renewed=True) for p in points))
        if any(not block for block in blocks):
            return None
        remaining = [p for p, block in zip(points, blocks) if block.get("name") == "obsidian"]
        if len(remaining) < len(points):
            route.invalidate_nether_portal()
        for point in remaining:
            if point == add(cell(snap.pos), dy=-1):
                continue
            if action := await route.dig(snap, bag, point, "obsidian", "obsidian",
                                        purpose="route_dismantle"):
                return action
        if bag["obsidian"] < PORTAL_OBSIDIAN:
            return await route.strategy.pickup(snap, "obsidian")
        route.state["salvaged"] = True
        route.state["portals"]["nether"] = {**record, "valid": False}
        route.state.get("portal_sites", {}).pop("nether", None)
    return None
