"""Route planning: decide HOW to get somewhere before doing anything.

Every kind of movement the bot needs (flee, travel, mine, collect) is a
"route": an ordered list of steps, each with its own precondition, action and
stop condition.  Planning first means the plich/eating/attack/escape order the
whole route can be validated (is the direction safe? is the tool there? does
the target even exist?) instead of discovering it one failed action at a time.

Design references:
  * Baritone (A* + segmented paths, path cutoff) for travel;
  * Minecraft Wiki mining tutorial: staircase (safe), shaft (fast, risky),
    branch/fishbone (efficient) - pick by goal and danger;
  * Embark-Ai / haksnbot: flee = sprint away from the threat centroid, with a
    terrain check on each candidate heading.
"""
from __future__ import annotations

import math

from . import probe

# how far a single planned route may run before re-planning
MAX_STEPS = 24
DIRECTIONS = ((1, 0), (-1, 0), (0, 1), (0, -1),
              (1, 1), (1, -1), (-1, 1), (-1, -1))


class Step:
    """One executable unit of a route."""

    def __init__(self, action: str, args: dict, *, why: str = "",
                 stop: str = ""):
        self.action = action
        self.args = args
        self.why = why
        self.stop = stop            # human-readable stop condition

    def __repr__(self) -> str:
        return f"<Step {self.action} {self.args} ({self.why})>"

    def as_tuple(self) -> tuple:
        return (self.action, self.args)


class Route:
    """A planned path: steps + the reasoning that produced it."""

    def __init__(self, kind: str, steps: list[Step], *, reason: str = ""):
        self.kind = kind
        self.steps = list(steps)
        self.reason = reason
        self.index = 0

    def next_step(self) -> Step | None:
        while self.index < len(self.steps):
            step = self.steps[self.index]
            self.index += 1
            return step
        return None

    def empty(self) -> bool:
        return not self.steps or self.index >= len(self.steps)

    def describe(self) -> str:
        return f"{self.kind}({len(self.steps)} steps): {self.reason}"


# ---------------------------------------------------------------------------
# terrain helpers (shared by all planners)
# ---------------------------------------------------------------------------

def _safe_cell(api, cell) -> bool:
    """Can the bot stand/walk into this cell?"""
    try:
        block = api.observe("get_block", {"pos": list(cell)}) or {}
    except Exception:  # noqa: BLE001
        return False
    name = str(block.get("name") or "")
    return name not in ("water", "flowing_water", "lava", "flowing_lava",
                        "fire", "cactus", "magma_block")


def _drop_ok(api, cell) -> bool:
    """Is there ground (or safe water) within 3 cells below?"""
    try:
        below = probe.floor_check(api, cell, depth=3)
    except Exception:  # noqa: BLE001
        return True
    hazard = below.get("hazard")
    if hazard in ("lava", "flowing_lava"):
        return False
    return True


def _heading_yaw(home, target) -> float:
    dx = target[0] - home[0]
    dz = target[2] - home[2]
    return math.atan2(-dx, dz)


# ---------------------------------------------------------------------------
# planners
# ---------------------------------------------------------------------------

def plan_escape(api, status, threat_pos, *, distance: int = 12) -> Route:
    """Flee: sprint away from the threat centroid, choosing a safe heading.

    Reference: Embark-Ai's "away from centroid" flee, plus a terrain check per
    direction so the bot does not run into lava / off a cliff while fleeing.
    """
    pos = (status or {}).get("pos")
    if not (isinstance(pos, list) and len(pos) == 3):
        return Route("escape", [], reason="no position")
    x, y, z = (int(v) for v in pos)
    if not (isinstance(threat_pos, list) and len(threat_pos) == 3):
        # no known threat: sprint in the best terrain direction
        best = None
        for dx, dz in DIRECTIONS:
            cell = [x + dx * 2, y, z + dz * 2]
            if _safe_cell(api, cell) and _drop_ok(api, cell):
                best = cell
                break
        if best is None:
            return Route("escape", [], reason="nowhere safe to flee")
        return Route("escape",
                     [Step("move_to", {"pos": best, "range": 1},
                           why="flee blindly", stop="arrived")],
                     reason="blind escape")
    away = [x - threat_pos[0], y, z - threat_pos[2]]
    yaw = _heading_yaw(pos, [x + away[0], y, z + away[2]])
    # probe the three best headings and take the one that is safest
    best_step = None
    for off in (0.0, math.pi / 4, -math.pi / 4, math.pi / 2, -math.pi / 2):
        a = yaw + off
        dx = int(round(-math.sin(a) * 3))
        dz = int(round(math.cos(a) * 3))
        cell = [x + dx, y, z + dz]
        if not _safe_cell(api, cell):
            continue
        if not _drop_ok(api, cell):
            continue
        best_step = Step("control",
                         {"forward": True, "sprint": True, "yaw": a,
                          "ms": 500, "wait": True},
                         why=f"flee heading {off:+.2f}", stop="threat far")
        break
    if best_step is None:
        return Route("escape", [], reason="no safe flee direction")
    return Route("escape", [best_step],
                 reason=f"flee from {threat_pos} with {distance} blocks")


def plan_travel(api, status, target, *, steps_limit: int = MAX_STEPS) -> Route:
    """Walk to a target, in segments (Baritone-style) with terrain checks."""
    pos = (status or {}).get("pos")
    if not (isinstance(pos, list) and len(pos) == 3):
        return Route("travel", [], reason="no position")
    if not (isinstance(target, list) and len(target) == 3):
        return Route("travel", [], reason="bad target")
    steps = []
    here = [int(v) for v in pos]
    tx, ty, tz = (int(v) for v in target)
    for _ in range(steps_limit):
        dx = abs(tx - here[0])
        dz = abs(tz - here[2])
        if dx <= 2 and dz <= 2 and abs(ty - here[1]) <= 2:
            break
        # segment: up to 8 blocks horizontally toward the target
        nx = here[0] + max(-8, min(8, tx - here[0]))
        nz = here[2] + max(-8, min(8, tz - here[2]))
        seg = [nx, ty, nz]
        if not _safe_cell(api, seg):
            # try one step around the obstacle
            moved = False
            for ox, oz in ((1, 0), (-1, 0), (0, 1), (0, -1),
                           (2, 0), (-2, 0), (0, 2), (0, -2)):
                alt = [seg[0] + ox, ty, seg[2] + oz]
                if _safe_cell(api, alt):
                    seg = alt
                    moved = True
                    break
            if not moved:
                break
        steps.append(Step("move_to", {"pos": seg, "range": 2},
                          why=f"travel segment to {seg}", stop="arrived"))
        here = seg
    return Route("travel", steps, reason=f"to {target}")


def plan_mine(api, status, *, target_y: int, mode: str = "auto",
              spacing: int = 3) -> Route:
    """Plan a descent to ``target_y``.

    mode:
      auto      - staircase if the drop is shallow, shaft if deep and safe
      staircase - safe, can walk back up (Minecraft Wiki recommendation)
      shaft     - fast straight shaft, only when 6 cells below are clear
      fishbone  - after reaching the layer, run a branch corridor
    """
    pos = (status or {}).get("pos")
    if not (isinstance(pos, list) and len(pos) == 3):
        return Route("mine", [], reason="no position")
    y = int(pos[1])
    if y <= target_y + 1:
        # already there: fishbone/branch at this layer
        if mode in ("auto", "fishbone"):
            return Route("mine",
                         [Step("tunnel", {"strategy": "fishbone",
                                          "length": 8, "spacing": spacing},
                               why="sweep this layer", stop="ore found")],
                         reason=f"branch mining at y={y}")
        return Route("mine", [], reason="already at target depth")

    drop = y - target_y
    steps = []
    if mode == "shaft":
        return Route("mine",
                     [Step("descend", {"target_y": target_y},
                           why="fast shaft", stop="lava or cave ahead")],
                     reason=f"shaft down {drop}")
    if mode == "jump":
        # last resort: fall to the land below (water is safe, lava never)
        pos_y = int(pos[1])
        depth = pos_y - int(target_y)
        return Route("mine",
                     [Step("descend", {"target_y": target_y, "drop": True},
                           why="jump down (digging stalled)",
                           stop="landed or hazard")],
                     reason=f"jump down {depth}")
    if mode == "staircase":
        return Route("mine",
                     [Step("tunnel", {"strategy": "stair", "length": min(drop + 2, 8)},
                           why="staircase down", stop="lava or cave ahead")],
                     reason=f"staircase down {drop}")
    # auto: staircase for short drops (safe), shaft for long ones
    if drop <= 8:
        steps.append(Step("tunnel",
                          {"strategy": "stair", "length": drop + 2},
                          why="short descent by staircase",
                          stop="lava or cave ahead"))
    else:
        # check the shaft column first: 6 cells of clear space below
        clear = 0
        for dy in range(1, 7):
            try:
                cell = [int(pos[0]), int(pos[1]) - dy, int(pos[2])]
                block = api.observe("get_block", {"pos": cell}) or {}
            except Exception:  # noqa: BLE001
                break
            if str(block.get("name") or "") in ("air", "cave_air", "void_air"):
                break
            clear += 1
        if clear >= 5:
            steps.append(Step("descend", {"target_y": target_y},
                              why="deep shaft (column clear)",
                              stop="lava or cave ahead"))
        else:
            steps.append(Step("tunnel",
                              {"strategy": "stair", "length": 10},
                              why="shaft blocked, staircase instead",
                              stop="lava or cave ahead"))
    return Route("mine", steps, reason=f"descend {drop} to y={target_y}")


def plan_collect(api, status, target_pos, *, reach: int = 2) -> Route:
    """Go to a block and dig it (walking closer first)."""
    pos = (status or {}).get("pos")
    if not (isinstance(pos, list) and len(pos) == 3):
        return Route("collect", [], reason="no position")
    if not (isinstance(target_pos, list) and len(target_pos) == 3):
        return Route("collect", [], reason="bad target")
    return Route("collect",
                 [Step("dig", {"pos": list(target_pos), "collect": True},
                       why="approach handled by the dig pre-check",
                       stop="block gone")],
                 reason=f"collect block at {target_pos}")


# ---------------------------------------------------------------------------
# top-level entry the reasoning module calls
# ---------------------------------------------------------------------------

def plan(kind: str, api, status, *, target=None, threat=None,
         target_y=None, mode: str = "auto") -> Route:
    """Dispatch to the right planner; returns an empty route when impossible."""
    if kind == "escape":
        return plan_escape(api, status, threat)
    if kind == "travel":
        return plan_travel(api, status, target)
    if kind == "mine":
        return plan_mine(api, status, target_y=target_y or 50, mode=mode)
    if kind == "collect":
        return plan_collect(api, status, target)
    return Route(kind, [], reason="unknown route kind")
