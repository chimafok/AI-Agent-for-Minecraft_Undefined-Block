import math
from collections.abc import Mapping

from .world import ARCHERS, position, stand_position

NEUTRAL = {"enderman", "piglin", "zombified_piglin"}
AVOID_ON_SIGHT = {"hoglin", "magma_cube", "slime", "warden"}
ATTACK_ONLY = {"shulker"}
URGENT_DISTANCE = {"creeper": 6.0, "warden": 12.0, "wither": 12.0}
NIGHT_APPROACH_RANGE = {"creeper": (9.0, 2), "spider": (6.5, 2), "skeleton": (8.0, 6)}
ARCHER_RANGE = 14
PURSUIT_DANGER = "仍在敌怪追击范围"
INCOMING_ARROW = "检测到来箭"
RANGED_DANGER = "正在遭受远程射击"
ARCHER_EXPOSURE = "进入射手视线"
RANGED_REASONS = {RANGED_DANGER, ARCHER_EXPOSURE}
HOSTILE_REASONS = RANGED_REASONS | {"附近有敌对生物", PURSUIT_DANGER}

# Java 1.21.11 server DefaultAttributes, Mob.finalizeSpawn and Zombie.handleAttributes.
# Mob spawn variation can add up to 11.485% of base. The zombie modifier can
# then multiply the result by up to 2.5. Use the upper bound without server attributes.
ZOMBIE_FOLLOWERS = {"zombie", "husk", "drowned", "zombie_villager", "zombified_piglin"}
FOLLOW_RANGE_BASE = {
    **dict.fromkeys(("evoker", "piglin_brute", "vindicator"), 12),
    **dict.fromkeys(("bogged", "camel_husk", "cave_spider", "creeper", "elder_guardian", "endermite", "giant",
                     "guardian", "hoglin", "magma_cube", "parched", "piglin", "shulker", "silverfish", "skeleton",
                     "slime", "spider", "stray", "vex", "witch", "wither_skeleton", "zoglin", "zombie_horse",
                     "zombie_nautilus"), 16),
    "illusioner": 18,
    **dict.fromkeys(("breeze", "warden"), 24),
    **dict.fromkeys(("creaking", "pillager", "ravager"), 32),
    **dict.fromkeys(ZOMBIE_FOLLOWERS, 35),
    "wither": 40,
    "blaze": 48,
    "enderman": 64,
    "ghast": 100,
}
# These AIs can retain a target beyond their distance for finding it. Scan up
# to the vanilla client tracking range before using absence as retreat evidence.
PURSUIT_TRACKING_RADIUS = {"phantom": 128, "warden": 256}


def pursuit_reach(name):
    # The phantom has a separate 64-block target acquisition check.
    if name == "phantom":
        return 64
    base = FOLLOW_RANGE_BASE.get(name, 32)
    multiplier = 2.5 if name in ZOMBIE_FOLLOWERS else 1
    return math.ceil(base * 1.11485 * multiplier)


def threat_reach(snap, name, coord=None, *, origin=None):
    reach = URGENT_DISTANCE.get(name, 3.5)
    night_range = NIGHT_APPROACH_RANGE.get(name)
    origin = snap.pos if origin is None else origin
    if night_range and coord and origin and snap.status.get("is_day") is False:
        distance, height = night_range
        if abs(coord[1] - origin[1]) <= height:
            reach = max(reach, distance)
    return reach


def hostile_entities(snap):
    status = snap.status
    nearest = status.get("nearest_hostile")
    nearest_id = nearest.get("id") if isinstance(nearest, Mapping) else None
    entities = {mob["id"]: mob for mob in snap.hostiles if type(mob.get("id")) is int}
    if type(nearest_id) is int:
        entities[nearest_id] = {**entities.get(nearest_id, {}), **nearest}
    return entities


def counted_threats(snap, probe, *, include=None, lanes=None, point=None, ranged_attackers=()):
    entities = hostile_entities(snap)
    projected = stand_position(point) if point is not None else None
    home = snap.pos if projected is None else projected
    if lanes is None:
        lanes = probe.archer_lanes(snap, projected)
    ranged = {ident for ident, _, exposed in lanes if exposed is not False}
    ranged_sources = set(snap.blazes).union(ranged_attackers) - ranged
    if ranged_sources:
        shooters = tuple((ident, coord) for ident in ranged_sources
                         if (coord := position(entities.get(ident, {}).get("pos"))))
        ranged.update(ident for ident, _, exposed in probe.archer_lanes(snap, projected, shooters=shooters)
                      if exposed is not False)
    ranged.update(flight.shooter for flight in snap.ghast_flights)
    screened = probe.isolated_mobs(snap, point) - ranged
    nearest = snap.status.get("nearest_hostile")
    nearest_id = nearest.get("id") if isinstance(nearest, Mapping) else None
    ranked = []
    for ident, mob in entities.items():
        if ident in screened:
            continue
        name = mob.get("name")
        if name == "ender_dragon" or name in ATTACK_ONLY or (name in NEUTRAL and name != include):
            continue
        dist = mob.get("dist")
        coord = position(mob.get("pos"))
        if home and coord and (point is not None or ident != nearest_id):
            dist = math.dist(home, coord)
        if type(dist) not in (int, float) or not math.isfinite(dist) or dist < 0:
            continue
        reach = threat_reach(snap, name, coord, origin=home)
        if ident in ranged:
            reach = max(reach, ARCHER_RANGE)
        if dist <= reach:
            ranked.append((reach - dist, -dist, ident, mob))
    return sorted(ranked, key=lambda row: row[:3], reverse=True)


def nearby_archers(snap, target=None):
    target = snap.pos if target is None else target
    if target is None:
        return ()
    attacker = snap.arrow_hit[0] if snap.arrow_hit else None
    archers = [(mob.get("id"), coord) for mob in snap.hostiles
               if mob.get("name") in ARCHERS and type(mob.get("id")) is int
               and (coord := position(mob.get("pos"))) is not None
               and math.dist(target, coord) <= ARCHER_RANGE]
    return tuple(sorted(archers, key=lambda archer: (archer[0] != attacker, math.dist(target, archer[1]))))


def crowded_mining_area(snap, point, *, ignore=None, screened=()):
    seen = set()
    for mob in getattr(snap, "hostiles", ()):
        name = mob.get("name")
        coord = position(mob.get("pos"))
        ident = mob.get("id")
        if (name in NEUTRAL or name in ATTACK_ONLY or name == "ender_dragon"
                or not coord or ident is None or ident == ignore or ident in screened):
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


def approaching_hostile(snap, target, *, ignore=None, screened=()):
    if not snap.pos:
        return True
    for mob in snap.hostiles:
        ident = mob.get("id")
        if ident in screened or (ignore is not None and ident == ignore):
            continue
        name = mob.get("name")
        coord = position(mob.get("pos"))
        if name in NEUTRAL or name in ATTACK_ONLY or name == "ender_dragon" or not coord:
            continue
        distance = math.dist(target, coord)
        if distance <= threat_reach(snap, name, coord) + 1 and math.dist(snap.pos, coord) - distance >= 0.3:
            return True
    return False


def low_oxygen(status, threshold=8):
    oxygen = status.get("oxygen")
    return (bool(status.get("in_water") or status.get("submerged"))
            and isinstance(oxygen, (int, float)) and oxygen <= threshold)


def environmental_danger(snap, probe, *, protected_burn=False):
    status = snap.status
    if status.get("in_lava") or (status.get("on_fire") and not protected_burn):
        return "岩浆或着火"
    if low_oxygen(status):
        return "缺氧"
    if snap.pos and not probe.inside(snap, snap.pos, 1):
        return "接近活动边界"


def danger(snap, probe, *, threats=None):
    if reason := environmental_danger(snap, probe):
        return reason
    if snap.arrows and probe.incoming_arrow(snap):
        return INCOMING_ARROW
    lanes = probe.archer_lanes(snap)
    if any(exposed is True for _, _, exposed in lanes):
        return ARCHER_EXPOSURE
    threats = counted_threats(snap, probe, lanes=lanes) if threats is None else threats
    if threats:
        return "附近有敌对生物"
    return None
