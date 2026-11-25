import asyncio
import heapq
import itertools
import math
from dataclasses import dataclass

from .probe import CARDINAL, PASSABLE, standing_support, wet_block

HORIZONTAL_RANGE = 24
VERTICAL_RANGE = 8
MAX_NODES = 128
TIME_BUDGET = 0.750
WALK_COST = 1
STEP_COST = 2
LEAF_COST = 2
DIG_COST = 4
PLACE_COST = 3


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


def lower_bound(start, goal):
    dx, dy, dz = (abs(a - b) for a, b in zip(start, goal))
    return dx + dy + dz


def edge_key(origin, landing, kind):
    return (*origin, *landing, kind)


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
        floor, *body = await self.read(((x, y - 1, z), *opening_cells(origin, landing)), edits)
        if not standing_support(floor) or wet_block(floor):
            return None
        return body

    async def anchor(self, point, edits, solid_ground):
        x, y, z = point
        neighbors = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y - 1, z), (x, y + 1, z)]
        return any(solid_ground(block.get("name")) and not wet_block(block)
                   for block in await self.read(neighbors, edits))


def dry_air(block):
    return block.get("name") in PASSABLE and not wet_block(block)


async def search(start, goals, neighbors, accepts, *, radius=HORIZONTAL_RANGE, extra_steps=None,
                 allow_progress=False, progress_goals=None, allow_passage_plateau=False):
    if not goals:
        return None
    initial = SearchState(start)
    estimate = lambda point: min(lower_bound(point, goal) for goal in goals)
    start_distance = estimate(start)
    max_steps = min(max(abs(start[0] - x) + abs(start[2] - z), abs(start[1] - y))
                    for x, y, z in goals) + extra_steps if extra_steps is not None else math.inf
    progress = lambda point: min(math.dist(point, goal) for goal in (progress_goals or goals))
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
                _, changes, cost, _, _, state, path = heapq.heappop(queue)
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
                    heapq.heappush(queue, (total + remaining, edits, total, point, next(serial), edge.state, new_path))
                    distance = progress(point)
                    rank = distance, total, edits, point
                    # A sealed new room at equal distance can open the next uphill approach.
                    # Old walking edges cannot qualify here, so a completed room cannot trigger a repeat.
                    plateau = (allow_passage_plateau and edge.kind == "passage"
                               and math.isclose(distance, initial_progress, rel_tol=0, abs_tol=1e-9))
                    if (allow_progress and (distance < initial_progress or plateau)
                            and (frontier is None or rank < frontier[0])):
                        frontier = rank, Route(new_path, total, "", point)
            if result is None and expanded >= MAX_NODES:
                reason = "达到寻路节点上限"
    except TimeoutError:
        reason = "达到寻路时间上限"
    if result is not None or frontier is None:
        return result
    _, route = frontier
    return Route(route.steps, route.cost, reason, route.goal)
