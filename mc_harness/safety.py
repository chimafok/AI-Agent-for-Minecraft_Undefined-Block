import math
from collections.abc import Mapping

from .world import ARCHERS, position, stand_position

NEUTRAL = {"enderman", "piglin", "zombified_piglin"}
AVOID_ON_SIGHT = {"hoglin", "magma_cube", "slime", "warden"}
ATTACK_ONLY = {"shulker"}
# These threats are able to attack across cover or travel through it.
THROUGH_TERRAIN_THREATS = {"warden", "vex"}
DEFAULT_THREAT_REACH = 3.5
URGENT_DISTANCE = {"creeper": 6.0, "warden": 12.0, "wither": 12.0}
NIGHT_APPROACH_RANGE = {"creeper": (9.0, 2), "spider": (6.5, 2), "skeleton": (8.0, 6)}
ARCHER_RANGE = 14
APPROACH_MARGIN = 1
IMMEDIATE_THREAT_RADIUS = math.ceil(max(ARCHER_RANGE, APPROACH_MARGIN + max(
    DEFAULT_THREAT_REACH, *URGENT_DISTANCE.values(),
    *(distance for distance, _ in NIGHT_APPROACH_RANGE.values()),
)))
PURSUIT_DANGER = "仍在敌怪追击范围"
INCOMING_ARROW = "检测到来箭"
LOW_OXYGEN = "缺氧"
SUBMERGED = "水下换气"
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


def threat_reach(snap, name, coord=None, *, origin=None, approach_verified=True):
    reach = URGENT_DISTANCE.get(name, DEFAULT_THREAT_REACH)
    night_range = NIGHT_APPROACH_RANGE.get(name)
    origin = snap.pos if origin is None else origin
    if approach_verified and night_range and coord and origin and snap.status.get("is_day") is False:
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
    ranged = {ident for ident, _, exposed in lanes if exposed is True}
    ranged_sources = set(snap.blazes).union(ranged_attackers) - ranged
    if ranged_sources:
        shooters = tuple((ident, coord) for ident in ranged_sources
                         if (coord := position(entities.get(ident, {}).get("pos"))))
        ranged.update(ident for ident, _, exposed in probe.archer_lanes(snap, projected, shooters=shooters)
                      if exposed is True)
    ranged.update(flight.shooter for flight in snap.ghast_flights)
    if (snap.arrow_hit and type(attacker := snap.arrow_hit[0]) is int
            and entities.get(attacker, {}).get("name") in ARCHERS):
        ranged.add(attacker)
    approaches = probe.approach_evidence(snap, home)
    ranked = []
    for ident, mob in entities.items():
        name = mob.get("name")
        if name == "ender_dragon" or name in ATTACK_ONLY or (name in NEUTRAL and name != include):
            continue
        approach = approaches.get(ident, not probe.mining_shelter_enabled or name in THROUGH_TERRAIN_THREATS)
        if approach is not True and ident not in ranged:
            continue
        coord = position(mob.get("pos"))
        dist = math.dist(home, coord) if home and coord else (mob.get("dist") if point is None else None)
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
    archers = [(ident, coord) for ident, mob in hostile_entities(snap).items()
               if mob.get("name") in ARCHERS and (coord := position(mob.get("pos"))) is not None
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
            or approaching_hostile(snap, target, ignore=ignore, probe=probe))


def approaching_hostile(snap, target, *, ignore=None, probe=None):
    if not snap.pos:
        return True
    approaches = probe.approach_evidence(snap, target) if probe is not None else {}
    for ident, mob in hostile_entities(snap).items():
        approach = approaches.get(ident, True)
        if approach is False or ident == ignore:
            continue
        name = mob.get("name")
        coord = position(mob.get("pos"))
        if name in NEUTRAL or name in ATTACK_ONLY or name == "ender_dragon" or not coord:
            continue
        distance = math.dist(target, coord)
        reach = threat_reach(snap, name, coord, origin=target, approach_verified=approach is True)
        if distance <= reach + APPROACH_MARGIN and math.dist(snap.pos, coord) - distance >= 0.3:
            return True
    return False


def low_oxygen(status, threshold=8):
    oxygen = status.get("oxygen")
    return (bool(status.get("in_water") or status.get("submerged"))
            and isinstance(oxygen, (int, float)) and oxygen <= threshold)


def needs_air(status, threshold=8):
    return not status.get("in_lava") and (bool(status.get("submerged")) or low_oxygen(status, threshold))


def environmental_danger(snap, probe, *, protected_burn=False, swimming=False):
    status = snap.status
    if status.get("in_lava") or (status.get("on_fire") and not protected_burn):
        return "岩浆或着火"
    if low_oxygen(status, 12 if swimming else 8):
        return LOW_OXYGEN
    if status.get("submerged") and (not swimming or not isinstance(status.get("oxygen"), (int, float))):
        return SUBMERGED
    if snap.pos and not probe.inside(snap, snap.pos, 1):
        return "接近活动边界"


def immediate_danger(snap, probe, combat=None):
    return (danger(snap, probe, threats=()) or
            (combat and (combat.ghast_flight(snap) or combat.incoming_shulker_bullet(snap))))


def danger(snap, probe, *, threats=None, swimming=False):
    if reason := environmental_danger(snap, probe, swimming=swimming):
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
