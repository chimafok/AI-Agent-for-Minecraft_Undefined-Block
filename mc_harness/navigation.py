import asyncio
import heapq
import itertools
import math
from dataclasses import dataclass, replace

from .probe import CARDINAL, PASSABLE, WATER, ray_cells, standing_support, wet_block
from .world import cell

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
SURFACE_SWIM_DRIFT = 0.8


@dataclass(frozen=True)
class SurfaceCrossing:
    source: tuple | None
    landing: tuple
    water_y: int
    continuous_from: tuple | None = None


@dataclass(frozen=True)
class SearchState:
    point: tuple
    edits: frozenset = frozenset()
    opened: frozenset = frozenset()
    sections: int = 0
    materials: int = 0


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


def walk_prefix(origin, steps, limit, can_stop, *, allow_turns=False):
    """Choose consecutive checked waypoints up to the next change of terrain."""
    previous = origin
    direction = None
    for edge in steps[:limit]:
        point = edge.state.point
        delta = tuple(b - a for a, b in zip(previous, point))
        if direction is not None and (edge.kind != "walk" or delta[1]
                                      or (not allow_turns and delta != direction) or not can_stop(point)):
            break
        yield point
        if edge.kind != "walk" or delta[1]:
            break
        previous, direction = point, delta


def follows_walk(origin, waypoints, point, *, airborne):
    previous = origin
    for stand in (origin, *waypoints):
        if point[::2] == tuple(stand)[::2]:
            # A step down can reach the destination column before gravity moves
            # the feet; that grounded pre-drop sample is still on this edge.
            low, high = sorted((previous[1], stand[1]))
            if low <= point[1] <= high + (1 if airborne else 0):
                return True
        previous = stand
    return False


def follows_surface(start, end, point):
    dx, dz = end[0] - start[0], end[2] - start[2]
    distance = dx * dx + dz * dz
    progress = ((point[0] - start[0]) * dx + (point[2] - start[2]) * dz) / distance if distance else 0
    progress = min(1, max(0, progress))
    return math.hypot(point[0] - start[0] - progress * dx,
                      point[2] - start[2] - progress * dz) <= SURFACE_SWIM_DRIFT


def opening_cells(origin, landing):
    top = max(origin[1], landing[1]) + 1
    points = [(landing[0], y, landing[2]) for y in range(landing[1], top + 1)]
    if landing[1] > origin[1]:
        points.append((origin[0], top, origin[2]))
    return tuple(points)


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

    async def dry_step(self, origin, landing):
        body = await self.step(origin, landing, {})
        return body is not None and all(map(dry_air, body))

    async def surface_lane(self, start, end, water_y, *, drift=0):
        dx, dz = end[0] - start[0], end[2] - start[2]
        length = math.hypot(dx, dz)
        nx, nz = (-dz / length, dx / length) if length else (0, 0)
        columns = set()
        offsets = (0, -0.31, 0.31, -0.31 - drift, 0.31 + drift) if drift else (0, -0.31, 0.31)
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


async def search(start, goals, neighbors, accepts, *, radius=HORIZONTAL_RANGE, extra_steps=None,
                 allow_progress=False, progress_goals=None, allow_passage_plateau=False, progress_avoid=(),
                 uphill=False):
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
