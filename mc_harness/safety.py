import math
from collections.abc import Mapping

from .world import position, stand_position

NEUTRAL = {"enderman", "piglin", "zombified_piglin"}
URGENT_DISTANCE = {"creeper": 6.0, "warden": 12.0, "wither": 12.0}
GROUP_MINIMUM = 0.55
GROUP_WEIGHT = 0.20
GROUP_LIMIT = 2


def threat_reach(snap, name):
    health = snap.status.get("health")
    low_health = type(health) in (int, float) and health <= 10
    return URGENT_DISTANCE.get(name, 6.0 if low_health else 3.5)


def nearby_threats(snap):
    status = snap.status
    nearest = status.get("nearest_hostile")
    nearest_id = nearest.get("id") if isinstance(nearest, Mapping) else None
    entities = {mob["id"]: mob for mob in snap.hostiles if type(mob.get("id")) is int}
    if type(nearest_id) is int:
        entities[nearest_id] = {**entities.get(nearest_id, {}), **nearest}
    home = snap.pos
    ranked = []
    for ident, mob in entities.items():
        name = mob.get("name")
        if name in NEUTRAL or name == "ender_dragon":
            continue
        dist = mob.get("dist")
        coord = position(mob.get("pos"))
        if home and coord and ident != nearest_id:
            dist = math.dist(home, coord)
        if type(dist) not in (int, float) or not math.isfinite(dist) or dist < 0:
            continue
        reach = threat_reach(snap, name)
        pressure = 1.0 + (reach - dist) / 2.0
        if pressure >= GROUP_MINIMUM:
            ranked.append((pressure, -dist, ident, mob))
    return sorted(ranked, key=lambda row: row[:3], reverse=True)


def urgent_hostile(snap):
    ranked = nearby_threats(snap)
    if not ranked:
        return None
    score, _, _, strongest = ranked[0]
    # 至多两只接近各自危险距离的生物提供加成。远处生物无论有多少都不计入。
    score += GROUP_WEIGHT * sum(min(1.0, row[0]) for row in ranked[1:1 + GROUP_LIMIT])
    return strongest if score >= 1.0 else None


def crowded_mining_area(snap, point):
    seen = set()
    for mob in getattr(snap, "hostiles", ()):
        name = mob.get("name")
        coord = position(mob.get("pos"))
        ident = mob.get("id")
        if name in NEUTRAL or name == "ender_dragon" or not coord or ident is None:
            continue
        distance = math.dist(point, coord)
        if name in URGENT_DISTANCE and distance <= URGENT_DISTANCE[name]:
            return True
        if distance <= 5:
            seen.add(ident)
            if len(seen) >= 2:
                return True
    return False


def unsafe_destination(snap, point):
    target = stand_position(point)
    if crowded_mining_area(snap, target):
        return True
    if not snap.pos:
        return True
    for mob in snap.hostiles:
        name = mob.get("name")
        coord = position(mob.get("pos"))
        if name in NEUTRAL or name == "ender_dragon" or not coord:
            continue
        distance = math.dist(target, coord)
        if distance <= threat_reach(snap, name) + 1 and math.dist(snap.pos, coord) - distance >= 0.3:
            return True
    return False


def danger(snap, probe):
    status = snap.status
    if status.get("in_lava") or status.get("on_fire"):
        return "岩浆或着火"
    if status.get("submerged") and status.get("oxygen", 20) <= 8:
        return "缺氧"
    if snap.pos and not probe.inside(snap, snap.pos, 1):
        return "接近活动边界"
    if urgent_hostile(snap):
        return "附近有敌对生物"
    return None
