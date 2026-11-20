import math
from collections.abc import Mapping

from .world import position

NEUTRAL = {"enderman", "piglin", "zombified_piglin"}
URGENT_DISTANCE = {"creeper": 6.0, "warden": 12.0, "wither": 12.0}
GROUP_MINIMUM = 0.55
GROUP_WEIGHT = 0.20
GROUP_LIMIT = 2


def urgent_hostile(snap):
    status = snap.status
    nearest = status.get("nearest_hostile")
    nearest_id = nearest.get("id") if isinstance(nearest, Mapping) else None
    entities = {mob["id"]: mob for mob in snap.hostiles if type(mob.get("id")) is int}
    if type(nearest_id) is int:
        entities[nearest_id] = {**entities.get(nearest_id, {}), **nearest}
    health = status.get("health")
    low_health = type(health) in (int, float) and health <= 10
    melee_distance = 6.0 if low_health else 3.5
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
        reach = URGENT_DISTANCE.get(name, melee_distance)
        pressure = 1.0 + (reach - dist) / 2.0
        if pressure >= GROUP_MINIMUM:
            ranked.append((pressure, -dist, ident, mob))
    if not ranked:
        return None
    ranked.sort(reverse=True)
    score, _, _, strongest = ranked[0]
    # 至多两只接近各自危险距离的生物提供加成。远处生物无论有多少都不计入。
    score += GROUP_WEIGHT * sum(min(1.0, row[0]) for row in ranked[1:1 + GROUP_LIMIT])
    return strongest if score >= 1.0 else None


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
