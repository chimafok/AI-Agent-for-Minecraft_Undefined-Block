"""Navigation module: get where we need to go, or get out of the way.

Normal movement uses ``move_to`` (the server paths around obstacles).  When that
fails we fall back to ``control`` — walk, jump, sneak, look — and dig/place our
way through.  The important asymmetry from the design doc:

- walking to a place: diagnose the wall/pit and act deliberately;
- running from a mob: do NOT diagnose, just detour.  There is no time.
"""
from __future__ import annotations

import math

from ..api import MinecraftError, TransportError
from . import probe


def navigate(api, target, *, fleeing: bool = False, timeout_ms: int = 8000):
    """Move to a position; on failure fall back to control/dig/place."""
    if not isinstance(target, list) or len(target) != 3:
        return ("observe", {"reason": "navigate needs a pos"})
    yaw_from = None
    status = _status(api)
    if isinstance(status.get("pos"), list):
        yaw_from = status.get("pos")
        yaw = _yaw(yaw_from, target)
    else:
        yaw = 0.0
    try:
        api.act("move_to", {"pos": [int(v) for v in target], "range": 2,
                            "timeout": max(2, timeout_ms // 1000)})
        return ("done", {"pos": target})
    except (MinecraftError, TransportError) as exc:
        code = getattr(exc, "code", "path_not_found")
        if fleeing:
            # Running away: turn and go, do not diagnose.
            return ("control", {"forward": True, "sprint": True,
                                "yaw": yaw, "ms": 900, "wait": True})
        if code not in ("path_not_found", "stalled", "timeout"):
            raise
        return _detour(api, status, target, yaw)


def _detour(api, status, target, yaw):
    """Diagnose the obstacle in front and pick a deliberate response."""
    # Almost there: walking the last few blocks is a control nudge, not an
    # obstacle problem (4 stalls in 2 runs happened at 3-4 blocks out).
    if isinstance(target, (list, tuple)) and len(target) == 3 and status:
        pos = status.get("pos")
        if isinstance(pos, list) and len(pos) == 3:
            gap = ((target[0] - pos[0]) ** 2 + (target[1] - pos[1]) ** 2
                   + (target[2] - pos[2]) ** 2) ** 0.5
            if gap <= 4.0:
                return ("control", {"forward": True, "yaw": yaw,
                                    "ms": 500, "wait": True})

    pos = status.get("pos") if isinstance(status, dict) else None
    if not isinstance(pos, list):
        return ("control", {"forward": True, "jump": True, "yaw": yaw,
                            "ms": 600, "wait": True})
    wall = probe.wall_check(api, pos, yaw)
    if wall.get("wall"):
        # Tunnel: dig the cell in front, then the next one.
        dx, dz = _heading(yaw)
        cell = [int(pos[0] + dx), int(pos[1]), int(pos[2] + dz)]
        return ("dig", {"pos": cell, "collect": True})
    pit = probe.pit_check(api, pos, yaw)
    if pit.get("pit"):
        if pit.get("jumpable"):
            return ("control", {"forward": True, "jump": True, "yaw": yaw,
                                "ms": 500, "wait": True})
        dx, dz = _heading(yaw)
        cell = [int(pos[0] + dx), int(pos[1] - 1), int(pos[2] + dz)]
        return ("place", {"item": _place_block(api) or "dirt", "pos": cell})
    return ("control", {"forward": True, "jump": True, "yaw": yaw,
                        "ms": 700, "wait": True})


def swim_out(api, status):
    # Prefer the nearest dry shore found by probe.shore_check; the old code
    # only swam on a fixed heading and often beached on the wrong side.
    try:
        pos = (status or {}).get("pos")
        if isinstance(pos, list) and len(pos) == 3:
            from . import probe
            found = probe.shore_check(api, pos)
            if found.get("shore"):
                return ("move_to", {"pos": found["shore"], "range": 0})
    except Exception:  # noqa: BLE001
        pass
    """Get out of the water by swimming at the nearest dry block.

    The old version just pressed forward+jump, which is why the bot bobbed in
    the shallows for half a minute (video 54-86s).  Look around first: the
    nearest non-water cell at our own level is the shore, and that is where we
    swim (with a small jump to clear the bank).
    """
    pos = status.get("pos") if isinstance(status, dict) else None
    if not isinstance(pos, list) or len(pos) != 3:
        return ("control", {"forward": True, "jump": True, "ms": 700,
                            "wait": True})
    here = [int(round(v)) for v in pos]
    best = None
    best_dist = 99
    for radius in (2, 3, 4, 5):
        for dx in range(-radius, radius + 1):
            for dz in range(-radius, radius + 1):
                if abs(dx) != radius and abs(dz) != radius:
                    continue
                cell = [here[0] + dx, here[1], here[2] + dz]
                try:
                    block = probe._get(api, cell)
                except Exception:  # noqa: BLE001
                    continue
                name = str(block.get("name") or "")
                if not name or name in probe.LIQUIDS or name in probe.AIR:
                    continue
                dist = (dx * dx + dz * dz) ** 0.5
                if dist < best_dist:
                    best = cell
                    best_dist = dist
        if best is not None:
            break
    if best is None:
        # No shore in sight: swim forward and hope; the attempt counter in the
        # engine stops this after five tries anyway.
        return ("control", {"forward": True, "jump": True, "ms": 800,
                            "wait": True})
    yaw = math.atan2(-(best[0] - here[0]), best[2] - here[2])
    return ("control", {"forward": True, "jump": True, "yaw": yaw,
                        "ms": 800, "wait": True})



def descend(api, pos, target_y: int = 12, *, depth: int = 4):
    """Dig a safe staircase/shaft down toward the mine layer."""
    if not isinstance(pos, list):
        return ("observe", {"reason": "descend needs a pos"})
    if pos[1] <= target_y:
        return None
    floor = probe.floor_check(api, pos, depth=depth)
    if not floor.get("safe"):
        hazard = floor.get("hazard")
        if hazard in ("lava", "water", "flowing_lava", "flowing_water"):
            # Step aside and try another column.
            return ("control", {"forward": True, "yaw": 1.57, "ms": 400,
                                "wait": True})
        # Open air below: layer over instead of dropping.
        cap = _place_block(api)
        if cap:
            return ("place", {"item": cap,
                              "pos": [int(pos[0]), int(pos[1]) - 1, int(pos[2])]})
    cell = [int(pos[0]), int(pos[1]) - 1, int(pos[2])]
    return ("dig", {"pos": cell, "collect": True})


def corridor(api, pos, yaw, length: int = 3):
    """Fish-bone corridor: dig forward a few cells at the current depth."""
    if not isinstance(pos, list):
        return None
    dx, dz = _heading(yaw)
    cell = [int(pos[0] + dx), int(pos[1]), int(pos[2] + dz)]
    return ("dig", {"pos": cell, "collect": True})


# ---- helpers -------------------------------------------------------------

def _status(api) -> dict:
    try:
        return api.observe("status", None) or {}
    except (MinecraftError, TransportError, ValueError):
        return {}


def _place_block(api) -> str | None:
    try:
        counts = (api.observe("inventory", None) or {}).get("counts") or {}
    except (MinecraftError, TransportError, ValueError):
        return None
    for name in ("dirt", "cobblestone", "cobbled_deepslate", "stone",
                 "andesite", "gravel"):
        if counts.get(name, 0) > 0:
            return name
    return None


def _yaw(home, target):
    import math
    return math.atan2(-(target[0] - home[0]), target[2] - home[2])


def _heading(yaw: float):
    import math
    return (-math.sin(yaw), math.cos(yaw))
