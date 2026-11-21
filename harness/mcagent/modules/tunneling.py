"""Generic tunnel digger: one implementation for every mining pattern.

The old ``_tunnel`` hard-coded a 1x2 straight corridor of length 4.  Mining
actually needs different shapes for different goals (a straight corridor to
probe, a staircase to go down, a fishbone to sweep a layer), so the shape is a
parameter now.

Kept as a mixin-style helper method injected into ActionRunner.
"""
from __future__ import annotations

from ..api import MinecraftError, TransportError


def _failed(code: str, message: str, details: dict | None = None) -> dict:
    return {"status": "failed",
            "error": {"code": code, "message": message,
                      "details": details or {}}}


def dig_toward(self, target, *, height: int = 2,
               stop_on_cave: bool = True) -> dict:
    """Dig a straight line from the bot to ``target`` (one cell at a time).

    This is the generalization of descend (vertical) and tunnel (horizontal):
    the direction is derived from the two positions, so a single primitive
    covers going down to an ore layer, walking a corridor, or a diagonal
    shaft.  Every step probes for liquid/cave and stops early.
    """
    if not (isinstance(target, (list, tuple)) and len(target) == 3):
        return _failed("bad_args", "target must be [x, y, z]")
    tx, ty, tz = (int(v) for v in target)
    dug = 0
    stuck = 0
    last_pos = None
    for _ in range(80):
        try:
            status = self.api.observe("status", None) or {}
        except (MinecraftError, TransportError, ValueError):
            return _failed("observe_failed", "cannot read the position")
        here = status.get("pos")
        if not isinstance(here, list) or len(here) != 3:
            return _failed("no_position", "status has no position")
        x, y, z = (int(v) for v in here)
        if (x, y, z) == (tx, ty, tz):
            return {"dug": dug, "reached": True, "pos": [x, y, z]}
        # A route that does not move us is a dead one: after three identical
        # positions stop instead of "succeeding" forever (descend ran 85
        # times without changing Y in one run).
        if (x, y, z) == last_pos:
            stuck += 1
            if stuck >= 3:
                return {"dug": dug, "reached": False, "stuck": True,
                        "pos": [x, y, z]}
        else:
            stuck = 0
            last_pos = (x, y, z)
        dx = (tx > x) - (tx < x)
        dy = (ty > y) - (ty < y)
        dz = (tz > z) - (tz < z)
        # prefer vertical when both differ beyond one cell (go down first)
        steps = []
        if dy:
            steps.append([x, y + dy, z])
        if dx and (not dy or abs(ty - y) <= 1):
            steps.append([x + dx, y, z])
        if dz and (not dy or abs(ty - y) <= 1):
            steps.append([x, y, z + dz])
        if not steps:
            return {"dug": dug, "reached": False, "pos": [x, y, z]}
        for cell in steps[:2]:
            if stop_on_cave:
                env = (getattr(self, "env", None)
                       or getattr(getattr(self, "api", None), "env", None))
                if env is not None and env.in_cave():
                    return _failed("cave_ahead",
                                   f"cave biome {env.biome} at {cell}")
                # Sky above a surface dig is "air" and must not read as a
                # cave.  The judgement is about the cell being dug, not the
                # bot's current position.
                from .env import SEA_LEVEL
                surface_sky = (env is not None and env.on_surface()
                               and cell[1] >= SEA_LEVEL - 8)
                if not surface_sky:
                    solid = False
                    for dy in range(height, height + 3):
                        try:
                            name = str((self.api.observe(
                                "get_block", {"pos": [cell[0], cell[1] + dy,
                                                      cell[2]]}) or {}).get(
                                          "name") or "")
                        except (MinecraftError, TransportError, ValueError):
                            name = ""
                        if name not in ("air", "cave_air", "void_air"):
                            solid = True
                            break
                    if not solid:
                        return _failed("cave_ahead",
                                       f"natural cave at {cell}")
            # An air cell cannot be dug.  That happens constantly in the real
            # world (a 1-block air gap under a tree, a ledge) and treating it
            # as a hard failure killed every descend attempt.  Skip it: an
            # empty cell means we can walk/fall into it and keep going.
            try:
                probe_name = str((self.api.observe(
                    "get_block", {"pos": cell}) or {}).get("name") or "")
            except (MinecraftError, TransportError, ValueError):
                probe_name = ""
            if probe_name in ("air", "cave_air", "void_air"):
                walked = self._call("move_to", {"pos": cell, "range": 0,
                                                "timeout_ms": 1500})
                if walked.get("status") == "success":
                    pos_moved = True
                continue
            out = self._call("dig", {"pos": cell, "collect": True})
            err_code = (out.get("error") or {}).get("code")
            if out.get("status") != "success":
                if err_code in ("nothing_to_dig", "not_diggable"):
                    # raced with world state: treat like air and keep going
                    continue
                return out
            dug += 1
            walked = self._call("move_to", {"pos": cell, "range": 0,
                                            "timeout_ms": 1500})
            if walked.get("status") != "success":
                # could not step into the dug cell: position will not change,
                # the stuck counter above ends this route quickly
                continue
    return {"dug": 0, "reached": False, "pos": [x, y, z]}


def dig_tunnel(self, args: dict) -> dict:
    """Dig a corridor with an explicit shape.

    args:
      direction ("forward"|"down"|"side"): base heading
      width (int, default 1): 1 = single lane, 2 = fishbone spine lane
      height (int, default 2): vertical size of the corridor
      length (int, default 4): how many steps to advance
      strategy ("straight"|"stair"|"fishbone"): pattern
      stop_on_cave (bool, default True): abort when a natural cave opens
    """
    import math
    strategy = str(args.get("strategy") or "straight")
    width = max(1, min(3, int(args.get("width") or 1)))
    height = max(1, min(3, int(args.get("height") or 2)))
    length = max(1, int(args.get("length") or 4))
    stop_on_cave = bool(args.get("stop_on_cave", True))
    target = args.get("target")          # [x, y, z] -> dig toward it
    if target is not None and strategy == "direct":
        return dig_toward(self, target, height=height,
                          stop_on_cave=stop_on_cave)

    dug = 0
    steps = 0
    while steps < length:
        try:
            status = self.api.observe("status", None) or {}
        except (MinecraftError, TransportError, ValueError):
            return _failed("observe_failed", "cannot read the position")
        here = status.get("pos")
        yaw = status.get("yaw") or 0.0
        if not isinstance(here, list) or len(here) != 3:
            return _failed("no_position", "status has no position")
        x, y, z = (int(v) for v in here)

        if strategy == "stair":
            # step down and forward: one cell lower per forward step
            dx, dz = -int(round(-math.sin(yaw))), int(round(math.cos(yaw)))
            if dx == 0 and dz == 0:
                dz = 1
            cells = [[x + dx, y - 1, z + dz], [x + dx, y, z + dz]]
        elif strategy == "fishbone":
            # advance at this y, then sweep the two sides at the end
            dx, dz = -int(round(-math.sin(yaw))), int(round(math.cos(yaw)))
            if dx == 0 and dz == 0:
                dz = 1
            cells = [[x + dx, y + dy, z + dz] for dy in range(height)]
        else:  # straight
            dx, dz = -int(round(-math.sin(yaw))), int(round(math.cos(yaw)))
            if dx == 0 and dz == 0:
                dz = 1
            cells = [[x + dx, y + dy, z + dz] for dy in range(height)]

        if stop_on_cave:
            ahead = [cells[0][0], cells[0][1] + height, cells[0][2]]
            try:
                probe_name = str((self.api.observe("get_block",
                                                  {"pos": ahead}) or {}).get(
                    "name") or "")
            except (MinecraftError, TransportError, ValueError):
                probe_name = ""
            if probe_name in ("air", "cave_air", "void_air"):
                return _failed("cave_ahead", f"natural cave at {ahead}")

        for cell in cells:
            outcome = self._call("dig", {"pos": cell, "collect": True})
            if outcome.get("status") != "success":
                return outcome
            dug += 1
            if strategy == "stair":
                # move down one to keep the staircase contiguous
                self._call("move_to", {"pos": [cell[0], cell[1], cell[2]],
                                       "range": 0, "timeout_ms": 1500})
        steps += 1

        if strategy == "fishbone" and steps == length:
            # side branches: one cell left and right of the last spine cell
            lx, lz = int(round(-math.cos(yaw))), int(round(math.sin(yaw)))
            for sgn in (1, -1):
                for k in range(1, 4):
                    cell = [x + sgn * lx * k, y, z + sgn * lz * k]
                    out = self._call("dig", {"pos": cell, "collect": True})
                    if out.get("status") != "success":
                        break
                    dug += 1
        steps += 0

    return {"dug": dug, "strategy": strategy, "length": length,
            "width": width, "height": height}
