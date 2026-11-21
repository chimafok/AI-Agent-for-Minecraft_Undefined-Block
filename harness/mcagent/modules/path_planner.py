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

AIR = ("air", "cave_air", "void_air", "")
DANGER = ("lava", "flowing_lava", "fire", "magma_block", "powder_snow")
MAX_DROP = 3
DEFAULT_MAX_NODES = 1500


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
        if self.name((x, y, z)) not in AIR:
            return False
        if self.name((x, y + 1, z)) not in AIR:
            return False
        below = self.name((x, y - 1, z))
        return below not in AIR and below not in DANGER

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
                        # one-block hop: headroom above the take-off cell and
                        # above the landing cell (same rule as _can_jump_here)
                        if self.name((x, y + 1, z)) not in AIR:
                            continue
                        if self.name((nx, y + dy + 1, nz)) not in AIR:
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
