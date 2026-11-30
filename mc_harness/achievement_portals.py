import asyncio
import math
import time

from .actions import Action
from .achievement_rules import ANCIENT, FORTRESS, FORTRESS_BLOCKS, LAVA_BUCKET, PORTAL_TYPES, add
from .inventory import BRIDGE_BLOCKS
from .navigation import dry_air
from .probe import AIR, CARDINAL, solid_ground, wet_block
from .world import cell


def site_point(base, axis, side, height):
    return add(base, side if axis == "x" else 0, height, side if axis == "z" else 0)


def portal_layout(base, axis):
    # Base is the first of the two bottom obsidian blocks.
    frame = [(0, 0), (1, 0), *((side, y) for y in (1, 2, 3) for side in (-1, 2)), (0, 4), (1, 4)]
    inside = [(side, y) for y in (1, 2, 3) for side in (0, 1)]
    return ([site_point(base, axis, *offset) for offset in frame],
            [site_point(base, axis, *offset) for offset in inside],
            [site_point(base, axis, side, 0) for side in (-1, 2)])


async def sources(route, snap, name, *, nearby=False):
    return [point for _, point in await route.hits(
        snap, {name}, 5 if nearby else 32, properties={"level": 0})]


async def liquids(route, snap, inv, bag, done, *, opportunistic, reserve=12):
    if bag["lava_bucket"]:
        route.state["lava_banked"] = True
        point = route.state.get("lava_source")
        if point and (action := await route.interact(
                snap, tuple(point), "air", "lava_bucket", "倒回原位并收回空桶", "gain", expected="bucket")):
            return action
        if point:
            block = await route.probe.block(snap, tuple(point), renewed=True)
            if block.get("name") in AIR:
                return None
        route.strategy.blocked_reason = "等待确认岩浆桶原位可安全倒回"
        return None
    pending = route.state.get("water_placement")
    if pending and (bag["bucket"] or bag["water_bucket"]):
        point = tuple(pending)
        block = await route.probe.block(snap, point, renewed=True)
        if block.get("name") == "water" and bag["bucket"]:
            poured_at = route.state.setdefault("water_poured_at", time.time())
            if time.time() - poured_at < 2:
                return None
            return await route.interact(snap, point, "water", "bucket", "收回造黑曜石的水源",
                                       "gain", expected="water_bucket")
        if (not bag["water_bucket"] or block.get("name") not in AIR
                or route.state.get("water_poured_at")):
            route.state.pop("water_placement", None)
            route.state.pop("water_poured_at", None)
        elif action := await route.interact(snap, point, "air", "water_bucket", "让水流接触岩浆源",
                                           "gain", expected="bucket"):
            return action
    lava_done = LAVA_BUCKET in done or route.state.get("lava_banked")
    lava = await sources(route, snap, "lava", nearby=opportunistic) if not lava_done or bag["obsidian"] < reserve else []
    if not lava_done and bag["bucket"]:
        for point in lava:
            if action := await route.interact(snap, point, "lava", "bucket", "装取一桶岩浆",
                                             "gain", expected="lava_bucket", nearby=opportunistic):
                route.state["lava_source"] = list(point)
                return action
    if not bag["diamond_pickaxe"] or bag["obsidian"] >= reserve:
        return None
    if route.strategy.allow_pickup and (action := await route.strategy.pickup(snap, "obsidian")):
        if not opportunistic or (action.destination and math.dist(snap.pos, action.destination) <= 5):
            return action
    for _, point in await route.hits(snap, {"obsidian"}, 5 if opportunistic else 24):
        if action := await route.dig(snap, inv, bag, point, "obsidian", "obsidian", nearby=opportunistic):
            return action
    usable_lava = lava if lava_done else lava[1:]
    if not usable_lava:
        return None
    if not bag["water_bucket"]:
        if bag["bucket"]:
            for point in await sources(route, snap, "water", nearby=opportunistic):
                if action := await route.interact(snap, point, "water", "bucket", "装取造黑曜石的水",
                                                 "gain", expected="water_bucket", nearby=opportunistic):
                    return action
        return None
    for source in usable_lava[:12]:
        for dx, dz, dy in ((dx, dz, dy) for dy in (0, 1) for dx, dz in CARDINAL):
            point = add(source, dx, dy, dz)
            block, below = await asyncio.gather(route.probe.block(snap, point),
                                                 route.probe.block(snap, add(point, dy=-1)))
            if block.get("name") not in AIR or not solid_ground(below.get("name")):
                continue
            home = cell(snap.pos)
            if home in {point, add(point, dy=1)} or route.probe.deferred("interact", point):
                continue
            if not lava_done:
                kept = lava[0]
                if abs(kept[0] - point[0]) + abs(kept[2] - point[2]) <= 8 and kept[1] <= point[1]:
                    continue
            if action := await route.interact(snap, point, "air", "water_bucket", "让水流接触岩浆源",
                                             "gain", expected="bucket", nearby=opportunistic):
                route.state["water_placement"] = list(point)
                return action
    return None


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


async def gravel(route, snap, inv, bag):
    if bag["flint"]:
        return await route.need(snap, inv, bag, "flint_and_steel")
    if route.strategy.allow_pickup and (action := await route.strategy.pickup(snap, "flint")):
        return action
    for _, point in await route.hits(snap, {"gravel"}, 24):
        if action := await route.dig(snap, inv, bag, point, "gravel", "", tier=0):
            return action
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
            required_air = [*frame, *inside, *corners, brace, ramp, add(ramp, dy=1), add(ramp, dy=2),
                            walkup, add(walkup, dy=1), add(walkup, dy=2)]
            if not all(route.probe.inside(snap, p, 1) for p in required_air):
                continue
            ground = [add(p, dy=-1) for p in (*frame[:2], *corners, ramp, walkup)]
            points = [*ground, *required_air]
            blocks = dict(zip(points, await asyncio.gather(*(route.probe.block(snap, p) for p in points))))
            if (all(solid_ground(blocks[p].get("name")) and not wet_block(blocks[p]) for p in ground)
                    and all(dry_air(blocks[p]) for p in required_air)):
                return {"base": list(base), "axis": axis, "ramp": list(ramp)}
    return None


async def place(route, snap, point, item, purpose="route_place"):
    if route.probe.deferred("place", point):
        return None
    approach = await route.reach(snap, point, "走到可安全放置的位置")
    if approach is not True:
        return approach
    if not await route.probe.place_check(snap, point, any_support=True):
        return None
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
    if any(not blocks[p] for p in points):
        return await route.strategy.move_toward(snap, entry, "返回在建传送门", detour=True)
    if any(blocks[p].get("name") not in AIR | {"obsidian"} for p in frame):
        sites.pop(dim, None)
        return None
    support = next((item for item in BRIDGE_BLOCKS if bag[item]), None)
    if ramp and not solid_ground(blocks[ramp].get("name")):
        if not support:
            return await route.need(snap, inv, bag, "cobblestone")
        if ramp == cell(snap.pos):
            return await route.strategy.move_toward(snap, frame[0], "让出传送门踏步位置")
        return await place(route, snap, ramp, support, "route_portal_frame")
    for point in (*frame[:2], *corners, *frame[2:-2], brace, *frame[-2:]):
        is_corner = point in corners
        if (solid_ground(blocks[point].get("name")) and (is_corner or point == brace)
                or blocks[point].get("name") == "obsidian"):
            continue
        item = "obsidian"
        if point == brace or (is_corner and bag["obsidian"] < 12 - sum(
                blocks[p].get("name") == "obsidian" for p in (*frame, *corners))):
            item = support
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
    if not bag["flint_and_steel"]:
        return await gravel(route, snap, inv, bag) or await route.scout(snap, surface=True, bag=bag)
    if not route.state["portals"].get(dim, {}).get("valid"):
        if route.strategy.mine_exit.entrance and cell(snap.pos) in route.strategy.passage_rooms:
            return await route.strategy.return_to_mine_entrance(snap, bag)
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
    if current_block.get("name") in names:
        # Step out of the arrival portal before starting a return crossing.
        crossing = route.state.get("crossing")
        if crossing and crossing["kind"] == kind:
            route.strategy.blocked_reason = "等待传送门切换维度"
            if time.time() - crossing["at"] < 18:
                return None
            route.state.pop("crossing", None)
        for dx, dz in CARDINAL:
            for dy in (0, -1):
                stand = add(home, dx, dy, dz)
                if (await route.probe.floor_check(snap, stand)).safe:
                    if action := await route.strategy.move_toward(snap, stand, "离开落点传送门，准备回程"):
                        return action
        return None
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
        dx, _, dz = (b - a for a, b in zip(home, portal))
        yaw = math.atan2(-dx, -dz)
        distance = math.hypot(snap.pos[0] - portal[0] - .5, snap.pos[2] - portal[2] - .5)
        route.state["crossing"] = {"from": dim, "to": destination, "kind": kind,
                                  "pos": list(portal), "at": time.time()}
        if dim in {"overworld", "nether"} and names == PORTAL_TYPES:
            route.state["portals"][dim] = {"pos": list(portal), "valid": True}
        args = {"forward": True, "yaw": yaw, "ms": round(160 + 115 * distance), "wait": True}
        if jump:
            args.update(jump=True, ms=470)
        return Action("control", args,
                      "穿过已确认的传送门", "route_crossing", destination,
                      block=(await route.probe.block(snap, portal)).get("name", ""), evidence=portal)
    for portal in targets:
        for dx, dz in CARDINAL:
            for dy in (0, 1):
                stand = add(portal, dx, dy, dz)
                if (stand != home and route.probe.inside(snap, stand, 1)
                        and (await route.probe.floor_check(snap, stand)).safe):
                    if action := await route.strategy.move_toward(snap, stand, "靠近传送门入口", detour=True):
                        return action
    return None


async def portal_step_safe(route, snap, point, names, *, jump=False, renewed=False):
    home = cell(snap.pos)
    distance = abs(home[0] - point[0]) + abs(home[2] - point[2])
    if (distance != (2 if jump else 1)
            or home[1] - point[1] not in (0, 1)
            or not route.probe.inside(snap, point, 1) or not snap.status.get("on_ground")):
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
        for dx, dz in CARDINAL:
            for dy in (0, -1):
                stand = add(home, dx, dy, dz)
                if (await route.probe.floor_check(snap, stand)).safe:
                    if action := await route.strategy.move_toward(snap, stand, "先离开下界门再拆框"):
                        return action
        return None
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
            route.state["portals"]["nether"] = {**record, "valid": False}
        for point in remaining:
            if point == add(cell(snap.pos), dy=-1):
                continue
            if action := await route.dig(snap, inv, bag, point, "obsidian", "obsidian",
                                        purpose="route_dismantle"):
                return action
        if bag["obsidian"] < 10:
            return await route.strategy.pickup(snap, "obsidian")
        route.state["salvaged"] = True
        route.state["portals"]["nether"] = {**record, "valid": False}
        route.state.get("portal_sites", {}).pop("nether", None)
    return None
