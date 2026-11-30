import math
from collections.abc import Mapping

from .world import ARCHERS, position, stand_position

NEUTRAL = {"enderman", "piglin", "zombified_piglin"}
URGENT_DISTANCE = {"creeper": 6.0, "warden": 12.0, "wither": 12.0}
NIGHT_APPROACH_RANGE = {"creeper": (9.0, 2), "spider": (6.5, 2), "skeleton": (8.0, 6)}
ARCHER_RANGE = 14
INCOMING_ARROW = "检测到来箭"
RANGED_DANGER = "正在遭受远程射击"
ARCHER_EXPOSURE = "进入射手视线"
RANGED_REASONS = {RANGED_DANGER, ARCHER_EXPOSURE}
HOSTILE_REASONS = RANGED_REASONS | {"附近有敌对生物", "受伤"}
GROUP_MINIMUM = 0.55
GROUP_WEIGHT = 0.20
GROUP_LIMIT = 2


def threat_reach(snap, name, coord=None):
    health = snap.status.get("health")
    low_health = type(health) in (int, float) and health <= 10
    reach = URGENT_DISTANCE.get(name, 6.0 if low_health else 3.5)
    night_range = NIGHT_APPROACH_RANGE.get(name)
    if night_range and coord and snap.pos and snap.status.get("is_day") is False:
        distance, height = night_range
        if abs(coord[1] - snap.pos[1]) <= height:
            reach = max(reach, distance)
    return reach


def nearby_threats(snap, *, screened=(), pursuing=()):
    status = snap.status
    nearest = status.get("nearest_hostile")
    nearest_id = nearest.get("id") if isinstance(nearest, Mapping) else None
    entities = {mob["id"]: mob for mob in snap.hostiles if type(mob.get("id")) is int}
    if type(nearest_id) is int:
        entities[nearest_id] = {**entities.get(nearest_id, {}), **nearest}
    home = snap.pos
    ranked = []
    for ident, mob in entities.items():
        if ident in screened:
            continue
        name = mob.get("name")
        if name in NEUTRAL or name == "ender_dragon":
            continue
        dist = mob.get("dist")
        coord = position(mob.get("pos"))
        if home and coord and ident != nearest_id:
            dist = math.dist(home, coord)
        if type(dist) not in (int, float) or not math.isfinite(dist) or dist < 0:
            continue
        reach = threat_reach(snap, name, coord)
        pressure = 1.0 + (reach - dist) / 2.0
        if (pressure >= GROUP_MINIMUM or
                (ident in pursuing and dist < 10 and coord and home and abs(coord[1] - home[1]) <= 3)):
            ranked.append((pressure, -dist, ident, mob))
    return sorted(ranked, key=lambda row: row[:3], reverse=True)


def urgent_hostile(snap, *, screened=()):
    ranked = nearby_threats(snap, screened=screened)
    if not ranked:
        return None
    score, _, _, strongest = ranked[0]
    # 至多两只接近各自危险距离的生物提供加成。远处生物无论有多少都不计入。
    score += GROUP_WEIGHT * sum(min(1.0, row[0]) for row in ranked[1:1 + GROUP_LIMIT])
    return strongest if score >= 1.0 else None


def nearby_archers(snap):
    if not snap.pos:
        return ()
    attacker = snap.arrow_hit[0] if snap.arrow_hit else None
    archers = [(mob.get("id"), coord) for mob in snap.hostiles
               if mob.get("name") in ARCHERS and type(mob.get("id")) is int
               and (coord := position(mob.get("pos"))) is not None
               and math.dist(snap.pos, coord) <= ARCHER_RANGE]
    return tuple(sorted(archers, key=lambda archer: (archer[0] != attacker, math.dist(snap.pos, archer[1]))))


def crowded_mining_area(snap, point, *, ignore=None, screened=()):
    seen = set()
    for mob in getattr(snap, "hostiles", ()):
        name = mob.get("name")
        coord = position(mob.get("pos"))
        ident = mob.get("id")
        if name in NEUTRAL or name == "ender_dragon" or not coord or ident is None or ident == ignore or ident in screened:
            continue
        distance = math.dist(point, coord)
        if name in URGENT_DISTANCE and distance <= URGENT_DISTANCE[name]:
            return True
        if distance <= 5:
            seen.add(ident)
            if len(seen) >= 2:
                return True
    return False


def unsafe_destination(snap, point, *, ignore=None, probe=None):
    target = stand_position(point)
    screened = probe.isolated_mobs(snap, point) if probe is not None else ()
    return (crowded_mining_area(snap, target, ignore=ignore, screened=screened)
            or approaching_hostile(snap, target, ignore=ignore, screened=screened))


def approaching_hostile(snap, target, *, ignore_archers=False, ignore=None, screened=()):
    if not snap.pos:
        return True
    for mob in snap.hostiles:
        ident = mob.get("id")
        if ident in screened or (ignore is not None and ident == ignore):
            continue
        name = mob.get("name")
        coord = position(mob.get("pos"))
        if name in NEUTRAL or name == "ender_dragon" or not coord or (ignore_archers and name in ARCHERS):
            continue
        distance = math.dist(target, coord)
        if distance <= threat_reach(snap, name, coord) + 1 and math.dist(snap.pos, coord) - distance >= 0.3:
            return True
    return False


def low_oxygen(status, threshold=8):
    oxygen = status.get("oxygen")
    return (bool(status.get("in_water") or status.get("submerged"))
            and isinstance(oxygen, (int, float)) and oxygen <= threshold)


def danger(snap, probe, *, ignore=None, protected_burn=False):
    status = snap.status
    if status.get("in_lava") or (status.get("on_fire") and not protected_burn):
        return "岩浆或着火"
    if low_oxygen(status):
        return "缺氧"
    if snap.pos and not probe.inside(snap, snap.pos, 1):
        return "接近活动边界"
    if snap.arrows and probe.incoming_arrow(snap):
        return INCOMING_ARROW
    lanes = [lane for lane in probe.archer_lanes(snap) if lane[0] != ignore]
    screened = {ident for ident, _, exposed in lanes if exposed is False}
    if ignore is not None:
        screened.add(ignore)
    if snap.arrow_hit and snap.arrow_hit[0] not in screened:
        return RANGED_DANGER
    if snap.scope[2] == "overworld" and any(exposed is True for _, _, exposed in lanes):
        return ARCHER_EXPOSURE
    screened.update(probe.isolated_mobs(snap))
    if urgent_hostile(snap, screened=screened):
        return "附近有敌对生物"
    return None
