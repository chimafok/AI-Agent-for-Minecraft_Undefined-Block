"""Pure-control navigation and digging.

Replaces the server-side ``move_to`` / ``dig`` actions with raw control keys
(``POST /control``: forward/back/left/right/jump/sneak/sprint/yaw/pitch/hit).

Route planning (user spec):
  * three strategies are evaluated in parallel: WALK (detour), DIG (dig through
    the blockers) and BRIDGE (place blocks over the gap);
  * each returns a cost, the cheapest feasible one is executed;
  * bridge cost = blocks placed + blocks that must be dug to top up the
    inventory (e.g. bridge 6, carry 3 -> dig 3 -> cost 6 + 3 = 9 with the
    default cost of 1 per block);
  * ``stack_score`` adjusts the material cost per block type;
  * if the target cell is air, the nearest non-air cell is used, preferring
    straight DOWN (user rule).

Digging (user spec):
  * only blocks within 3 blocks; walk closer first, dig the blocker in between
    when unreachable;
  * 10s timeout, scaled by block hardness;
  * success = the block becomes air, checked once per second;
  * refuse blocks that cannot produce a drop with the current tools.
"""
from __future__ import annotations

import math
from concurrent.futures import ThreadPoolExecutor

from . import resource
from .block_shapes import SOLID

# --- constants ------------------------------------------------------------
EYE_HEIGHT = 1.62
ARRIVE_DIST = 1.0          # arrival tolerance (0.5 missed real arrivals)
DIG_REACH = 3.0            # only blocks within 3 blocks are diggable
DIG_TIMEOUT_S = 10.0       # hard timeout for one block
STEP_MS = 400              # one control step (sprint: ~1.7 blocks; 500 overshoots)
HIT_MS = 400               # one dig burst
STUCK_ROUNDS = 3
STUCK_DIST = 0.15
# Water is passable (swim); only lava/fire/powder snow are fatal.  Treating
# water as a wall made a valley lake block every route between two hills.
DANGER_BLOCKS = ("lava", "flowing_lava", "fire", "magma_block", "powder_snow")
AIR = ("air", "cave_air", "void_air", "")

# cost weights (default 1 each, as specified)
WALK_COST = 1.0
PLACE_COST = 1.0
DIG_COST = 1.0


# --- geometry -------------------------------------------------------------

def yaw_to(src, dst) -> float:
    dx = float(dst[0]) - float(src[0])
    dz = float(dst[2]) - float(src[2])
    return math.degrees(math.atan2(-dx, dz))


def pitch_to(src, dst, *, eye=EYE_HEIGHT) -> float:
    """mineflayer lookAt convention: negative pitch looks down."""
    dx = (float(dst[0]) + 0.5) - float(src[0])
    dy = (float(dst[1]) + 0.5) - (float(src[1]) + eye)
    dz = (float(dst[2]) + 0.5) - float(src[2])
    horiz = math.sqrt(dx * dx + dz * dz)
    return math.degrees(math.atan2(dy, horiz))


def look_angles(src, dst, *, eye=EYE_HEIGHT):
    """mineflayer yaw/pitch (RADIANS) to look from the bot at a block.

    Verified against the live /look response:
      bot (-64.5,72,-1306.7) target (-64,71,-1306)
      formula -> yaw -2.446, pitch -0.937
      /look   -> yaw -2.434, pitch -0.948
    yaw 0 faces -Z; pitch negative looks down.
    """
    dx = (float(dst[0]) + 0.5) - float(src[0])
    dy = (float(dst[1]) + 0.5) - (float(src[1]) + eye)
    dz = (float(dst[2]) + 0.5) - float(src[2])
    horiz = math.sqrt(dx * dx + dz * dz)
    yaw = math.atan2(-dx, -dz)
    pitch = math.atan2(dy, horiz) if horiz > 1e-6 else 0.0
    return yaw, pitch


# Blocks a line of sight passes through.
TRANSPARENT = ("air", "cave_air", "void_air", "water", "flowing_water",
               "tall_grass", "short_grass", "grass", "fern", "large_fern",
               "dead_bush", "leaves", "oak_leaves", "birch_leaves",
               "spruce_leaves", "jungle_leaves", "acacia_leaves",
               "dark_oak_leaves", "mangrove_leaves", "cherry_leaves",
               "pale_oak_leaves", "torch", "wall_torch", "vine",
               "redstone_wire", "rail", "ladder", "seagrass", "kelp",
               "sugar_cane", "bamboo", "snow")


def line_of_sight(api, src, target, *, eye=EYE_HEIGHT, step=0.25):
    """Can we see the target block?  Returns (visible, blocker_cell).

    Walks the ray from the eyes to the block centre.  Anything solid on the
    way blocks the dig (the server would refuse it too); the caller digs that
    blocker first.
    """
    tx, ty, tz = (int(v) for v in target)
    ex = float(src[0])
    ey = float(src[1]) + eye
    ez = float(src[2])
    cx = tx + 0.5
    cy = ty + 0.5
    cz = tz + 0.5
    length = math.sqrt((cx - ex) ** 2 + (cy - ey) ** 2 + (cz - ez) ** 2)
    steps = max(1, int(length / step))
    for i in range(1, steps + 1):
        t = i / steps
        x = ex + (cx - ex) * t
        y = ey + (cy - ey) * t
        z = ez + (cz - ez) * t
        cell = (int(math.floor(x)), int(math.floor(y)), int(math.floor(z)))
        if cell == (tx, ty, tz):
            continue
        try:
            name = str((api.observe("get_block",
                                    {"pos": list(cell)}) or {})
                       .get("name") or "")
        except Exception:  # noqa: BLE001
            continue
        if name in SOLID:
            return False, list(cell)
    return True, None


def dist(a, b) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2
                     + (a[2] - b[2]) ** 2)


def dist_h(a, b) -> float:
    return math.sqrt((a[0] - b[0]) ** 2 + (a[2] - b[2]) ** 2)


def _name(api, cell) -> str:
    try:
        return str((api.observe("get_block", {"pos": list(cell)}) or {})
                   .get("name") or "")
    except Exception:  # noqa: BLE001
        return ""


def standing_ok(api, cell) -> bool:
    """Can the bot stand here?  Feet and head air, support below.

    A teleport-style target can be inside a hill (or a cave floor): being able
    to *stand* there is what "arrived" means, not merely being near the cell.
    """
    x, y, z = (int(v) for v in cell)
    feet = _name(api, [x, y, z])
    head = _name(api, [x, y + 1, z])
    below = _name(api, [x, y - 1, z])
    # feet/head must have no solid block; the floor must BE solid
    return (feet not in SOLID and head not in SOLID
            and below in SOLID and below not in WATER_HARD)


WATER_HARD = ("water", "flowing_water")


def _nearest_ground_toward(api, water_cell, from_pos, *, steps=24):
    """Walk from the water cell towards the bot, return the nearest standable
    ground (water is not a valid landing spot)."""
    if from_pos is None:
        return None
    wx, wy, wz = (int(v) for v in water_cell)
    fx, fy, fz = (float(v) for v in from_pos)
    for i in range(1, steps + 1):
        t = i / float(steps)
        x = int(round(wx + (fx - wx) * t))
        z = int(round(wz + (fz - wz) * t))
        # the ground next to the water is at/below the water surface
        for dy in range(0, -4, -1):
            cand = [x, wy + dy, z]
            name = _name(api, [x, wy + dy - 1, z])
            if (name not in AIR and name not in WATER_HARD
                    and standing_ok(api, cand)):
                return cand
    return None


def resolve_target(api, target, from_pos=None) -> tuple | None:
    """Resolve a target to a standable cell.

    Returns (cell, need_carve):
      * standable          -> (cell, False)
      * solid / buried     -> (cell, True)   caller digs the cell (and above)
      * air without floor  -> nearest standable below, else (cell, True)
    """
    cell = [int(v) for v in target]
    feet_name0 = _name(api, cell)
    below0 = _name(api, [cell[0], cell[1] - 1, cell[2]])
    if feet_name0 in WATER_HARD or below0 in WATER_HARD:
        # no standing in/on water: use the nearest real ground on our side
        ground = _nearest_ground_toward(api, cell, from_pos)
        if ground is not None:
            return ground, False
    if standing_ok(api, cell):
        return cell, False
    x, y, z = cell
    feet_name = _name(api, cell)
    below_name = _name(api, [x, y - 1, z])
    if feet_name not in AIR:
        # solid target: usually the ground surface - stand on top of it
        for up in (1, 2, 3):
            cand = [x, y + up, z]
            if standing_ok(api, cand):
                return cand, False
        return cell, True               # truly buried: dig it out
    # the cell itself is air: honour the requested Y exactly
    if below_name in SOLID:
        return cell, False              # already standable right here
    # air with no floor: this is a shaft the user asked for -> carve it
    return cell, True
    # air but no floor: look down for a standable cell
    for dy in range(1, 6):
        cand = [x, y - dy, z]
        if standing_ok(api, cand):
            return cand, False
    # nothing standable below: carve a spot here (need floor below, so try
    # one block down first - if the floor is air this becomes a bridge job)
    for dy in range(1, 4):
        cand = [x, y - dy, z]
        if _name(api, [x, y - dy - 1, z]) not in AIR:
            return cand, True
    return cell, True


# --- walking routes -------------------------------------------------------

def _axis_offsets(dx: int, dz: int) -> list[tuple[int, int]]:
    return [(1, 0)] * max(0, dx) + [(-1, 0)] * max(0, -dx) \
        + [(0, 1)] * max(0, dz) + [(0, -1)] * max(0, -dz)


def path_candidates(start, target, *, lateral=(0, 3, -3, 6, -6, 10, -10, 15, -15, 20, -20, 30, -30)) -> list[list]:
    """Candidate detour routes (straight first, then sideways shifts)."""
    sx, sy, sz = (int(v) for v in start)
    tx, ty, tz = (int(v) for v in target)
    routes = []
    seen = set()
    for off in lateral:
        for axis in ("x", "z"):
            mid_x, mid_z = sx, sz
            if axis == "x":
                mid_x = sx + off
            else:
                mid_z = sz + off
            waypoints = [(mid_x, sy, mid_z)]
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
    """Danger reason when any sampled cell is unsafe, else None."""
    prev = start
    for wp in route:
        steps = max(abs(int(wp[0]) - int(prev[0])),
                    abs(int(wp[2]) - int(prev[2])))
        for i in range(1, steps + 1):
            x = int(round(prev[0] + (wp[0] - prev[0]) * i / steps))
            z = int(round(prev[2] + (wp[2] - prev[2]) * i / steps))
            y = int(wp[1])
            for dy in (0, 1):
                cell = [x, y + dy, z]
                try:
                    name = str((api.observe("get_block", {"pos": cell}) or {})
                               .get("name") or "")
                except Exception:  # noqa: BLE001
                    name = ""
                if name in DANGER_BLOCKS:
                    return f"{name} at {cell}"
                if dy == 0 and name in AIR:
                    try:
                        below = str((api.observe("get_block",
                                                 {"pos": [x, y - 1, z]}) or {})
                                    .get("name") or "")
                        below2 = str((api.observe("get_block",
                                                  {"pos": [x, y - 2, z]}) or {})
                                     .get("name") or "")
                    except Exception:  # noqa: BLE001
                        below = below2 = ""
                    if below in AIR and below2 in AIR:
                        return f"pit at {cell}"
        prev = wp
    return None


# --- cost model -----------------------------------------------------------

UNBREAKABLE = ("bedrock", "barrier", "command_block", "structure_block",
               "end_portal_frame", "end_portal", "nether_portal", "obsidian_x")


def dig_block_cost(name: str, counts: dict) -> float:
    """Cost of digging one block.  inf = cannot drop with current tools."""
    if name in AIR:
        return 0.0
    if name in UNBREAKABLE:
        return float("inf")
    if not resource.can_mine(name, counts):
        return float("inf")
    hardness = resource.HARDNESS.get(name, 3.0)
    return DIG_COST * (1.0 + hardness * 0.25)


def material_cost(name: str, counts: dict) -> float:
    """Cost of spending one block of ``name`` from the inventory.

    ``stack_score`` already says which blocks are cheap to spend; the inverse
    of its score (clamped) is used as the multiplier.
    """
    try:
        score = resource.stack_score(name, counts)
    except Exception:  # noqa: BLE001
        score = 0.0
    return PLACE_COST * max(0.5, 2.0 - score / 20.0)


def walk_plan_cost(route) -> float:
    length = 0.0
    prev = route[0]
    for wp in route[1:]:
        length += dist_h(prev, wp)
        prev = wp
    return length * WALK_COST


def _line_cells(start, target):
    """Cells to traverse on the WALKING layer (start.y), ignoring vertical."""
    sx, sy, sz = (int(round(v)) for v in start)
    tx, _ty, tz = (int(round(v)) for v in target)
    ty = sy                      # walking layer: the bot's feet
    steps = max(abs(tx - sx), abs(tz - sz))
    cells = []
    for i in range(1, steps + 1):
        x = int(round(sx + (tx - sx) * i / steps))
        z = int(round(sz + (tz - sz) * i / steps))
        cells.append([x, ty, z])
    return cells


def _probe(api, cell) -> str:
    try:
        return str((api.observe("get_block", {"pos": list(cell)}) or {})
                   .get("name") or "")
    except Exception:  # noqa: BLE001
        return ""


def dig_plan(api, start, target, counts):
    """Dig a straight passage.  Returns (cost, cells_to_dig) or inf.

    Cost = digging + walking the same distance (a passage still has to be
    walked).  A pit on the route is not fixable by digging: return inf and let
    the bridge plan handle it.
    """
    cells = _line_cells(start, target)
    to_dig = []
    cost = len(cells) * WALK_COST
    for cell in cells:
        foot_below = _probe(api, [cell[0], cell[1] - 1, cell[2]])
        if foot_below in AIR:
            return float("inf"), []          # pit: digging cannot fix it
        for dy in (0, 1):
            c = [cell[0], cell[1] + dy, cell[2]]
            name = _probe(api, c)
            if name in AIR:
                continue
            if name in DANGER_BLOCKS:
                return float("inf"), []
            c_cost = dig_block_cost(name, counts)
            if c_cost == float("inf"):
                return float("inf"), []
            cost += c_cost
            to_dig.append(c)
    return cost, to_dig


def bridge_plan(api, start, target, counts):
    """Place blocks over a gap.  Returns (cost, cells_to_place) or inf."""
    cells = _line_cells(start, target)
    to_place = []
    for cell in cells:
        foot = [cell[0], cell[1] - 1, cell[2]]
        foot_name = _probe(api, foot)
        if foot_name in AIR:
            to_place.append(foot)
        if not to_place and _probe(api, cell) in DANGER_BLOCKS:
            return float("inf"), []
    if not to_place:
        return float("inf"), []
    material = placeable_material(counts)
    if material is None:
        return float("inf"), []
    have = int(counts.get(material, 0) or 0)
    placed = len(to_place)
    shortfall = max(0, placed - have)
    # each shortfall block must be dug somewhere: cost it with the cheapest
    # diggable block we can see (default 1.0 per block as specified)
    dig_cost = min(
        (dig_block_cost(n, counts) for n in ("dirt", "gravel", "sand",
                                             "grass_block", "stone")
         if dig_block_cost(n, counts) != float("inf")),
        default=DIG_COST)
    cost = (placed * material_cost(material, counts)
            + shortfall * dig_cost
            + len(cells) * WALK_COST)
    return cost, to_place


class _CountsSnapshot:
    """Snapshot shim for resource.best_stack_block / stack_score."""

    def __init__(self, counts):
        self.data = {"inventory": {"counts": dict(counts or {})},
                     "blocks": []}
        self.world_model = None
        self.board = None


def walk_plan(api, start, target, *, max_check=12):
    """Cheapest safe detour route: (cost, route) or inf."""
    best_cost, best_route = float("inf"), None
    for route in path_candidates(start, target)[:max_check]:
        reason = scan_path(api, start, route)
        if reason is not None:
            continue
        cost = walk_plan_cost(route)
        if cost < best_cost:
            best_cost, best_route = cost, route
    return best_cost, best_route


# --- the parallel planner -------------------------------------------------

def plan_route(api, start, target, counts, *, timeout_s=6.0):
    """Evaluate WALK / DIG / BRIDGE in parallel, return the cheapest feasible.

    The three strategies probe the world independently (that is the "three
    lines run in parallel" requirement); the one with the lowest cost wins,
    and ties go to whichever finished first.
    """
    start = [float(v) for v in start]
    target = [int(v) for v in target]
    with ThreadPoolExecutor(max_workers=3) as pool:
        f_walk = pool.submit(walk_plan, api, start, target)
        f_dig = pool.submit(dig_plan, api, start, target, counts)
        f_bridge = pool.submit(bridge_plan, api, start, target, counts)
        results = []
        for name, fut in (("walk", f_walk), ("dig", f_dig),
                          ("bridge", f_bridge)):
            try:
                cost, payload = fut.result(timeout=timeout_s)
            except Exception:  # noqa: BLE001
                continue
            if cost == float("inf") or cost is None:
                continue
            results.append((cost, name, payload))
    if not results:
        return None
    # cheapest first; on a tie prefer the strategy that needs no edits to the
    # world (walk > dig > bridge)
    priority = {"walk": 0, "dig": 1, "bridge": 2}
    results.sort(key=lambda item: (item[0], priority.get(item[1], 9)))
    cost, name, payload = results[0]
    return {"strategy": name, "cost": cost, "payload": payload}


# --- digging helpers ------------------------------------------------------

def can_drop(block_name: str, counts: dict) -> bool:
    if block_name in AIR or not block_name:
        return False
    return resource.can_mine(block_name, counts)


def _block(api, cell) -> str:
    return _probe(api, cell)


# Only real building blocks may be used as bridge/stair material.  Items like
# wheat_seeds, sticks or tools pass stack_score but "place" would plant/use
# them instead of putting a block down (the "squatting with seeds" bug).
_PLACEABLE = {
    "dirt", "coarse_dirt", "rooted_dirt", "podzol", "grass_block",
    "cobblestone", "stone", "cobbled_deepslate", "deepslate", "gravel",
    "sand", "red_sand", "sandstone", "clay", "mud", "packed_mud",
    "oak_planks", "birch_planks", "spruce_planks", "jungle_planks",
    "acacia_planks", "dark_oak_planks", "mangrove_planks",
    "cherry_planks", "pale_oak_planks",
    "oak_log", "birch_log", "spruce_log", "jungle_log", "acacia_log",
    "dark_oak_log", "mangrove_log", "cherry_log",
    "netherrack", "basalt", "blackstone", "tuff", "calcite", "andesite",
    "diorite", "granite", "end_stone", "terracotta",
}


def placeable_material(counts: dict) -> str | None:
    """Best real block we can place; seeds/items are never bridge material."""
    best, best_score = None, 0.0
    for name, amount in (counts or {}).items():
        if int(amount or 0) <= 0 or name not in _PLACEABLE:
            continue
        score = resource.stack_score(name, counts)
        if score > best_score:
            best, best_score = name, score
    return best


# --- the controller used by ActionRunner ----------------------------------

class Controller:
    """Runs control-key navigation/digging through an ActionRunner."""

    def __init__(self, runner):
        self.r = runner
        self.api = runner.api
        self._in_move = False
        self._walker_obj = None

    def _walker(self):
        if self._walker_obj is None:
            from .path_planner import Walker
            self._walker_obj = Walker(self.api)
        return self._walker_obj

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

    YAW_DEAD_ZONE = 0.45      # ~26 degrees: keep the current heading
    WALK_SPEED = 4.3          # blocks/second (recalibrated on first use)
    _speed_measured = False

    def _measure_walk_speed(self) -> float:
        """Measure blocks/second once with a 400 ms straight hold."""
        if self._speed_measured:
            return self.WALK_SPEED
        here = self._pos()
        if here is None:
            return self.WALK_SPEED
        yaw = self._eye_yaw()
        self._control(forward=True, yaw=yaw, pitch=0.0, ms=400, wait=True)
        after = self._pos()
        if after is not None:
            d = math.hypot(after[0] - here[0], after[2] - here[2])
            measured = d / 0.4
            if 2.0 < measured < 8.0:
                self.WALK_SPEED = measured
                self._speed_measured = True
        return self.WALK_SPEED

    def _walk_exact(self, dx: float, dz: float, *, max_err=0.55) -> bool:
        """One control call: hold forward for distance/speed.  No correction.

        User rule: accept the outcome, never turn around to fix a small error.
        """
        if abs(dx) < 1e-6 and abs(dz) < 1e-6:
            return True
        speed = self._measure_walk_speed()
        dist = math.hypot(dx, dz)
        yaw = math.atan2(-dx, -dz)
        ms = int(max(60, min(2500, dist / speed * 1000)))
        self._control(forward=True, yaw=yaw, pitch=0.0, ms=ms, wait=True)
        return True
    def _aim_args(self, target, *, level=False):
        """yaw/pitch (radians) toward the target, with a smoothing dead zone.

        Without the dead zone every 250 ms step re-aimed at the next cell
        centre and the head visibly whipped around.  ``level=True`` keeps the
        pitch horizontal (walking looks ahead, not at the floor).
        """
        here = self._pos()
        if here is None:
            return {}
        yaw, pitch = look_angles(here, target)
        if level:
            pitch = 0.0
        try:
            current = float(self._status().get("yaw"))
        except (TypeError, ValueError):
            current = None
        if current is not None:
            diff = (yaw - current + math.pi) % (2 * math.pi) - math.pi
            if abs(diff) < self.YAW_DEAD_ZONE:
                yaw = current              # already close: do not twitch
        return {"yaw": yaw, "pitch": pitch}

    def _look_at(self, target):
        """Aim at a block with /look (coordinates).

        control {yaw,pitch} alone is rejected by the API - it needs at least
        one key ("bad_args: set at least one of forward/.../hit"), which made
        every aim silently fail and the bot walk along a stale heading (that
        is how z drifted 70 blocks).  /look takes no action lock.
        """
        x = float(target[0]) + 0.5
        y = float(target[1]) + 0.5
        z = float(target[2]) + 0.5
        return self._call("look", {"x": x, "y": y, "z": z})

    def _walk(self, target, *, jump=False, sprint=True, aim=None):
        """One control step toward the target: aim and move in one call.

        Jump rules (verified on the server): the bot clears exactly ONE block.
        A two-block wall must be routed around (or bridged), never hopped at -
        that caused the "hopping at the hill foot" loop.  A jump also needs
        enough airtime, so it holds longer than a normal step.
        """
        args = self._aim_args(target, level=not jump)
        if not args:
            return {"status": "failed", "error": {"code": "no_position"}}
        if jump and not self._can_jump_here(target):
            return _failed("cannot_jump",
                           f"step at {target} is higher than one block")
        if jump:
            here = self._pos()
            if here is not None:
                tx, ty, tz = (int(round(v)) for v in target)
                gap = math.hypot(tx - here[0], tz - here[2])
                if gap < 0.9:
                    # a wall, not a gap: hopping in place will not work.  Let
                    # the caller detour/climb instead of faking a run-up.
                    return _failed("wall_too_close",
                                   "step needs climbing, not a hop")
        return self._control(forward=True, sprint=sprint and not jump,
                             jump=jump, ms=520 if jump else STEP_MS,
                             wait=True, **args)

    def _can_jump_here(self, target) -> bool:
        """True when the step to the destination cell is at most 1 block up.

        ``target`` is "one above the destination cell" (the aim point), so the
        destination floor is target[1] - 1.
        """
        here = self._pos()
        if here is None:
            return False
        hy = int(round(here[1]))
        tx, ty, tz = (int(round(v)) for v in target)
        dest_y = ty - 1
        if dest_y - hy > 1:
            return False            # too high to jump
        if _name(self.api, [tx, dest_y, tz]) not in AIR:
            return False            # destination blocked
        if _name(self.api, [tx, dest_y + 1, tz]) not in AIR:
            return False            # no headroom at the landing cell
        return True

    def _eye_yaw(self) -> float:
        """Current yaw in radians (mineflayer), 0 when unknown."""
        yaw = self._status().get("yaw")
        try:
            return float(yaw)
        except (TypeError, ValueError):
            return 0.0

    def _side_step(self, pos, target):
        """One short step perpendicular to the target direction."""
        here = self._pos()
        if here is None:
            return
        # strafe left/right relative to the current aim
        self._look_at([target[0], target[1] + 1, target[2]])
        self._control(left=True, ms=STEP_MS, wait=True)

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
                    out[name] = int(item.get("count",
                                             item.get("amount", 1)) or 1)
            return out
        except Exception:  # noqa: BLE001
            return {}

    # -- movement -------------------------------------------------------
    def move_to(self, target, *, timeout_s=None) -> dict:
        """Walk to the target in a closed loop, always facing it.

        No waypoint list: every round re-aims at the final target so the net
        displacement is exactly (target - start) - the waypoint planner drifted
        off to +X/+Z after side-steps, which is what sent the bot the wrong way.
        Obstacles are handled by _unstuck (dig/bridge/side-step).
        """
        if self._in_move:
            return _failed("busy", "move_to already running")
        self._in_move = True
        try:
            return self._move_to_inner(target, timeout_s)
        finally:
            self._in_move = False

    def _move_to_inner(self, target, timeout_s):
        pos = self._pos()
        if pos is None:
            return _failed("no_position", "status has no position")
        resolved = resolve_target(self.api, target, self._pos())
        if resolved is None:
            return _failed("no_target", f"no standable cell near {target}")
        real, need_carve = resolved
        if need_carve:
            # decided up front: the destination cannot be stood in yet, so plan
            # to the top of it, dig down, and only then walk in
            self._carve_to_stand(real)
            resolved = resolve_target(self.api, target, self._pos()) or (real, False)
            real, need_carve = resolved
            if need_carve:
                return _failed("unreachable",
                               f"cannot make {real} standable")
        if timeout_s is None:
            timeout_s = 3.0 + dist_h(pos, real) * 0.45
        deadline = self.r.clock() + timeout_s
        walker = self._walker()
        walker.invalidate()
        replans = 0
        # If we are dropping (fell off a ledge), wait until we land: planning
        # or digging mid-air does nothing (0 digs, tunnel_timeout).
        last_y = None
        settle = 0
        while self.r.clock() < deadline and settle < 12:
            if self._stop_requested():
                return _failed("stopped", "operator stop")
            pos = self._pos()
            if pos is None:
                break
            y = float(pos[1])
            if last_y is not None and y < last_y - 0.4:
                settle += 1
                self.r.sleep(0.3)
                last_y = y
                continue
            break
        while self.r.clock() < deadline:
            if self._stop_requested():
                return _failed("stopped", "operator stop")
            pos = self._pos()
            if pos is None:
                return _failed("no_position", "status has no position")
            if abs(int(pos[1]) - int(real[1])) <= 1:
                gap_x = real[0] - pos[0]
                gap_z = real[2] - pos[2]
                if 0.55 < math.hypot(gap_x, gap_z) <= 4.0:
                    # close the last few blocks exactly, no per-cell probing
                    self._walk_exact(gap_x, gap_z)
                    pos = self._pos() or pos
                if dist_h(pos, real) <= ARRIVE_DIST:
                    return {"status": "success",
                            "result": {"arrived": True, "replans": replans}}
            # PLAN THE WHOLE ROUTE FIRST (standable cells only)
            # user algorithm first: greedy one-cell probe toward the goal.
            # It guarantees sum(dx)=dX etc. and never makes big loops.
            from .path_planner import plan_greedy, plan_hybrid
            # user design: A* rough route first, then greedy validates/fixes it
            path = plan_hybrid(walker, pos, real)
            if path is None or len(path) < 2:
                path = plan_greedy(walker, pos, real)
            if path is None or len(path) < 2:
                path = walker.plan(pos, real)
            if not path or len(path) < 2:
                # user rule: down is jumpable, up must be BUILT.  Try stacking
                # blocks first when the target is above us, then tunnel.
                if int(real[1]) > int(round(pos[1])):
                    up = self._bridge_up(real, deadline)
                    if up.get("status") == "success":
                        return up
                if int(real[1]) >= int(round(pos[1])) - 1:
                    # only at/above our level: scaffold bridges the gaps.
                    # A LOWER goal must NOT be scaffolded: placing blocks
                    # under the next step would fill the very shaft we need
                    # to descend through.
                    sc = self._scaffold_walk(real, min(deadline,
                                                       self.r.clock() + 25.0))
                    if sc.get("status") == "success":
                        return sc
                # surface goal: detour instead of digging a tunnel
                self._control(left=True, ms=STEP_MS, wait=True)
                walker.invalidate()
                continue
            replanned = False
            for idx in range(1, len(path)):
                if self._stop_requested():
                    return _failed("stopped", "operator stop")
                nxt = path[idx]
                if not walker.standable(nxt) or walker.is_blocked(nxt):
                    replanned = True
                    break
                res = self._exec_step(nxt, aim=[real[0],
                                                     real[1] + 1, real[2]])
                if res == "stopped":
                    return _failed("stopped", "operator stop")
                if res != "ok":
                    # report the failure back to the planner: blacklist the
                    # cell so the next plan routes around it
                    walker.block(nxt)
                    replanned = True
                    break
            if replanned:
                replans += 1
                walker.invalidate()
                continue
        pos = self._pos()
        short = dist_h(pos, real) if pos else -1
        return _failed("move_timeout",
                       f"stopped {short:.1f} blocks short (replans={replans})")

    def _bridge_up(self, target, deadline) -> dict:
        """Climb by placing blocks under the bot (up must be built, not jumped).

        Each round: place a block on the cell ahead/under the feet, hop onto
        it (+1 y), repeat until the target level is reached.  Needs material
        and 6-face support for the placed block.
        """
        placed = 0
        while self.r.clock() < deadline:
            if self._stop_requested():
                return _failed("stopped", "operator stop")
            pos = self._pos()
            if pos is None:
                return _failed("no_position", "status has no position")
            here_y = int(round(pos[1]))
            if here_y >= int(target[1]) - 1 and dist_h(pos, target) <= 2.5:
                return {"status": "success",
                        "result": {"arrived": True, "bridged": placed}}
            counts = self._counts()
            material = placeable_material(counts)
            if not material:
                return _failed("no_material",
                               f"cannot climb without blocks (at y={here_y})")
            yaw = look_angles(pos, [target[0], here_y + 1.6, target[2]])[0]
            dx = int(round(-math.sin(yaw)))
            dz = int(round(-math.cos(yaw)))
            hx, hy, hz = (int(round(v)) for v in pos)
            # try: block under our feet first (pillar up), then ahead
            for cell in ([hx, hy - 1, hz], [hx + dx, hy - 1, hz + dz]):
                if _name(self.api, cell) not in AIR:
                    continue
                if not resource.has_placement_support(
                        lambda c: _block(self.api, c), cell):
                    continue
                res = self._call("place", {"item": material, "pos": cell})
                if res.get("status") == "success":
                    placed += 1
                    break
            else:
                return _failed("bridge_blocked",
                               f"no support to place a block at y={here_y}")
            # hop up one block
            self._look_at([hx, hy + 2, hz])
            self._control(forward=True, jump=True, ms=520, wait=True)
        return _failed("bridge_timeout", f"stacked {placed} blocks, still short")

    def _tunnel_to(self, target, deadline) -> dict:
        """Dig a 2-high walkable tunnel to the target.

        Two strategies (user spec):
          A. target below: align X/Z at the current level first, then dig the
             floor down cell by cell (vertical shaft/staircase);
          B. target at/above this level: dig straight through at this Y
             (horizontal bore) and only at the end climb to the target Y.
        Every step keeps the bore 2 blocks high and a floor under the next
        cell, so the bot can always walk it.
        """
        ty = int(target[1])
        digs = 0
        last_y = None
        settle = 0
        while self.r.clock() < deadline and settle < 12:
            if self._stop_requested():
                return _failed("stopped", "operator stop")
            pos = self._pos()
            if pos is None:
                break
            y = float(pos[1])
            if last_y is not None and y < last_y - 0.4:
                settle += 1
                self.r.sleep(0.3)
                last_y = y
                continue
            break
        for _ in range(64):
            if self.r.clock() >= deadline:
                return _failed("tunnel_timeout",
                               f"{digs} blocks dug, not there yet")
            if self._stop_requested():
                return _failed("stopped", "operator stop")
            pos = self._pos()
            if pos is None:
                return _failed("no_position", "status has no position")
            tx, _, tz = (int(round(v)) for v in target)
            px, py, pz = (int(round(v)) for v in pos)
            if abs(tx - px) <= 1 and abs(tz - pz) <= 1 and abs(ty - py) <= 1:
                return {"status": "success",
                        "result": {"arrived": True, "tunnel_digs": digs}}
            yaw = look_angles(pos, [tx, ty + 1, tz])[0]
            dx = int(round(-math.sin(yaw)))
            dz = int(round(-math.cos(yaw)))
            descending = ty < py - 1
            if descending:
                # strategy A: X/Z first at the current level, then dig down
                step_y = py - 1
            else:
                # strategy B: horizontal bore at this Y
                step_y = py
            feet = [px + dx, step_y, pz + dz]
            head = [px + dx, step_y + 1, pz + dz]
            top = [px + dx, step_y + 2, pz + dz]
            cleared = True
            # climbable bore: clear 3 high so a step can be walked up
            for c in (feet, head, top):
                name = _name(self.api, c)
                if name in AIR:
                    continue
                if name in DANGER_BLOCKS or name in UNBREAKABLE:
                    return _failed("tunnel_blocked",
                                   f"{name} at {c} cannot be dug")
                if not can_drop(name, self._counts()):
                    return _failed("no_tool",
                                   f"cannot dig {name} at {c} (no suitable "
                                   f"tool in the bag)")
                out = self.dig(c, max_s=min(DIG_TIMEOUT_S, 8.0))
                if out.get("status") != "success":
                    cleared = False
                    break
                digs += 1
            if not cleared:
                # blocked: step sideways and try again from a new angle
                self._control(left=True, ms=STEP_MS, wait=True)
                continue
            # keep a floor under the next cell so the bore stays walkable
            floor = [feet[0], feet[1] - 1, feet[2]]
            if _name(self.api, head) not in AIR:
                # second head block still solid: cannot walk in, try sideways
                self._control(left=True, ms=STEP_MS, wait=True)
                continue
            if _name(self.api, floor) in AIR:
                counts = self._counts()
                material = placeable_material(counts)
                if material and resource.has_placement_support(
                        lambda c: _block(self.api, c), floor):
                    self._call("place", {"item": material, "pos": floor})
            # descend by walking into the dug step; ascend with a jump.
            # Several control steps may be needed to actually land on the
            # next cell (the mock and the real bot both move <1 block/step).
            jump = (not descending) and ty > py and ty - py <= 1
            dest = [feet[0], feet[1] + 1, feet[2]]
            # one control step is well under a block; loop until the bot is
            # really standing on the next cell (or give up on this step)
            for _ in range(24):
                here = self._pos()
                if here is None:
                    break
                if dist_h(here, dest) <= 0.6 and abs(
                        int(here[1]) - int(dest[1])) <= 1:
                    break
                self._walk(dest, jump=jump)
                if self._stop_requested():
                    return _failed("stopped", "operator stop")
        return _failed("tunnel_timeout", f"{digs} blocks dug, not there yet")

    def _standable_above(self, cell):
        """Nearest standable cell straight above (x, z), searching upward."""
        x, y, z = (int(v) for v in cell)
        for dy in range(1, 32):
            cand = [x, y + dy, z]
            if standing_ok(self.api, cand):
                return cand
        return None

    def _scaffold_walk(self, target, deadline) -> dict:
        """Wurst-style scaffold: walk toward the target, placing blocks under
        ourselves over every gap (bridge across pits/water while advancing).

        Adapted from Wurst7 ScaffoldWalkHack: the check is "cell below the next
        step is air -> put a block there", repeated each step.  Requires in-hand
        material and 6-face support for the placement.
        """
        placed = 0
        while self.r.clock() < deadline:
            if self._stop_requested():
                return _failed("stopped", "operator stop")
            pos = self._pos()
            if pos is None:
                return _failed("no_position", "status has no position")
            if (dist_h(pos, target) <= ARRIVE_DIST
                    and abs(int(round(pos[1])) - int(target[1])) <= 1):
                return {"status": "success",
                        "result": {"arrived": True, "scaffolded": placed}}
            if int(target[1]) < int(round(pos[1])) - 1:
                # descending target: bridging would seal the way down
                return _failed("need_dig_down",
                               "target is below: quit scaffolding, dig instead")
            hx, hy, hz = (int(round(v)) for v in pos)
            yaw = look_angles(pos, [target[0], hy + 1.6, target[2]])[0]
            dx = int(round(-math.sin(yaw)))
            dz = int(round(-math.cos(yaw)))
            ax, az = hx + dx, hz + dz
            counts = self._counts()
            material = placeable_material(counts)
            if not material:
                return _failed("no_material",
                               f"cannot scaffold without blocks ({placed} placed)")
            # the cell under the next step must exist (a gap = bridge it)
            under = [ax, hy - 1, az]
            if _name(self.api, under) in AIR:
                if resource.has_placement_support(
                        lambda c: _block(self.api, c), under):
                    res = self._call("place", {"item": material, "pos": under})
                    if res.get("status") == "success":
                        placed += 1
                else:
                    # no support for a block there: sidestep and retry
                    self._control(left=True, ms=STEP_MS, wait=True)
                    continue
            self._walk([ax, hy + 1, az])
        return _failed("scaffold_timeout", f"{placed} blocks placed, still short")

    def _stack_and_hop(self, wants_up: bool) -> bool:
        """Get out of a hole / up a wall by placing a block and stepping on it.

        User rule: when a jump is not enough, go around OR stack blocks - never
        sit in the self-dug pit.  Places under the feet first (pillar), then in
        front; returns True when the bot gained a block of height.
        """
        here = self._pos()
        if here is None:
            return False
        hx, hy, hz = (int(round(v)) for v in here)
        counts = self._counts()
        material = placeable_material(counts)
        if not material:
            return False
        # candidate cells: under our feet, in front at floor level
        targets = [[hx, hy - 1, hz]]
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            targets.append([hx + dx, hy - 1, hz + dz])
        for cell in targets:
            if _name(self.api, cell) not in AIR:
                continue
            if not resource.has_placement_support(
                    lambda c: _block(self.api, c), cell):
                continue
            res = self._call("place", {"item": material, "pos": cell})
            if res.get("status") != "success":
                continue
            # step up onto the fresh block
            self._look_at([cell[0], cell[1] + 2, cell[2]])
            self._control(forward=True, jump=True, ms=520, wait=True)
            now = self._pos()
            if now is not None and int(round(now[1])) > hy:
                return True
        return False

    def _exec_step(self, cell, aim=None) -> str:
        """Walk exactly onto ``cell``: flat / one-block hop / drop.

        Returns "ok", "failed" or "stopped".  ``stopped`` must never become a
        blacklist entry: the operator's stop has the highest priority.
        """
        hops = 0
        for _ in range(6):
            if self._stop_requested():
                return "stopped"
            here = self._pos()
            if here is None:
                return "failed"
            if (dist_h(here, cell) <= 0.8
                    and abs(int(round(here[1])) - int(cell[1])) <= 1):
                return "ok"
            hy = int(round(here[1]))
            dy = int(cell[1]) - hy
            if dy > 1:
                return "failed"                 # too high to jump
            if _name(self.api, [cell[0], cell[1], cell[2]]) not in AIR:
                return "failed"                 # cell itself blocked
            jump = dy == 1
            if jump:
                hops += 1
                if hops >= 3:
                    # three hops in place: this wall needs a different route
                    return "failed"
            self._walk([cell[0], cell[1] + 1, cell[2]], jump=jump, aim=aim)
        if self._stop_requested():
            return "stopped"
        here = self._pos()
        if here is None:
            return "failed"
        if (dist_h(here, cell) <= 1.2
                and abs(int(round(here[1])) - int(cell[1])) <= 1):
            return "ok"
        # could not reach the cell: this is a wall.  FRAMEWORK: go around it.
        # Probe both perpendicular directions, nearest standable cell first,
        # walk there as a temporary detour, then the caller continues.
        if self._wall_detour(cell, aim):
            return "ok"
        # could not reach the cell (usually: stuck in a pit we dug ourselves).
        # Stack a block and climb instead of giving up.
        if int(cell[1]) >= int(round(here[1])):
            if self._stack_and_hop(True):
                here = self._pos()
                if here is not None and (dist_h(here, cell) <= 1.2
                                         and abs(int(round(here[1]))
                                                 - int(cell[1])) <= 1):
                    return "ok"
        return "failed"

    def _wall_detour(self, cell, aim=None) -> bool:
        """Walk around a wall: probe perpendicular to the target direction.

        Returns True after relocating the bot to a standable side cell, so the
        planner/executor can retry toward the goal from a new position instead
        of grinding against the same face.
        """
        here = self._pos()
        if here is None:
            return False
        direction = aim or cell
        yaw = look_angles(here, [direction[0], here[1] + 1.6, direction[2]])[0]
        # perpendicular unit vectors
        side_x = -math.cos(yaw)
        side_z = math.sin(yaw)
        hx, hy, hz = (int(round(v)) for v in here)
        for dist in (1, 2, 3):
            for sign in (1, -1):
                nx = hx + int(round(side_x * dist * sign))
                nz = hz + int(round(side_z * dist * sign))
                for dy in (0, 1, -1, -2, -3):
                    cand = [nx, hy + dy, nz]
                    if not self._walker().standable(cand):
                        continue
                    # walk there (straight, short)
                    for _ in range(8):
                        cur = self._pos()
                        if cur is None:
                            return False
                        if (dist_h(cur, cand) <= 1.0
                                and abs(int(round(cur[1])) - int(cand[1])) <= 1):
                            return True
                        self._walk([cand[0], cand[1] + 1, cand[2]],
                                   jump=int(cand[1])
                                   - int(round(cur[1])) >= 1)
                    return False
        return False

    def _carve_to_stand(self, cell):
        """Make an underground target standable: walk above it, then dig down.

        Two explicit stages (user design), no wandering tunnel:
          1. find the standable cell straight above the target and walk there
          2. dig down one step at a time (clear feet+head) until the target Y
        """
        x, y, z = (int(v) for v in cell)
        above = self._standable_above(cell)
        pos = self._pos()
        if above is not None and pos is not None:
            # stage 1: walk to the top of the shaft (A* once, then plain steps)
            for _ in range(2):
                pos = self._pos()
                if pos is None:
                    return
                if (dist_h(pos, above) <= 1.2
                        and abs(int(round(pos[1])) - int(above[1])) <= 1):
                    break
                walker = self._walker()
                walker.invalidate()
                path = walker.plan(pos, above)
                if path:
                    for nxt in path[1:]:
                        if self._stop_requested():
                            return
                        self._exec_step(nxt, aim=[above[0], above[1] + 1,
                                                  above[2]])
                else:
                    # A* disagreed: walk greedily toward the shaft top, cell by
                    # cell, and abort if it cannot get there (never wander)
                    from .path_planner import plan_greedy
                    for _ in range(3):
                        here = self._pos()
                        if here is None:
                            break
                        if dist_h(here, above) <= 1.2:
                            break
                        seg = plan_greedy(walker, here, above)
                        if not seg or len(seg) < 2:
                            break
                        for nxt in seg[1:]:
                            if self._stop_requested():
                                return
                            self._exec_step(nxt, aim=[above[0],
                                                      above[1] + 1,
                                                      above[2]])
                    here = self._pos()
                    if here is None or dist_h(here, above) > 2.5:
                        # not on top of the shaft.  If the target is close and
                        # just buried under ground cover, open it in place.
                        pos2 = self._pos()
                        if (pos2 is not None
                                and dist_h(pos2, cell) <= 4.5):
                            for dy in (2, 1, 0):
                                c = [x, y + dy, z]
                                cname = _name(self.api, c)
                                if cname in AIR:
                                    continue
                                if not can_drop(cname, self._counts()):
                                    return
                                self.dig(c, max_s=DIG_TIMEOUT_S)
                            return
                        return
        # stage 2: dig straight down, clearing the next step each time
        for _ in range(40):
            if self._stop_requested():
                return
            here = self._pos()
            if here is None:
                break
            cur_y = int(round(here[1]))
            if cur_y <= y:
                break
            step_y = cur_y - 1
            # keep the shaft vertical: drift back to the target column first
            drift_x = x - here[0]
            drift_z = z - here[2]
            if math.hypot(drift_x, drift_z) > 0.45:
                self._walk_exact(drift_x, drift_z)
                here = self._pos()
                if here is None:
                    return
                hx, hz = int(round(here[0])), int(round(here[2]))
            else:
                hx, hz = x, z
            cleared = True
            for dy in (0, 1):
                c = [hx, step_y + dy, hz]
                name = _name(self.api, c)
                if name in AIR:
                    continue
                if not can_drop(name, self._counts()):
                    return
                out = self.dig(c, max_s=min(DIG_TIMEOUT_S, 6.0))
                if out.get("status") != "success":
                    cleared = False
                    break
            if not cleared:
                return
            # drop straight into the shaft (no forward walking)
            self._control(jump=True, ms=520, wait=True)
        # final: clear the target cell itself so standing_ok can hold
        for dy in (0, 1):
            c = [x, y + dy, z]
            if _name(self.api, c) in AIR:
                continue
            if not can_drop(_name(self.api, c), self._counts()):
                return
            self.dig(c, max_s=DIG_TIMEOUT_S)
        if _name(self.api, [x, y - 1, z]) in AIR:
            counts = self._counts()
            material = placeable_material(counts)
            if material and resource.has_placement_support(
                    lambda c: _block(self.api, c), [x, y - 1, z]):
                self._call("place", {"item": material, "pos": [x, y - 1, z]})
    def _stop_requested(self) -> bool:
        """True when the OPERATOR typed stop (exact chat line only).

        Matching a bare substring fired on any chat line containing "stop"
        (other players, system messages), aborting a healthy run.  Only the
        operator's own chat message counts: "<alysac> stop" or "stop".
        """
        try:
            ev = self.api.observe("events", None) or {}
            for e in ev.get("events") or []:
                text = str(e.get("text") or e.get("message") or "").strip()
                low = text.lower()
                if low in ("stop", "停", "<alysac> stop", "alysac: stop"):
                    return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _ahead_cell(self, pos, yaw=None, *, steps=1):
        """Cell in front of the bot (yaw in radians, 0 = -Z in mineflayer)."""
        rad = float(yaw) if yaw is not None else self._eye_yaw()
        dx = -math.sin(rad)
        dz = -math.cos(rad)
        return [int(round(pos[0] + dx * steps)),
                int(round(pos[1])),
                int(round(pos[2] + dz * steps))]

    def _unstuck(self, pos, target):
        """Dig the blocker, else bridge, else side-step."""
        yaw = yaw_to(pos, target)
        ahead = self._ahead_cell(pos, yaw)
        beyond = self._ahead_cell(pos, yaw, steps=2)
        if ahead is None or beyond is None:
            return None
        ahead_name = _block(self.api, ahead)
        counts = self._counts()
        if ahead_name not in AIR:
            if can_drop(ahead_name, counts):
                self.dig(ahead)
            return None
        if can_drop(_block(self.api, beyond), counts):
            out = self.dig(beyond)
            if out.get("status") == "success":
                return None
        material = placeable_material(counts)
        if material and resource.has_placement_support(
                lambda c: _block(self.api, c), ahead):
            placed = self._call("place", {"item": material, "pos": ahead})
            if placed.get("status") == "success":
                # step onto the fresh block instead of standing next to it
                self._walk([ahead[0], ahead[1] + 1, ahead[2]], jump=True)
                return None
        # no support for a block here: side-step perpendicular to the target
        # (left/right relative to the aim, so the net direction stays correct)
        self._side_step(pos, target)
        return None

    # -- digging --------------------------------------------------------
    def dig(self, pos, *, max_s=DIG_TIMEOUT_S) -> dict:
        pos = [int(v) for v in pos]
        name = _block(self.api, pos)
        if name in AIR:
            return {"status": "success", "result": {"already_air": True}}
        counts = self._counts()
        if not can_drop(name, counts):
            return _failed("wrong_tool", f"cannot get a drop from {name}")
        deadline = self.r.clock() + max_s
        here = self._pos()
        if here is not None and dist(here, pos) > DIG_REACH:
            # close the distance properly.  A few plain steps only cover ~2
            # blocks, which is why a tree 13 blocks away reported too_far.
            if not self._in_move:
                # top-level dig: just WALK closer (user: too far -> walk there).
                # The full planner is only used as a quick first attempt; when
                # it fails we do not fall back to the slow tunnel, we simply
                # keep walking toward the block until it is in reach.
                self._move_to_inner(pos, min(12.0, max_s))
            here = self._pos()
            if here is None or dist(here, pos) > DIG_REACH - 0.4:
                # if the block is well above us we are in a hole: climb out
                # first (stack/dig the ceiling), then walk over
                if (here is not None
                        and int(pos[1]) > int(round(here[1])) + 1):
                    for _ in range(6):
                        here = self._pos()
                        if here is None or int(round(here[1])) >= int(pos[1]) - 1:
                            break
                        if not self._stack_and_hop(True):
                            hx, hy, hz = (int(round(v)) for v in here)
                            for c in ([hx, hy + 2, hz], [hx, hy + 1, hz]):
                                cname = _name(self.api, c)
                                if cname in AIR:
                                    continue
                                if not can_drop(cname, self._counts()):
                                    break
                                self.dig(c, max_s=min(DIG_TIMEOUT_S, 5.0))
                            self._control(jump=True, ms=520, wait=True)
                # simple closed-loop approach: aim at the block and walk
                for _ in range(60):
                    here = self._pos()
                    if here is None or dist(here, pos) <= DIG_REACH - 0.4:
                        break
                    if self._stop_requested():
                        return _failed("stopped", "operator stop")
                    self._walk([pos[0], int(round(here[1])) + 1, pos[2]])
            here = self._pos()
            if here is None or dist(here, pos) > DIG_REACH + 0.6:
                return _failed("too_far", f"cannot reach {pos}")
        # Verified on the live server: control {"hit": true} swings/attacks but
        # never breaks a block.  Breaking needs the server dig action, so the
        # control layer owns movement only; this keeps the reach/timeout/drop
        # rules and asks the server to dig.
        #
        # A block we cannot SEE cannot be dug: walk the ray first and dig the
        # blocker instead (or step closer).
        here = self._pos()
        if here is not None:
            visible, blocker = line_of_sight(self.api, here, pos)
            if not visible and blocker is not None:
                blocker_name = _block(self.api, blocker)
                if can_drop(blocker_name, counts):
                    out = self.dig(blocker, max_s=min(5.0, max_s))
                    if out.get("status") != "success":
                        return out
                else:
                    # cannot break the blocker: step closer and retry once
                    self.move_to(pos, timeout_s=min(6.0, max_s))
        self._look_at(pos)
        last_error = None
        attempts = 0
        fails = 0
        while self.r.clock() < deadline:
            if self._stop_requested():
                return _failed("stopped", "operator stop")
            attempts += 1
            here = self._pos()
            if here is not None and dist(here, pos) > DIG_REACH:
                # step closer, up to twice: the server dig has a 4.5 reach and
                # a timeout loop usually means we were simply too far away
                if attempts <= 2:
                    self.move_to(pos, timeout_s=min(6.0, max_s))
            out = self._call("dig", {"pos": list(pos), "collect": True})
            last_error = (out.get("error") or {}).get("code")
            if out.get("status") == "success" and _block(self.api, pos) in AIR:
                self._pickup(pos)
                # a "success" that leaves the bag empty is a lie: verify the
                # drop actually landed in the inventory
                if not self._pickup_ok(name):
                    return _failed("no_drop",
                                   f"{name} broke at {pos} but no drop picked up")
                return {"status": "success",
                        "result": {"dug": name, "pos": pos,
                                   "attempts": attempts}}
            if _block(self.api, pos) in AIR:
                self._pickup(pos)
                return {"status": "success",
                        "result": {"dug": name, "pos": pos,
                                   "attempts": attempts}}
            if (out or {}).get("status") != "success":
                fails += 1
                if fails >= 3:
                    return _failed("dig_failed",
                                   f"{name} at {pos}: {last_error} "
                                   f"after {attempts} tries")
            else:
                fails = 0
            if self.r.clock() + 1.0 < deadline:
                self.r.sleep(1.0)
        return _failed("dig_timeout",
                       f"{name} at {pos} still there "
                       f"(last_error={last_error}, attempts={attempts})")

    _DROP_ALIASES = {
        "stone": ("cobblestone", "stone"),
        "grass_block": ("dirt", "grass_block"),
        "dirt": ("dirt",),
        "cobblestone": ("cobblestone",),
    }

    def _pickup_ok(self, block_name) -> bool:
        """True when the bag shows the drop this block yields."""
        counts = self._counts()
        if not counts:
            return False
        aliases = self._DROP_ALIASES.get(block_name, (block_name,))
        for key, amount in counts.items():
            if not amount:
                continue
            if key in aliases:
                return True
            # log -> oak_log / planks, etc.
            for alias in aliases:
                if alias.split("_")[0] in key:
                    return True
        return False

    def _pickup(self, pos):
        try:
            here = self._pos()
            if here is not None and dist(here, pos) > 1.0:
                self.move_to([pos[0], pos[1], pos[2]], timeout_s=2.0)
        except Exception:  # noqa: BLE001
            pass


def _failed(code, message):
    return {"status": "failed",
            "error": {"code": code, "message": message}}
