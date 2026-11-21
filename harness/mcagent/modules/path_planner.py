"""A* path planner over standable cells (planned BEFORE walking).

The user's requirement: generate the whole route first, every cell must be one
the bot can stand on, and when reality disagrees (failed bridge, fell off an
edge) replan from the new position.

Node = a cell where standing_ok holds (feet air, head air, solid floor).
Moves: one horizontal step with dy = +1 (jump up), 0 (flat) or -1..-3 (safe
drop).  A move is legal only if the destination is standable and the drop path
is not blocked.
"""
from __future__ import annotations

import heapq

from .block_shapes import SOLID

AIR = ("air", "cave_air", "void_air", "")
DANGER = ("lava", "flowing_lava", "fire", "magma_block", "powder_snow")
MAX_DROP = 3
DEFAULT_MAX_NODES = 1500


def _sgn(v):
    return (v > 0) - (v < 0)


def plan_greedy(walker, start, target, *, max_steps=400):
    """Greedy route: probe one cell at a time toward the target.

    User algorithm: compute dX/dY/dZ, try the neighbouring cells that reduce
    them (larger remaining axis first), flat first, then a drop of up to 3,
    then a one-block climb.  The first walkable cell becomes the next node and
    the probe continues from there, so sum(dx)=dX, sum(dy)=dY, sum(dz)=dZ.
    Returns the cell list, or None when the next step needs building/digging.
    """
    sx, sy, sz = (int(round(v)) for v in start)
    tx, ty, tz = (int(round(v)) for v in target)
    cur = (sx, sy, sz)
    goal = (tx, ty, tz)
    path = [list(cur)]
    if not walker.standable(cur):
        # start may be mid-air right after a jump: settle one down
        for dy in (-1, 1, -2):
            c = (sx, sy + dy, sz)
            if walker.standable(c):
                cur = c
                break
        else:
            return None
    for _ in range(max_steps):
        if cur == goal:
            return path
        dx = tx - cur[0]
        dy = ty - cur[1]
        dz = tz - cur[2]
        moves = []
        if abs(dx) >= abs(dz):
            if dx:
                moves.append((_sgn(dx), 0, 0))
            if dz:
                moves.append((0, 0, _sgn(dz)))
        else:
            if dz:
                moves.append((0, 0, _sgn(dz)))
            if dx:
                moves.append((_sgn(dx), 0, 0))
        # vertical order: flat, then drop 1..3, then one-block climb
        dy_order = [0]
        if dy < 0:
            dy_order += [-1, -2, -3]
        elif dy > 0:
            dy_order += [1]
        else:
            dy_order += [-1, -2, -3, 1]
        stepped = False
        for mx, mz in [(m[0], m[2]) for m in moves]:
            for ddy in dy_order:
                cell = (cur[0] + mx, cur[1] + ddy, cur[2] + mz)
                if cell in walker._blocked:
                    continue
                if not walker.standable(cell):
                    continue
                cur = cell
                path.append(list(cell))
                stepped = True
                break
            if stepped:
                break
        if not stepped:
            return None            # needs bridge/dig: caller decides
    return None


def plan_hybrid(walker, start, target, *, stride=4, max_steps=500):
    """A* coarse route + greedy per-segment verification (user design).

    1. A* produces a rough route to the goal (global shape, avoids walls).
    2. It is thinned to one waypoint every ``stride`` cells.
    3. Each segment start -> waypoint is re-walked cell by cell greedily
       (flat first, then drops, then one climb), which validates the route
       against the real world and fixes small deviations.
    Returns the concrete cell list, or None if a segment cannot be walked.
    """
    coarse = walker.plan(start, target)
    if not coarse:
        return None
    waypoints = coarse[::max(1, stride)]
    if waypoints[-1] != coarse[-1]:
        waypoints.append(coarse[-1])
    path = [list(coarse[0])]
    cur = coarse[0]
    for wp in waypoints[1:]:
        seg = plan_greedy(walker, cur, wp, max_steps=max_steps)
        if seg is None or len(seg) < 2:
            # greedy disagrees with the coarse route: try the coarse cells
            seg = [list(cur)] + [list(c) for c in coarse
                                 if c not in (cur,)][:0]
            return None
        path.extend([list(c) for c in seg[1:]])
        cur = tuple(wp)
    return path


class Walker:
    """Cached world queries + A* over standable cells."""

    def __init__(self, api):
        self.api = api
        self._cache = {}
        # Cells the executor proved unwalkable.  Without this feedback the
        # planner re-emits the same dead route forever (the 40-replan loop).
        self._blocked = set()

    def block(self, cell):
        """Mark a cell the executor could not walk to."""
        try:
            self._blocked.add((int(cell[0]), int(cell[1]), int(cell[2])))
        except (TypeError, ValueError):
            pass

    def is_blocked(self, cell) -> bool:
        return (int(cell[0]), int(cell[1]), int(cell[2])) in self._blocked

    # -- world queries ---------------------------------------------------
    def name(self, cell) -> str:
        key = (int(cell[0]), int(cell[1]), int(cell[2]))
        got = self._cache.get(key)
        if got is None:
            try:
                got = str((self.api.observe("get_block",
                                            {"pos": list(key)}) or {})
                          .get("name") or "")
            except Exception:  # noqa: BLE001
                got = ""
            self._cache[key] = got
        return got

    def standable(self, cell) -> bool:
        x, y, z = (int(v) for v in cell)
        if self.name((x, y, z)) in SOLID:
            return False
        if self.name((x, y + 1, z)) in SOLID:
            return False
        below = self.name((x, y - 1, z))
        # floor must be a real solid block (not a flower/torch/water)
        return below in SOLID and below not in DANGER

    def invalidate(self):
        self._cache.clear()

    # -- planning --------------------------------------------------------
    def plan(self, start, goal, *, max_nodes=DEFAULT_MAX_NODES):
        """Return [start_cell, ..., goal_cell] (all standable) or None."""
        sx, sy, sz = (int(round(v)) for v in start)
        gx, gy, gz = (int(round(v)) for v in goal)
        goal_cell = (gx, gy, gz)
        if not self.standable(goal_cell):
            return None
        start_cell = None
        for dy in (0, 1, -1, -2, -3, -4):
            if self.standable((sx, sy + dy, sz)):
                start_cell = (sx, sy + dy, sz)
                break
        if start_cell is None:
            return None
        if start_cell == goal_cell:
            return [list(goal_cell)]

        def h(c):
            return abs(c[0] - gx) + abs(c[1] - gy) + abs(c[2] - gz)

        heap = [(h(start_cell), 0.0, start_cell)]
        came = {start_cell: None}
        cost = {start_cell: 0.0}
        visited = 0
        while heap and visited < max_nodes:
            _, g, cell = heapq.heappop(heap)
            if cell == goal_cell:
                path = []
                while cell is not None:
                    path.append(list(cell))
                    cell = came[cell]
                return path[::-1]
            if g > cost.get(cell, float("inf")):
                continue
            visited += 1
            x, y, z = cell
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, nz = x + dx, z + dz
                for dy in (0, 1, -1, -2, -3):
                    if dy > 1:
                        continue
                    ncell = (nx, y + dy, nz)
                    if ncell in self._blocked:
                        continue
                    if not self.standable(ncell):
                        continue
                    if dy == 1:
                        # one-block hop: headroom above take-off and landing
                        if self.name((x, y + 1, z)) in SOLID:
                            continue
                        if self.name((nx, y + dy + 1, nz)) in SOLID:
                            continue
                    if dy < 0:
                        blocked = any(
                            self.name((nx, fy, nz)) not in AIR
                            for fy in range(y + dy + 1, y + 1))
                        if blocked:
                            continue    # cannot fall through blocks
                    move_cost = 1.0 + (1.5 if dy < 0 else 0.0)
                    ng = g + move_cost
                    if ng < cost.get(ncell, float("inf")):
                        cost[ncell] = ng
                        came[ncell] = cell
                        heapq.heappush(heap, (ng + h(ncell), ng, ncell))
        return None
