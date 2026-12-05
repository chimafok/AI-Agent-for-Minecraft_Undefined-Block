import asyncio
import math
import time
from itertools import product
from .actions import Action
from .world import cell, stand_cell
from .achievement_rules import CITY_BLOCKS, ELYTRA, END_CITY, ENTER_END, STRONGHOLD, add
from .achievement_portals import portal_travel


def bearing_vector(degrees):
    angle = math.radians(degrees)
    return -math.sin(angle), math.cos(angle)


def locate_eyes(first, second):
    x, _, z = first["origin"]
    xx, _, zz = second["origin"]
    a, b = bearing_vector(first["bearing"])
    c, d = bearing_vector(second["bearing"])
    cross = a * d - b * c
    if abs(cross) < 0.05:
        return None
    t = ((xx - x) * d - (zz - z) * c) / cross
    u = ((xx - x) * b - (zz - z) * a) / cross
    return (round(x + a * t), round(z + b * t)) if 0 <= t <= 1024 and 0 <= u <= 1024 else None


def room_rings(hits):
    points = set(hits)
    rings = (
        frozenset(add(center, dx, 0, dz)
                  for dx, dz in product(range(-2, 3), repeat=2)
                  if sorted((abs(dx), abs(dz))) in ([0, 2], [1, 2]))
        for x, y, z in points
        for center in (add((x, y, z), -dx, 0, -dz)
                       for dx, dz in product(range(-2, 3), repeat=2)
                       if sorted((abs(dx), abs(dz))) in ([0, 2], [1, 2]))
    )
    return next((sorted(ring) for ring in rings if ring <= points), ())


async def prepare_eyes(route, snap, inv, bag):
    missing = 14 - bag["ender_eye"]
    if missing <= 0:
        return None
    if bag["blaze_powder"] < missing:
        need = min(missing, bag["blaze_powder"] + 2 * bag["blaze_rod"])
        if need > bag["blaze_powder"]:
            return await route.need(snap, inv, bag, "blaze_powder", need)
    if count := min(missing, bag["blaze_powder"], bag["ender_pearl"]):
        return await route.need(snap, inv, bag, "ender_eye", bag["ender_eye"] + count)
    if bag["blaze_powder"]:
        if action := await route.strategy.pickup(snap, "ender_pearl"):
            return action
        route.mob = "enderman"
    return None


async def stronghold(route, snap, inv, bag, done, scores):
    state = route.state
    eyes = state["eyes"]
    if not state.get("eyes_ready"):
        if bag["ender_eye"] < 14:
            return await prepare_eyes(route, snap, inv, bag)
        state["eyes_ready"] = True
    if time.time() - state.setdefault("stronghold_started", time.time()) > 1200:
        state["stage"] = 13
        return None
    if (route.strategy.mine_exit.entrance and stand_cell(snap) in route.strategy.passage_rooms
            and not state.get("last_frame_scan")):
        return await route.strategy.return_to_mine_entrance(snap, bag)
    surveyed = state.get("last_frame_scan")
    hits = []
    if ("end_frame" in state or surveyed is None
            or math.dist(snap.pos[::2], surveyed[::2]) >= 32):
        hits = await route.hits(snap, {"end_portal_frame"}, 128, limit=12)
        state["last_frame_scan"] = list(snap.pos)
    if hits:
        state["end_frame"] = list(hits[0][1])
    if "end_frame" in state:
        point = tuple(state["end_frame"])
        if route.state["stage"] == 10:
            if not await route.strategy.work_block_reachable(snap, point):
                return (await route.strategy.move_toward(snap, point, "走向末地门房间", detour=True, work_block=True)
                        or await route.strategy.plan_mining_approach(snap, inv, bag, [point]))
            state["stronghold_entry"] = list(stand_cell(snap))
            if STRONGHOLD in scores and STRONGHOLD not in done:
                # A reachable frame can still be outside the structure boundary.
                if action := await route.strategy.move_toward(snap, point, "实际进入要塞", detour=True):
                    return action
                return None
            state["stage"] = 11
        if ENTER_END not in scores or not route.probe.dimension_allowed("end"):
            state["stage"] = 13
            return None
        active = await route.hits(snap, {"end_portal"}, 10)
        if active:
            return await portal_travel(route, snap, "end", "end_enter", point=active[0][1], names={"end_portal"})
        ring = room_rings(p for _, p in hits)
        if not ring:
            return await route.strategy.move_toward(snap, point, "靠近门框以核对完整门环", detour=True)
        readings = await asyncio.gather(*(route.probe.block(snap, p, renewed=True) for p in ring))
        if any(b.get("name") != "end_portal_frame" or type((b.get("properties") or {}).get("eye")) is not bool
               for b in readings):
            return None
        empty = [p for p, b in zip(ring, readings) if not b["properties"]["eye"]]
        state["end_frames"] = [list(p) for p in ring]
        state["end_empty_frames"] = len(empty)
        if bag["ender_eye"] < len(empty):
            return await prepare_eyes(route, snap, inv, bag)
        for frame in sorted(empty, key=lambda p: math.dist(p, snap.pos)):
            if action := await route.interact(snap, frame, "end_portal_frame", "ender_eye", "填入空门框",
                                             "route_fill_eye"):
                return action
        return None
    origin = eyes[0]["origin"] if eyes else snap.pos
    direction = bearing_vector(eyes[0]["bearing"]) if eyes and eyes[0]["bearing"] is not None else None
    distance = math.dist(snap.pos[::2], origin[::2])
    throw = not eyes or (len(eyes) == 1 and distance >= 48
                         and (direction is None or abs(
                             (snap.pos[0] - origin[0]) * direction[1] -
                             (snap.pos[2] - origin[2]) * direction[0]) >= 20))
    if throw and bag["ender_eye"] > 12 and snap.status.get("on_ground") and not snap.status.get("in_water"):
        if route.strategy.mine_exit.entrance and stand_cell(snap) in route.strategy.passage_rooms:
            return await route.strategy.return_to_mine_entrance(snap, bag)
        return Action("use_item", {"item": "ender_eye"}, "投掷末影之眼并记录方位", "route_eye", "ender_eye")
    valid = [eye for eye in eyes if eye["bearing"] is not None]
    target = locate_eyes(*valid) if len(valid) == 2 else None
    if target is None and valid:
        x, _, z = valid[-1]["origin"]
        dx, dz = bearing_vector(valid[-1]["bearing"])
        if len(eyes) == 1 and distance >= 64:
            target = round(x + 68 * dx - 30 * dz), round(z + 68 * dz + 30 * dx)
        else:
            target = round(x + 64 * dx), round(z + 64 * dz)
    return await route.scout(snap, target, surface=True, bag=bag)


def gateway_pending(state):
    pending = state.get("gateway_throw")
    return pending and time.time() - pending.get("at", 0) < 5


async def gateway(route, snap, bag, *, returning=False):
    if gateway_pending(route.state):
        return None
    if not bag["ender_pearl"]:
        route.mob = "enderman"
        return await route.strategy.pickup(snap, "ender_pearl")
    home = snap.pos
    known = route.state.get("end_return" if returning else "end_gateway")
    hits = await route.hits(snap, {"end_gateway"}, 96)
    if known:
        hits.sort(key=lambda hit: math.dist(hit[1], known))
    for _, point in hits:
        if math.dist(home, point) <= 5 and await route.strategy.work_block_reachable(snap, point):
            route.state["gateway_throw"] = {
                "origin": list(home), "point": list(point), "returning": returning, "at": time.time(),
            }
            return Action("use_item", {"item": "ender_pearl", "target": {"pos": [p + .5 for p in point]}},
                          "用末影珍珠穿过折跃门", "route_pearl", "ender_pearl", evidence=point)
        if action := await route.strategy.move_toward(snap, point, "靠近末地折跃门", detour=True, work_block=True):
            return action
    if known:
        return await route.strategy.move_toward(snap, tuple(cell(known)), "返回已记录的折跃门", detour=True)
    return None


async def observe_gateway(route, snap):
    state = route.state
    last_throw = state.get("gateway_throw")
    if last_throw and math.dist(snap.pos, last_throw["origin"]) > 64:
        if last_throw["returning"]:
            state["end_returned_main"] = True
        else:
            state["end_gateway"] = last_throw["point"]
            state["end_outer_landing"] = list(snap.pos)
            nearby = await route.hits(snap, {"end_gateway"}, 16)
            state["end_return"] = list(nearby[0][1]) if nearby else list(snap.pos)
        state.pop("gateway_throw", None)


async def explore_end(route, snap, inv, bag, done):
    state = route.state
    if time.time() - state.setdefault("end_started", time.time()) > 1500:
        return None
    if not state.get("end_outer_landing"):
        return await gateway(route, snap, bag) or await route.scout(snap)
    if ELYTRA not in done:
        if action := await route.strategy.pickup(snap, "elytra"):
            return action
        for entity, point in await route.entities(snap, {"item_frame", "glow_item_frame"}, 20):
            # The v1.3.21 entity summary does not expose frame contents.
            # Only act on a frame on a confirmed End ship.
            around = await route.hits(snap, {"brewing_stand", "purple_shulker_box", "purpur_block"}, 12)
            if not any(name == "brewing_stand" and math.dist(p, point) < 10 for name, p in around):
                continue
            if math.dist(snap.pos, point) <= 3 and not route.probe.deferred("attack", entity["id"]):
                return Action("attack", {"entity_id": entity["id"], "max_hits": 1, "chase": False,
                                         "feedback": True}, "取下末地船展示框中的物品", "route_frame",
                              "elytra", evidence=cell(point), target_entity=entity["id"], purpose="route_item_frame")
            if action := await route.strategy.move_toward(snap, cell(point), "走近末地船战利品", detour=True):
                return action
        if END_CITY in done:
            for _, point in await route.hits(snap, {"brewing_stand"}, 48):
                if action := await route.strategy.move_toward(snap, point, "靠近末地船已观察到的酿造台",
                                                               detour=True, work_block=True):
                    return action
    if END_CITY in done and ELYTRA in done:
        return None
    if END_CITY not in done:
        for _, point in await route.hits(snap, CITY_BLOCKS, 96):
            if action := await route.strategy.move_toward(snap, point, "沿安全路线前往末地城", detour=True):
                return action
    return await route.scout(snap)
