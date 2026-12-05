import asyncio
import heapq
import itertools
import math
from dataclasses import dataclass, replace

from .probe import CARDINAL, PASSABLE, WATER, opening_cells, ray_cells, solid_wall, standing_support, walk_clearance, wet_block
from .safety import unsafe_destination
from .world import cell, position, status_cell

HORIZONTAL_RANGE = 24
VERTICAL_RANGE = 8
MAX_NODES = 128
TIME_BUDGET = 0.750
WALK_COST = 1
STEP_COST = 2
LEAF_COST = 2
DIG_COST = 4
PLACE_COST = 3
SURFACE_RANGE = 48
SURFACE_WIDE_DRIFT = 1.2
SURFACE_SWIM_DRIFT = 0.8
SURFACE_NARROW_DRIFT = 0.16


@dataclass(frozen=True)
class SurfaceCrossing:
    source: tuple | None
    landing: tuple
    water_y: int
    start: tuple
    drift: float = SURFACE_SWIM_DRIFT


@dataclass(frozen=True)
class SearchState:
    point: tuple
    edits: frozenset = frozenset()
    opened: frozenset = frozenset()
    sections: int = 0
    materials: int = 0

    def after_passage(self, landing, places, opened):
        edits = {**dict(self.edits), **dict.fromkeys(places, "cobblestone"), **dict.fromkeys(opened, "air")}
        return SearchState(landing, frozenset(edits.items()), self.opened | opened,
                           self.sections + 1, self.materials + len(places))


@dataclass(frozen=True)
class Edge:
    state: SearchState
    kind: str
    cost: int
    changes: int = 0
    work: tuple = ()


@dataclass(frozen=True)
class Route:
    steps: tuple
    cost: int
    reason: str
    goal: tuple
    complete: bool = True


def lower_bound(start, goal):
    dx, dy, dz = (abs(a - b) for a, b in zip(start, goal))
    return dx + dy + dz


def adjacent_stands(origin, landing):
    dx, dy, dz = (abs(a - b) for a, b in zip(origin, landing))
    return dx + dz == 1 and dy <= 1


def protected_walk_cells(origin, landing):
    return {(origin[0], origin[1] - 1, origin[2]), (landing[0], landing[1] - 1, landing[2]),
            *opening_cells(origin, landing), *opening_cells(landing, origin)}


def return_cell_protected(strategy, point):
    mine_exit = getattr(strategy, "mine_exit", None)
    return mine_exit is not None and point in mine_exit.protected


def walk_prefix(origin, steps, limit, can_stop):
    """Choose consecutive checked waypoints up to the next change of terrain."""
    previous = origin
    direction = None
    for edge in steps[:limit]:
        point = edge.state.point
        delta = tuple(b - a for a, b in zip(previous, point))
        if direction is not None and (edge.kind != "walk" or delta[1]
                                      or delta != direction or not can_stop(point)):
            break
        yield point
        if edge.kind != "walk" or delta[1]:
            break
        previous, direction = point, delta


def follows_walk(origin, waypoints, point, *, airborne):
    previous = origin
    for index, stand in enumerate((origin, *waypoints)):
        if point[::2] == tuple(stand)[::2]:
            # A step down can reach the destination column before gravity moves
            # the feet. A step up can touch the higher block before the bot's
            # center has crossed into the destination column.
            low, high = sorted((previous[1], stand[1]))
            top = high + (1 if airborne else 0)
            if index < len(waypoints) and waypoints[index][1] == stand[1] + 1:
                top = max(top, stand[1] + 1)
            if low <= point[1] <= top:
                return True
        previous = stand
    return False


def on_dry_shore(status, landing):
    pos = position(status.get("pos"))
    return (pos is not None and cell(pos)[::2] == landing[::2]
            and (pos[1] >= landing[1] - 0.06 or status_cell(status, pos) == landing)
            and status.get("on_ground") is True and not (status.get("in_water") or status.get("submerged")))


def follows_surface(start, end, point, drift):
    dx, dz = end[0] - start[0], end[2] - start[2]
    distance = dx * dx + dz * dz
    progress = ((point[0] - start[0]) * dx + (point[2] - start[2]) * dz) / distance if distance else 0
    progress = min(1, max(0, progress))
    return math.hypot(point[0] - start[0] - progress * dx,
                      point[2] - start[2] - progress * dz) <= drift


class Terrain:
    def __init__(self, probe, snap, *, renewed=False):
        self.probe = probe
        self.snap = snap
        self.renewed = renewed
        self.cache = {}

    async def block(self, point, edits):
        if point in edits:
            return {"name": edits[point]}
        if point not in self.cache:
            self.cache[point] = await self.probe.block(self.snap, point, renewed=self.renewed)
        return self.cache[point]

    async def read(self, points, edits):
        missing = dict.fromkeys(p for p in points if p not in self.cache and p not in edits)
        if len(missing) == 1:
            await self.block(next(iter(missing)), edits)
        elif missing:
            await asyncio.gather(*(self.block(point, edits) for point in missing))
        return [{"name": edits[p]} if p in edits else self.cache[p] for p in points]

    async def step(self, origin, landing, edits):
        x, y, z = landing
        floor = await self.block((x, y - 1, z), edits)
        if not standing_support(floor) or wet_block(floor):
            return None
        return await self.read(opening_cells(origin, landing), edits)

    async def dry_step(self, origin, landing, edits=None):
        body = await self.step(origin, landing, edits or {})
        return body is not None and all(map(walk_clearance, body))

    async def tunnel_stand(self, stand, edits, *, full_walls=True):
        x, y, z = stand
        floor, feet, head, low_roof, high_roof = await self.read(
            [(x, height, z) for height in range(y - 1, y + 4)], edits)

        if (not standing_support(floor) or wet_block(floor) or not all(map(dry_air, (feet, head)))
                or not (dry_wall(low_roof) or (dry_air(low_roof) and dry_wall(high_roof)))):
            return False
        sides = await self.read([(x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, 1)], edits)
        wall = all if full_walls else any
        return sum(wall(map(dry_wall, pair)) for pair in zip(sides[::2], sides[1::2])) >= 2

    async def sheltered_work_stand(self, stand, edits):
        if not await self.tunnel_stand(stand, edits, full_walls=False):
            return False
        x, y, z = stand
        sides = [(x + dx, y, z + dz) for dx, dz in CARDINAL]
        walls = await self.read([p for sx, sy, sz in sides for p in ((sx, sy, sz), (sx, sy + 1, sz))], edits)
        for side, feet, head in zip(sides, walls[::2], walls[1::2]):
            if dry_wall(feet) or dry_wall(head):
                continue
            if not (dry_air(feet) and dry_air(head)):
                return False
            if await self.tunnel_stand(side, edits):
                continue
            lower = side[0], y - 1, side[2]
            if not (await self.dry_step(stand, lower, edits) and await self.tunnel_stand(lower, edits)):
                return False
        return True

    async def lava_compartment(self, stand, source, edits):
        return stand in await self.lava_compartment_stands(source, edits)

    async def lava_compartment_stands(self, source, edits):
        x, y, z = source
        sides = tuple((x + dx, y + 1, z + dz) for dx, dz in CARDINAL)
        roof, *walls = await self.read([(x, y + 2, z), *sides], edits)
        if not dry_wall(roof):
            return ()
        exposed = tuple(point for point, block in zip(sides, walls) if not dry_wall(block))
        if exposed:
            below = await self.read([(px, py - 1, pz) for px, py, pz in exposed], edits)
            # Open cells directly above adjoining lava are part of the same pool.
            # The remaining dry opening must still lead back into the tunnel.
            exposed = tuple(point for point, block in zip(exposed, below) if block.get("name") != "lava")
        return sides if not exposed else exposed if len(exposed) == 1 else ()

    async def surface_stand(self, stand):
        x, y, z = stand
        floor = await self.block((x, y - 1, z), {})
        if not standing_support(floor) or wet_block(floor):
            return False
        return all(map(dry_air, await self.read((stand, (x, y + 1, z)), {})))

    async def surface_lane(self, start, end, water_y, *, drift=0):
        dx, dz = end[0] - start[0], end[2] - start[2]
        length = math.hypot(dx, dz)
        nx, nz = (-dz / length, dx / length) if length else (0, 0)
        columns = set()
        clearance = 0.31 + drift
        strips = math.ceil(clearance / 0.5)
        offsets = (step * clearance / strips for step in range(-strips, strips + 1))
        for offset in offsets:
            a = (start[0] + nx * offset, water_y, start[2] + nz * offset)
            b = (end[0] + nx * offset, water_y, end[2] + nz * offset)
            columns.update((cell(a), *ray_cells(a, b), cell(b)))
        blocks = await self.read(tuple((x, y + dy, z) for x, y, z in columns for dy in range(4)), {})
        wet = False
        for index in range(0, len(blocks), 4):
            floor, feet, head, upper = blocks[index:index + 4]
            if all(map(dry_air, (feet, head, upper))):
                if floor.get("name") in WATER - {"bubble_column"}:
                    if (floor.get("properties") or {}).get("level", 0) not in (0, "0"):
                        return None
                    wet = True
                    continue
                if standing_support(floor) and not wet_block(floor):
                    continue
            if standing_support(feet) and not wet_block(feet) and dry_air(head) and dry_air(upper):
                continue
            return None
        return wet

    async def anchor(self, point, edits, solid_ground):
        x, y, z = point
        neighbors = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y - 1, z), (x, y + 1, z)]
        return any(solid_ground(block.get("name")) and not wet_block(block)
                   for block in await self.read(neighbors, edits))


def dry_air(block):
    return block.get("name") in PASSABLE and not wet_block(block)


def dry_wall(block):
    return solid_wall(block.get("name")) and not wet_block(block)


async def find_walk_route(terrain, start, goals, destinations_for, *, radius=HORIZONTAL_RANGE,
                          avoid=(), check=None, clear_leaves=None, partial=False, progress_avoid=(), uphill=False,
                          sheltered=False):
    """Find a route through checked ground to a stand accepted by the caller."""
    probe, snap = terrain.probe, terrain.snap

    async def accepts(state):
        return check is None or await check(state, terrain)

    async def neighbors(state):
        origin = state.point
        _, y, _ = origin
        edits = dict(state.edits)
        destinations, pickup_landing = destinations_for(origin)
        eligible = [landing for landing in destinations
                    if max(abs(landing[0] - start[0]), abs(landing[2] - start[2])) <= radius
                    and abs(landing[1] - start[1]) <= VERTICAL_RANGE and probe.inside(snap, landing, 1)
                    and not unsafe_destination(snap, landing, probe=probe)
                    and (origin != start or (landing not in avoid and probe.waypoint_available(snap, landing)))]
        eligible.sort(key=lambda point: (min(lower_bound(point, goal) for goal in goals), point))
        # A flat adjacent goal can finish the search without probing any other direction.
        prefetch_from = 1 if origin == start and eligible and eligible[0] in goals and eligible[0][1] == y else 0
        for index, landing in enumerate(eligible):
            if index == prefetch_from:
                await terrain.read([(x, level - 1, z) for x, level, z in eligible[index:]], edits)
            body = await terrain.step(origin, landing, edits)
            if body is None:
                continue
            if sheltered and not await terrain.sheltered_work_stand(landing, edits):
                continue
            blockers = [(point, block) for point, block in zip(opening_cells(origin, landing), body)
                        if not walk_clearance(block)]
            if blockers and (clear_leaves is None or any(
                    wet_block(block) or not (block.get("name") or "").endswith("_leaves") for _, block in blockers)):
                continue
            kind = "walk"
            if blockers:
                kind = "leaves"
            elif landing == pickup_landing:
                kind = "pickup"
            if probe.edge_deferred(origin, landing, kind):
                continue
            if blockers and not clear_leaves(origin, blockers):
                continue
            cleared = {**edits, **dict.fromkeys((point for point, _ in blockers), "air")}
            next_state = replace(state, point=landing, edits=frozenset(cleared.items()))
            cost = WALK_COST + abs(landing[1] - y) + len(blockers) * LEAF_COST
            yield Edge(next_state, kind, cost, len(blockers), tuple(blockers))

    return await search(start, goals, neighbors, accepts, radius=radius,
                        extra_steps=4 if clear_leaves is not None else None,
                        allow_progress=partial, progress_avoid=progress_avoid, uphill=uphill)


async def search(start, goals, neighbors, accepts, *, radius=HORIZONTAL_RANGE, extra_steps=None,
                 allow_progress=False, progress_goals=None, allow_passage_plateau=False, progress_avoid=(),
                 uphill=False, protected_progress_cells=()):
    if not goals:
        return None
    initial = SearchState(start)
    estimate = lambda point: min(lower_bound(point, goal) for goal in goals)
    start_distance = estimate(start)
    max_steps = min(max(abs(start[0] - x) + abs(start[2] - z), abs(start[1] - y))
                    for x, y, z in goals) + extra_steps if extra_steps is not None else math.inf
    def progress(point):
        return min(math.dist(point, goal) + (2 * max(0, goal[1] - point[1]) if uphill else 0)
                   for goal in (progress_goals or goals))

    initial_progress = progress(start)
    serial = itertools.count()
    queue = [(start_distance, 0, 0, start, next(serial), initial, ())]
    best_cost = {(initial, 0 if extra_steps is not None else None): (0, 0)}
    frontier = None
    result = None
    expanded = 0
    reason = "可达路径已查完"
    try:
        async with asyncio.timeout(TIME_BUDGET):
            while queue and expanded < MAX_NODES:
                _, changes, neg_cost, _, _, state, path = heapq.heappop(queue)
                cost = -neg_cost
                key = state, len(path) if extra_steps is not None else None
                if best_cost[key] != (cost, changes):
                    continue
                expanded += 1
                if path and state.point in goals and await accepts(state):
                    result = Route(path, cost, "找到可交互站位", state.point)
                    break
                if len(path) >= max_steps:
                    continue
                async for edge in neighbors(state):
                    point = edge.state.point
                    dx, dy, dz = (abs(a - b) for a, b in zip(point, start))
                    if max(dx, dz) > radius or dy > VERTICAL_RANGE or point == start:
                        continue
                    new_path = (*path, edge)
                    if not path and edge.cost == WALK_COST and point in goals and await accepts(edge.state):
                        return Route(new_path, edge.cost, "找到可交互站位", point)
                    if any(prior.state.point == point for prior in path):
                        continue
                    remaining = estimate(point)
                    if extra_steps is not None and len(new_path) + min(
                            max(abs(point[0] - x) + abs(point[2] - z), abs(point[1] - y))
                            for x, y, z in goals) > max_steps:
                        continue
                    total, edits = cost + edge.cost, changes + edge.changes
                    key = edge.state, len(new_path) if extra_steps is not None else None
                    if (total, edits) >= best_cost.get(key, (math.inf, math.inf)):
                        continue
                    best_cost[key] = total, edits
                    heapq.heappush(queue, (total + remaining, edits, -total, point, next(serial), edge.state, new_path))
                    distance = progress(point)
                    rank = distance, total, edits, point
                    # A sealed new room at equal distance can open the next uphill approach.
                    # Old walking edges cannot qualify here, so a completed room cannot trigger a repeat.
                    plateau = (allow_passage_plateau and edge.kind == "passage"
                               and math.isclose(distance, initial_progress, rel_tol=0, abs_tol=1e-9))
                    if (allow_progress and point not in progress_avoid
                            and edge.state.opened.isdisjoint(protected_progress_cells)
                            and (distance < initial_progress or plateau)
                            and (frontier is None or rank < frontier[0])):
                        frontier = rank, Route(new_path, total, "", point, complete=False)
            if result is None and expanded >= MAX_NODES:
                reason = "达到寻路节点上限"
    except TimeoutError:
        reason = "达到寻路时间上限"
    if result is not None or frontier is None:
        return result
    _, route = frontier
    return replace(route, reason=reason)
