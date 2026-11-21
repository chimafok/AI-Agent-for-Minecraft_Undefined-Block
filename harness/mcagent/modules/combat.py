"""Combat: species-aware responses (the old module only knew "fight or flee").

Mob-specific knowledge a human uses every run:
  * creeper   - never melee it: back off facing it, shield if possible, then
                hit once after it explodes or from 2 blocks away;
  * skeleton  - ranged: close the gap while shielding (or zig-zag), ranged
                fights from a distance are how a run dies;
  * spider    - leaps: fight it against a wall / in a corridor;
  * enderman  - never provoke (safety already down-weights it);
  * zombie/husk/drowned - trash mobs: stand and trade, but back off if many.
"""
from __future__ import annotations

import math

WEAPONS = ("netherite_sword", "diamond_sword", "iron_sword", "stone_sword",
           "golden_sword", "wooden_sword", "netherite_axe", "diamond_axe",
           "iron_axe", "stone_axe", "golden_axe", "wooden_axe")

SHIELDS = ("shield",)

FLEE_SAFE_RADIUS = 16
BUNKER_DEPTH = 3


def best_weapon(counts: dict) -> str | None:
    """Highest-damage weapon in the bag."""
    for name in WEAPONS:
        if counts.get(name):
            return name
    return None


def has_shield(counts: dict) -> bool:
    return any(counts.get(name) for name in SHIELDS)


def cooldown_for(item: str | None) -> int:
    """Milliseconds between swings (server attack cooldown)."""
    if not item:
        return 833
    for kind, ms in (("sword", 625), ("axe", 1000), ("pickaxe", 833)):
        if kind in item:
            return ms
    return 833


def fight(api, snapshot, threat, *, shield: bool = False):
    """Attack the threat, choosing behaviour by species."""
    status = snapshot.data.get("status") or {}
    mob = threat.mob or {}
    name = str(mob.get("name") or "")
    dist = mob.get("dist")
    target = mob.get("id") or mob.get("entity_id")
    if not target:
        return ("observe", {"reason": "no target to fight"})

    # creeper: do not stand next to it, back off first
    if name == "creeper" and isinstance(dist, (int, float)) and dist < 4.0:
        pos = status.get("pos")
        if isinstance(pos, list) and isinstance(mob.get("pos"), list):
            yaw = math.atan2(-(pos[0] - mob["pos"][0]),
                             pos[2] - mob["pos"][2])
        else:
            yaw = 0.0
        return ("control", {"back": True, "yaw": yaw, "ms": 500,
                            "wait": True})

    # skeleton: close the distance under the shield, then hit
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    shield = shield or has_shield(counts)
    if name == "skeleton" and shield:
        return ("control", {"forward": True, "sprint": True, "ms": 400,
                            "wait": True})

    return ("attack", {"entity_id": target,
                       "then": {"cooldown": cooldown_for(best_weapon(
                           (snapshot.data.get("inventory") or {})
                           .get("counts") or {}))}})


def flee(api, snapshot, threat):
    """Run away from the threat, then bunker when far enough.

    Sprint forward facing AWAY from the mob; 400ms steps let the next tick
    re-aim (a creeper fuse is 1.5s, the old 900ms step was too slow).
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
    if not (isinstance(home, list) and isinstance(target, list)):
        return 0.0
    dx = target[0] - home[0]
    dz = target[2] - home[2]
    return math.atan2(-dx, dz)


def _yaw_from(home, mob):
    return _yaw_to(home, mob)
