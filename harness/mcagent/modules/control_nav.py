"""Pure-control navigation and digging.

Replaces the server-side ``move_to`` / ``dig`` actions with raw control keys
(``POST /control``: forward/back/left/right/jump/sneak/sprint/yaw/pitch/hit).
The server pathfinder hides what is happening ("stalled" for 8s); doing it
ourselves means every 250ms we re-aim, re-check the terrain and can dig through
or bridge over an obstacle instead of waiting forever.

Rules (as specified):
  * arrival    : distance < 0.5 block
  * path       : scan the candidate routes for water/lava/air first, take the
                 first safe one; if the straight line is blocked, detour via
                 +X/-X/+Z/-Z (e.g. lava at X 3..12 -> walk around in Z)
  * stuck      : 3 rounds with < 0.15 movement -> dig through or bridge over
  * dig reach  : only blocks within 3 blocks; closer first, if unreachable the
                 blocker in between is dug first
  * dig timeout: 10s, scaled by block hardness; detect success by the block
                 becoming air (checked once per second)
  * drop check : never dig a block whose tool requirement we cannot meet
                 (bare hands on stone = no drop)
"""
from __future__ import annotations

import math

from . import probe
from . import resource

# --- constants ------------------------------------------------------------
EYE_HEIGHT = 1.62
ARRIVE_DIST = 0.5          # arrival tolerance (user rule)
DIG_REACH = 3.0            # only blocks within 3 blocks are diggable
DIG_TIMEOUT_S = 10.0       # hard timeout; hardness scales the expectation
STEP_MS = 250              # one control step
HIT_MS = 400               # one dig burst
STUCK_ROUNDS = 3
STUCK_DIST = 0.15
DANGER_BLOCKS = ("water", "flowing_water", "lava", "flowing_lava", "fire",
                 "magma_block", "cactus", "powder_snow")


# --- geometry -------------------------------------------------------------

def yaw_to(src, dst) -> float:
    """Minecraft yaw (degrees) pointing from src to dst.

    yaw 0 = +Z, increasing clockwise seen from above:
    yaw = atan2(-(dx), dz), in degrees.
    """
    dx = float(dst[0]) - float(src[0])
    dz = float(dst[2]) - float(src[2])
    return math.degrees(math.atan2(-dx, dz))


def pitch_to(src, dst, *, eye=EYE_HEIGHT) -> float:
    """Minecraft pitch (degrees) from the eye position to the target centre.

    Negative looks down.  dst is the block corner; the centre is +0.5.
    """
    dx = (float(dst[0]) + 0.5) - float(src[0])
    dy = (float(dst[1]) + 0.5) - (float(src[1]) + eye)
    dz = (float(dst[2]) + 0.5) - float(src[2])
    horiz = math.sqrt(dx * dx + dz * dz)
    # mineflayer's lookAt: pitch = atan2(dy, horizontal); negative means down.
    return math.degrees(math.atan2(dy, horiz))


def yaw_to_centre(src, dst) -> float:
    """yaw toward the centre of the target block (not its corner)."""
    dx = (float(dst[0]) + 0.5) - float(src[0])
    dz = (float(dst[2]) + 0.5) - float(src[2])
    return math.degrees(math.atan2(-dx, dz))


def dist(a, b) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2
                     + (a[2] - b[2]) ** 2)


def dist_h(a, b) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[2] - b[2]) ** 2)


# --- path candidates ------------------------------------------------------

def _axis_offsets(dx: int, dz: int) -> list[tuple[int, int]]:
    return [(1, 0)] * max(0, dx) + [(-1, 0)] * max(0, -dx) \
        + [(0, 1)] * max(0, dz) + [(0, -1)] * max(0, -dz)


def path_candidates(start, target, *, lateral=(0, 3, -3, 6, -6, 10, -10)) -> list[list]:
    """Candidate routes from start to target, most direct first.

    Each route is a list of integer cells led by the lateral offset.  The
    offsets give the "walk around the lava lake" behaviour: the straight route
    is tried first, then routes shifted sideways in X and Z.
    """
    sx, sy, sz = (int(v) for v in start)
    tx, ty, tz = (int(v) for v in target)
    routes = []
    seen = set()
    for off in lateral:
        # shift the middle of the route sideways: go out, across, back
        for axis in ("x", "z"):
            mid_x, mid_z = sx, sz
            if axis == "x":
                mid_x = max(min(sx + off, tx), min(sx + off, tx))
                mid_z = sz
            else:
                mid_z = sz + off
                mid_x = sx
            waypoints = [(mid_x, sy, mid_z)]
            # then axis-aligned steps to the target
            cx, cz = mid_x, mid_z
            for ox, oz in _axis_offsets(tx - cx, tz - cz):
                cx, cz = cx + ox, cz + oz
                waypoints.append((cx, sy, cz))
            key = tuple(waypoints)
            if key in seen:
                continue
            seen.add(key)
            routes.append([list(p) for p in waypoints])
    return routes


def scan_path(api, start, route) -> str | None:
    """Return a danger reason when any sampled cell on the route is unsafe."""
    prev = start
    for wp in route:
        # sample every cell on the horizontal line to the waypoint
        steps = max(abs(int(wp[0]) - int(prev[0])), abs(int(wp[2]) - int(prev[2])))
        for i in range(1, steps + 1):
            x = int(round(prev[0] + (wp[0] - prev[0]) * i / steps))
            z = int(round(prev[2] + (wp[2] - prev[2]) * i / steps))
            y = int(wp[1])
            for dy in (0, 1):     # feet and head
                cell = [x, y + dy, z]
                try:
                    name = str((api.observe("get_block", {"pos": cell}) or {})
                               .get("name") or "")
                except Exception:  # noqa: BLE001
                    name = ""
                if name in DANGER_BLOCKS:
                    return f"{name} at {cell}"
                # a hole: the block below the feet is air and the next one too
                if dy == 0 and name in ("air", "cave_air", "void_air"):
                    try:
                        below = str((api.observe("get_block",
                                                 {"pos": [x, y - 1, z]}) or {})
                                    .get("name") or "")
                    except Exception:  # noqa: BLE001
                        below = ""
                    if below in ("air", "cave_air", "void_air"):
                        return f"pit at {cell}"
        prev = wp
    return None


def safe_route(api, start, target, *, max_check=6):
    """First candidate route that passes the danger scan (None if none)."""
    for route in path_candidates(start, target)[:max_check]:
        reason = scan_path(api, start, route)
        if reason is None:
            return route, None
        last = reason
    return None, locals().get("last")


# --- digging --------------------------------------------------------------

def can_drop(block_name: str, counts: dict) -> bool:
    """Would digging this block produce a drop with our current tools?"""
    if block_name in ("air", "cave_air", "void_air") or not block_name:
        return False
    return resource.can_mine(block_name, counts)


def _block(api, cell) -> str:
    try:
        return str((api.observe("get_block", {"pos": list(cell)}) or {})
                   .get("name") or "")
    except Exception:  # noqa: BLE001
        return ""


# --- the controller used by ActionRunner ----------------------------------

class Controller:
    """Runs control-key navigation/digging through an ActionRunner.

    ``runner`` must provide ``_call(name, args)`` and ``api``.
    """

    def __init__(self, runner):
        self.r = runner
        self.api = runner.api

    # -- helpers --------------------------------------------------------
    def _status(self) -> dict:
        try:
            return self.api.observe("status", None) or {}
        except Exception:  # noqa: BLE001
            return {}

    def _pos(self):
        pos = self._status().get("pos")
        return pos if isinstance(pos, list) and len(pos) == 3 else None

    def _call(self, name, args):
        return self.r._call(name, args)

    def _control(self, **kw):
        return self._call("control", kw)

    # -- movement -------------------------------------------------------
    def move_to(self, target, *, timeout_s=None) -> dict:
        pos = self._pos()
        if pos is None:
            return _failed("no_position", "status has no position")
        if dist(pos, target) < ARRIVE_DIST:
            return {"status": "success", "result": {"arrived": True}}
        route, why = safe_route(self.api, pos, target)
        if route is None:
            return _failed("no_safe_route", f"no safe route: {why}")
        if timeout_s is None:
            timeout_s = 2.0 + dist_h(pos, target) * 0.3
        deadline = self.r.clock() + timeout_s
        for wp in route:
            out = self._move_to_point(wp, deadline)
            if out.get("status") != "success":
                return out
        return {"status": "success", "result": {"arrived": True}}

    def _move_to_point(self, target, deadline) -> dict:
        stuck = 0
        last = self._pos()
        while self.r.clock() < deadline:
            pos = self._pos()
            if pos is None:
                return _failed("no_position", "status has no position")
            if dist(pos, target) < ARRIVE_DIST:
                return {"status": "success", "result": {"arrived": True}}
            # progress watch
            if last is not None and dist_h(pos, last) < STUCK_DIST:
                stuck += 1
            else:
                stuck = 0
                last = pos
            if stuck >= STUCK_ROUNDS:
                # stuck: try to dig through, then bridge over, then side-step
                out = self._unstuck(pos, target)
                if out is not None:
                    return out
                stuck = 0
            yaw = yaw_to(pos, target)
            ahead = self._ahead_cell(pos, yaw)
            jump = False
            if ahead is not None:
                ahead_name = _block(self.api, ahead)
                if ahead_name not in ("air", "cave_air", "void_air", ""):
                    jump = True     # one block in the way: hop over it
            self._control(forward=True, sprint=not jump, jump=jump,
                          yaw=yaw, ms=STEP_MS, wait=True)
        return _failed("move_timeout", "did not arrive in time")

    def _ahead_cell(self, pos, yaw, *, steps=1):
        rad = math.radians(yaw)
        dx = -math.sin(rad)
        dz = math.cos(rad)
        return [int(round(pos[0] + dx * steps)),
                int(round(pos[1])),
                int(round(pos[2] + dz * steps))]

    def _unstuck(self, pos, target):
        """Dig the blocker, else bridge, else side-step.  None = keep going."""
        yaw = yaw_to(pos, target)
        ahead = self._ahead_cell(pos, yaw)
        beyond = self._ahead_cell(pos, yaw, steps=2)
        if ahead is None or beyond is None:
            return None
        ahead_name = _block(self.api, ahead)
        beyond_name = _block(self.api, beyond)
        # 1) dig the obstacle in front (if it drops something)
        if ahead_name not in ("air", "cave_air", "void_air", ""):
            counts = self._counts()
            if can_drop(beyond_name, counts):
                out = self.dig(beyond)
                if out.get("status") == "success":
                    return None
            out = self.dig(ahead)
            if out.get("status") == "success":
                return None
        # 2) bridge over a pit
        if ahead_name in ("air", "cave_air", "void_air"):
            counts = self._counts()
            material = resource.best_stack_block(_Snapshot(self.r))
            if material:
                self._call("place", {"item": material, "pos": ahead})
                return None
        # 3) side-step
        self._control(left=True, ms=STEP_MS, wait=True)
        return None

    def _counts(self) -> dict:
        try:
            inv = self.api.observe("inventory", None) or {}
            counts = inv.get("counts") or {}
            if counts:
                return counts
            out = {}
            for item in inv.get("items") or []:
                name = item.get("name")
                if name:
                    out[name] = int(item.get("count", item.get("amount", 1)) or 1)
            return out
        except Exception:  # noqa: BLE001
            return {}

    # -- digging --------------------------------------------------------
    def dig(self, pos, *, max_s=DIG_TIMEOUT_S) -> dict:
        pos = [int(v) for v in pos]
        name = _block(self.api, pos)
        if name in ("air", "cave_air", "void_air"):
            return {"status": "success", "result": {"already_air": True}}
        counts = self._counts()
        if not can_drop(name, counts):
            return _failed("wrong_tool", f"cannot get a drop from {name}")
        deadline = self.r.clock() + max_s
        # get inside reach first (dig reach = 3)
        here = self._pos()
        if here is not None and dist(here, pos) > DIG_REACH:
            out = self.move_to(_near(pos, DIG_REACH - 0.6),
                               timeout_s=min(8.0, max_s))
            if out.get("status") != "success":
                return _failed("too_far", f"cannot reach {pos}")
        while self.r.clock() < deadline:
            here = self._pos()
            if here is None:
                return _failed("no_position", "status has no position")
            yaw = yaw_to_centre(here, pos)
            pitch = pitch_to(here, pos)
            self._control(hit=True, yaw=yaw, pitch=pitch,
                          hit_interval_ms=200, ms=HIT_MS, wait=True)
            # success test: once per second, the block must be air
            if self.r.clock() + 1.0 < deadline:
                self.r.sleep(1.0)
            if _block(self.api, pos) in ("air", "cave_air", "void_air"):
                self._pickup(pos)
                return {"status": "success",
                        "result": {"dug": name, "pos": pos}}
        return _failed("dig_timeout", f"{name} at {pos} still there")

    def _pickup(self, pos):
        """Walk onto the block we just broke so the drop is collected."""
        try:
            here = self._pos()
            if here is not None and dist(here, pos) > 1.0:
                self.move_to([pos[0], pos[1], pos[2]], timeout_s=2.0)
        except Exception:  # noqa: BLE001
            pass


def _near(target, radius):
    """A standing point this close to the target block."""
    x, y, z = (int(v) for v in target)
    return [x, y, z]


def _failed(code, message):
    return {"status": "failed",
            "error": {"code": code, "message": message}}


class _Snapshot:
    """Tiny snapshot shim so resource.best_stack_block can read counts."""

    def __init__(self, runner):
        self.data = {}
        try:
            inv = runner.api.observe("inventory", None) or {}
            counts = inv.get("counts") or {}
            if not counts:
                for item in inv.get("items") or []:
                    name = item.get("name")
                    if name:
                        counts[name] = int(item.get("count",
                                                     item.get("amount", 1)) or 1)
            self.data = {"inventory": {"counts": counts}}
        except Exception:  # noqa: BLE001
            self.data = {"inventory": {"counts": {}}}
