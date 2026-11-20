"""Safety module: continuous threat scoring and preemption.

Runs every few hundred milliseconds from its own thread and produces a Threat.
A high threat asks the action lock to preempt the current action and hands
control to combat or navigation.  Scoring follows the design doc: distance,
mob type (all mobs, not just four), count, own health and gear, and half
weight when line of sight is blocked.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import probe


# Full mob table: unknown mobs default to 15.
TYPE_SCORE = {
    "creeper": 40, "skeleton": 30, "stray": 30, "wither_skeleton": 35,
    "zombie": 20, "husk": 20, "drowned": 25, "zombie_villager": 20,
    "spider": 15, "cave_spider": 20, "silverfish": 15, "endermite": 15,
    "enderman": 25, "witch": 30, "pillager": 35, "vindicator": 40,
    "evoker": 45, "ravager": 50, "illusioner": 40, "vex": 25,
    "piglin_brute": 50, "zoglin": 45, "hoglin": 40, "piglin": 25,
    "blaze": 35, "ghast": 30, "magma_cube": 20, "slime": 15,
    "phantom": 25, "shulker": 30, "guardian": 25, "elder_guardian": 45,
    "warden": 100, "wither": 150,
    # The ender dragon is an objective, not a reason to flee: the end dimension
    # is fought, not escaped.  Score it as background pressure only.
    "ender_dragon": 0,
}

# Passive or neutral mobs we must not anger by accident (sweep attacks).
NEUTRAL = {"piglin", "zombified_piglin", "enderman", "iron_golem",
           "bee", "panda", "polar_bear", "wolf", "llama"}


@dataclass
class Threat:
    level: str = "none"          # none | low | mid | high
    score: float = 0.0
    code: str = "continue"       # continue | observe | fight | flee | retreat
    mob: dict | None = None
    count: int = 0
    reason: str = ""


def _has_weapon(counts: dict) -> bool:
    return any(counts.get(name) for name in
               ("netherite_sword", "diamond_sword", "iron_sword", "stone_sword",
                "wooden_sword", "netherite_axe", "diamond_axe", "iron_axe"))


def _sight_blocked(api, home, mob_pos) -> bool:
    if api is None or not mob_pos:
        return False
    try:
        return bool(probe.line_of_sight(api, home, mob_pos).get("blocked"))
    except Exception:
        return False


def evaluate(snapshot, *, api=None, check_sight: bool = False) -> Threat:
    """Score nearby mobs from the snapshot (cheap; sight check optional)."""
    if snapshot is None:
        return Threat()
    world = snapshot.data
    status = world.get("status") or {}
    counts = (world.get("inventory") or {}).get("counts") or {}
    home = status.get("pos")
    health = status.get("health")
    health = health if isinstance(health, (int, float)) else 20
    armed = _has_weapon(counts)

    hostiles = []
    for entity in world.get("entities") or []:
        if not isinstance(entity, dict):
            continue
        if entity.get("type") != "hostile" and entity.get("name") not in TYPE_SCORE:
            continue
        dist = entity.get("dist")
        # Mobs more than 16 blocks away are not a threat yet; letting the whole
        # entity list in made 12 far-away zombies read as "high" and froze the
        # loop into fleeing forever.
        if isinstance(dist, (int, float)) and dist > 16:
            continue
        hostiles.append(entity)
    if not hostiles:
        # A hurt event without a visible mob still means something attacked us.
        for event in (world.get("events") or {}).get("events") or []:
            if event.get("type") == "hurt":
                return Threat("mid", 45, "observe", None, 0,
                              "took damage but no mob in sight")
        return Threat()

    best_score = -1.0
    for mob in hostiles:
        name = str(mob.get("name") or "unknown")
        dist = mob.get("dist")
        dist = dist if isinstance(dist, (int, float)) else 99
        score = 0.0
        if dist < 5:
            score += 30
        elif dist < 10:
            score += 15
        elif dist < 20:
            score += 5
        score += TYPE_SCORE.get(name, 15)
        # Distance decay: a zombie at 15 blocks is background noise, one at 3
        # blocks is immediate.  Without this the type score alone crosses the
        # high threshold from across the plain.
        score *= max(0.15, 1.0 - dist / 18.0)
        if health < 10:
            score += 30
        if armed:
            score -= 10
        if name == "enderman":
            # Never provoke an enderman by looking at it or hitting it.
            score -= 25
        if check_sight and home and _sight_blocked(api, home, mob.get("pos")):
            score //= 2
        if score > best_score:
            best_score = score

    count = len(hostiles)
    # Extra mobs add pressure, but capped: a distant horde must not pin the
    # agent in place forever.
    score = best_score + min(max(0, count - 1) * 4, 20)
    level, code = _level(score)
    # A creeper at hugging distance overrides everything.
    nearest = min(hostiles, key=lambda m: m.get("dist") or 99)
    if nearest.get("name") == "creeper" and (nearest.get("dist") or 99) < 4:
        level, code = "high", "flee"
    reason = (f"{count} hostile(s), nearest {nearest.get('name')} at "
              f"{nearest.get('dist')} blocks")
    return Threat(level=level, score=score, code=code, mob=nearest,
                  count=count, reason=reason)


def _level(score: float):
    if score < 30:
        return "none", "continue"
    if score <= 60:
        return "mid", "observe"
    return "high", "fight"


def wants_flee(threat: Threat, snapshot, *, food_low: bool = False) -> bool:
    """Flee when badly wounded, outnumbered, or facing ranged/explosive mobs."""
    if threat.level != "high":
        return False
    status = (snapshot.data.get("status") or {}) if snapshot else {}
    health = status.get("health")
    health = health if isinstance(health, (int, float)) else 20
    name = str((threat.mob or {}).get("name") or "")
    if name in ("ender_dragon", "wither"):
        return False            # boss fights are the objective, do not flee
    explosive_or_ranged = name in ("creeper", "skeleton", "stray", "blaze",
                                   "witch", "ghast", "pillager", "evoker")
    if health < 10 and explosive_or_ranged:
        return True
    if threat.count > 3:
        return True
    return False
