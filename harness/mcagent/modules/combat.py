"""Combat module: fight, kite, shield-retreat, flee, and the bunker.

The server's ``attack`` closes distance, aims and collects drops by itself, so
this module mostly chooses *when* to attack and *what* to do between hits.  For
fine control (kiting, backing off while shielding) it uses ``control``.

Rules from the design doc:
- one mob and it is not on top of us -> kite (hit, step back, hit);
- one mob in our face -> stand and trade;
- several mobs / different directions -> stand and fight the nearest;
- one creeper while we carry a shield -> back away facing it, shield up;
- badly wounded against ranged/explosive -> flee, then bunker at 16+ blocks.
"""
from __future__ import annotations

import math

from .safety import NEUTRAL

WEAPON_ORDER = (
    "netherite_sword", "diamond_sword", "iron_sword", "stone_sword",
    "wooden_sword", "netherite_axe", "diamond_axe", "iron_axe", "stone_axe",
    "iron_pickaxe", "stone_pickaxe",
)
ATTACK_COOLDOWN_MS = {
    "sword": 625, "axe": 1000, "pickaxe": 833, "default": 833,
}
FLEE_SAFE_RADIUS = 16
BUNKER_DEPTH = 3


def best_weapon(counts: dict) -> str | None:
    for name in WEAPON_ORDER:
        if counts.get(name):
            return name
    return None


def cooldown_for(item: str | None) -> int:
    if not item:
        return ATTACK_COOLDOWN_MS["default"]
    if "sword" in item:
        return ATTACK_COOLDOWN_MS["sword"]
    if "axe" in item:
        return ATTACK_COOLDOWN_MS["axe"]
    return ATTACK_COOLDOWN_MS["pickaxe"]


def fight(api, snapshot, threat, *, shield: bool = False):
    """One combat step against the nearest hostile."""
    status = snapshot.data.get("status") or {}
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    mob = threat.mob or {}
    entity_id = mob.get("id")
    dist = mob.get("dist")
    dist = dist if isinstance(dist, (int, float)) else 99
    name = str(mob.get("name") or "")
    weapon = best_weapon(counts)

    # Never swing at a neutral mob by accident.
    if name in NEUTRAL and name != "enderman":
        return ("observe", {"reason": f"neutral {name} nearby; keep distance"})

    # Creeper + shield: face it and walk backwards.
    if name == "creeper" and shield and counts.get("shield"):
        yaw = _yaw_to(status.get("pos"), mob.get("pos"))
        return ("control", {"back": True, "sneak": False, "yaw": yaw,
                            "ms": 600, "wait": True, "posture_shield": True})

    # Too close to kite: trade hits.
    if dist <= 3:
        return ("attack", {"entity_id": entity_id,
                           "max_hits": 2,
                           "interval_ms": cooldown_for(weapon),
                           "timeout": 3000})

    # One mob at range: kite (hit then step back).
    if threat.count <= 1:
        yaw = _yaw_to(status.get("pos"), mob.get("pos"))
        return ("attack", {"entity_id": entity_id, "max_hits": 1,
                           "interval_ms": cooldown_for(weapon), "timeout": 2500,
                           "then": {"control": {"back": True, "yaw": yaw,
                                                "ms": 350, "wait": False}}})

    # Several mobs: hit the nearest, keep facing it.
    return ("attack", {"entity_id": entity_id, "max_hits": 1,
                       "interval_ms": cooldown_for(weapon), "timeout": 2500})


def flee(api, snapshot, threat):
    """Run away from the threat, then bunker when far enough.

    Sprint forward facing AWAY from the mob instead of walking backwards: back
    movement is half speed and the old 900ms step meant the bot could not
    change direction for almost a second (a creeper fuse is 1.5s).  A 400ms
    step lets the next tick re-aim, which is what "dodge and turn" needs.
    """
    status = snapshot.data.get("status") or {}
    home = status.get("pos")
    mob = threat.mob or {}
    dist = mob.get("dist")
    if isinstance(dist, (int, float)) and dist >= FLEE_SAFE_RADIUS:
        return bunker(api, snapshot)
    if not isinstance(home, list) or not isinstance(mob.get("pos"), list):
        return ("control", {"back": True, "sprint": True, "ms": 400,
                            "wait": True})
    mob_pos = mob.get("pos")
    away = [home[0] - mob_pos[0], home[1], home[2] - mob_pos[2]]
    yaw = _yaw_to(home, away)      # face away from the mob and sprint
    return ("control", {"forward": True, "sprint": True, "yaw": yaw,
                        "ms": 400, "wait": True})


def bunker(api, snapshot):
    """Dig three down, drop in, cap the ceiling: the classic 挖三填一."""
    status = snapshot.data.get("status") or {}
    home = status.get("pos")
    if not isinstance(home, list) or len(home) != 3:
        return ("observe", {"reason": "no position for a bunker"})
    return ("bunker", {"pos": [int(home[0]), int(home[1]), int(home[2])],
                       "depth": BUNKER_DEPTH})


# ---- helpers -------------------------------------------------------------

def _yaw_to(home, target):
    """Yaw that looks from home at target."""
    if not (isinstance(home, list) and isinstance(target, list)):
        return 0.0
    dx = target[0] - home[0]
    dz = target[2] - home[2]
    return math.atan2(-dx, dz)


def _yaw_from(home, mob):
    """Yaw that faces the mob while walking backwards."""
    return _yaw_to(home, mob)
