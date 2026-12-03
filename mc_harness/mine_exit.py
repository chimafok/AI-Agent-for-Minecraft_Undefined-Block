import asyncio
from collections import deque

from .navigation import Terrain, adjacent_stands, dry_air, protected_walk_cells
from .probe import CARDINAL, FLOORS, OVERWORLD_BUILD_LIMIT, opening_cells, wet_block
from .world import cell

MINE_DESCENT_STEPS = {"mine_descent", "passage_entry"}
MINE_ENTRY_STEPS = MINE_DESCENT_STEPS | {"mine_approach"}
MINE_SUPPLY_RETURN = "mine_supply_return"
MINE_RETURN_STEPS = {"mine_exit", "mine_retreat", MINE_SUPPLY_RETURN}
MINE_FLOOR_REPLACEMENT = "mine_floor_replacement"
MINE_EXIT_FLOOR_REPAIR = "mine_exit_floor_repair"


def at_mine_entrance(snap, entrance):
    return (entrance is not None and snap.pos is not None and cell(snap.pos) == tuple(entrance)
            and snap.status.get("on_ground") and not snap.status.get("in_water")
            and not snap.status.get("submerged"))


class MineExit:
    """Remember the dry steps of a mining trip and its entrance when known."""

    def __init__(self):
        self.entrance = None
        self.inside = False
        self.mine_stands = set()
        self.links = {}
        self.protected = set()
        self.openings = set()
        self.floor_repair = None

    def in_mine(self, snap, passage_rooms):
        if at_mine_entrance(snap, self.entrance):
            self.inside = False
        elif snap.pos is not None:
            home = cell(snap.pos)
            if home != self.entrance and (home in self.mine_stands or home in passage_rooms):
                self.inside = True
        return self.inside

    @staticmethod
    def supported_stand(floor):
        x, y, z = floor
        return x, y + 1, z

    def is_floor(self, point):
        return (point in self.protected and point not in self.openings
                and self.supported_stand(point) in self.links)

    def repair_stands(self, point):
        stand = self.supported_stand(point)
        if not self.is_floor(point) or self.entrance in (None, stand):
            return ()
        connected = self.distances(self.entrance, edge_blocked=lambda a, b: stand in (a, b))
        return self.links[stand] & connected.keys()

    async def floor_walkable(self, terrain, point, stand, *, material=None):
        supported = self.supported_stand(point)
        edits = {point: material} if material else None
        return (await terrain.dry_step(stand, supported, edits)
                and await terrain.dry_step(supported, stand, edits))

    async def entrance_for(self, probe, snap, action):
        if (self.entrance is not None or snap.scope[2] != "overworld"
                or action.emergency or action.name != "move_to"
                or action.purpose not in MINE_ENTRY_STEPS
                or not snap.status.get("on_ground") or snap.status.get("in_water")
                or snap.status.get("submerged")):
            return None
        origin = cell(snap.pos)
        steps = self.walk_steps(origin, action)
        if not steps:
            return None
        terrain = Terrain(probe, snap, renewed=True)
        for previous, landing in zip((origin, *steps), steps):
            x, y, z = landing
            if y > previous[1]:
                continue
            if action.purpose != "mine_descent":
                roofs = await terrain.read(((x, y + 2, z), (x, y + 3, z)), {})
                if not any(roof.get("name") in FLOORS and not wet_block(roof) for roof in roofs):
                    continue
            if await terrain.dry_step(previous, landing):
                return previous
        return None

    @staticmethod
    async def open_to_sky(probe, snap, stand):
        x, y, z = stand
        # Check the whole column because a tall cave can have several blocks of clear headroom.
        for bottom in range(y + 2, OVERWORLD_BUILD_LIMIT, 32):
            blocks = await asyncio.gather(*(probe.block(snap, (x, level, z))
                                            for level in range(bottom, min(bottom + 32, OVERWORLD_BUILD_LIMIT))))
            if any(not dry_air(block) and not (not wet_block(block)
                   and (block.get("name") or "").endswith("_leaves")) for block in blocks):
                return False
        return True

    @staticmethod
    def walk_steps(origin, action):
        if (action.name != "move_to" or action.emergency or action.verify not in {"move", "gain"}
                or (action.verify == "gain" and not action.route)):
            return ()
        landing = tuple(action.evidence)
        route = action.route or {}
        steps = tuple(map(tuple, route.get("waypoints", ()))) or (landing,)
        if (steps[-1] == landing
                and all(adjacent_stands(a, b) for a, b in zip((origin, *steps), steps))):
            return steps
        return ()

    def tracked_steps(self, origin, action):
        if (self.entrance is not None or origin in self.links
                or action.purpose in MINE_ENTRY_STEPS or action.purpose in MINE_RETURN_STEPS):
            return self.walk_steps(origin, action)
        return ()

    def record(self, action, origin, entrance=None):
        steps = self.walk_steps(origin, action) if entrance is not None else self.tracked_steps(origin, action)
        if not steps:
            return
        if entrance:
            self.entrance = tuple(entrance)
            self.inside = False
            self.mine_stands.clear()
            self.links.clear()
            self.protected.clear()
            self.openings.clear()
            steps = steps[(origin, *steps).index(self.entrance):]
            origin = self.entrance
        # An approach to a mineable block can also run entirely above ground.
        entering = entrance is not None or action.purpose in MINE_DESCENT_STEPS
        for previous, step in zip((origin, *steps), steps):
            self.links.setdefault(previous, set()).add(step)
            self.links.setdefault(step, set()).add(previous)
            if previous == self.entrance or step == self.entrance:
                self.inside = False
            if step != self.entrance and (entering or self.inside
                                          or previous in self.mine_stands or step in self.mine_stands):
                self.inside = True
                self.mine_stands.add(step)
            if self.entrance is not None:
                self.protected.update(protected_walk_cells(previous, step))
                self.openings.update((*opening_cells(previous, step), *opening_cells(step, previous)))

    def unrecorded_step(self, origin, landing):
        return (origin in self.links and landing in self.links and landing not in self.links[origin]
                and adjacent_stands(origin, landing))

    def route_gaps(self, home, toward, edge_blocked):
        if home not in self.links:
            return ()
        from_home = self.distances(home, edge_blocked=lambda a, b: edge_blocked(b, a))
        gaps = []
        for origin, steps in from_home.items():
            x, y, z = origin
            for dx, dz in CARDINAL:
                for dy in (0, -1, 1):
                    landing = x + dx, y + dy, z + dz
                    if (landing in toward and self.unrecorded_step(origin, landing)
                            and not edge_blocked(origin, landing)):
                        gaps.append((steps + 1 + toward[landing], origin, landing))
        return [(origin, landing) for _, origin, landing in sorted(gaps)]

    def distances(self, target, *, origin=None, edge_blocked=None, max_steps=None):
        """Count known steps back to a target."""
        distances = {target: 0}
        pending = deque(distances)
        while pending:
            toward = pending.popleft()
            distance = distances[toward] + 1
            if max_steps is not None and distance > max_steps:
                continue
            for stand in self.links.get(toward, ()):
                if (stand != origin and stand not in distances
                        and (edge_blocked is None or not edge_blocked(stand, toward))):
                    distances[stand] = distance
                    pending.append(stand)
        return distances
