import asyncio

from .achievement_rules import add
from .navigation import HORIZONTAL_RANGE, VERTICAL_RANGE, Terrain
from .probe import CARDINAL
from .strategy import interaction_stands
from .world import stand_cell, stand_position


SURFACE_DIG = "route_surface_dig"


async def surface_dig(route, snap, point, block, item):
    above = await route.dig_site(snap, point, block)
    if above is None:
        return None
    if above.get("name") == "snow":
        cover = add(point, dy=1)
        if await route.dig_site(snap, cover, "snow") is None:
            return None
        return route.strategy.dig_action(cover, "snow", "", "清理目标表面的积雪", purpose=SURFACE_DIG)
    return route.strategy.dig_action(point, block, item, f"开采{block}", stationary=True, purpose=SURFACE_DIG)


async def find_surface_block(route, snap, types, radii, plan_block, *, search=None):
    """Prefer an immediate action or a route all the way to a usable stand."""
    home = stand_cell(snap)
    floor = add(home, dy=-1)
    strategy = route.strategy
    mine_stands = strategy.mine_exit.mine_stands
    terrain = Terrain(route.probe, snap)
    visited = route.probe.visited_stands | set(route.probe.walked)
    checked = set()
    distant = []
    for radius in radii:
        points = []
        for block, point in await route.hits(snap, types, radius):
            if point in checked:
                continue
            checked.add(point)
            if abs(point[1] - home[1]) <= VERTICAL_RANGE + 2:
                points.append((block, point))
        actions = await asyncio.gather(*(plan_block(point, block) for block, point in points))
        candidates = [(point, action) for (_, point), action in zip(points, actions) if action]
        candidates.sort(key=lambda candidate: candidate[1].block == "snow")
        for point, action in candidates:
            if point != floor and await strategy.work_block_reachable(snap, action.evidence, terrain=terrain):
                return action

        by_stand = {}
        for point, action in candidates:
            stands = interaction_stands(action.evidence, heights=(0, -1, 1))
            stands = {stand for stand in stands - mine_stands - {home}
                      if abs(stand[1] - home[1]) <= VERTICAL_RANGE}
            for stand in stands:
                if max(abs(stand[0] - home[0]), abs(stand[2] - home[2])) <= HORIZONTAL_RANGE:
                    by_stand.setdefault(stand, []).append(action.evidence)
            if stands and max(abs(point[0] - home[0]), abs(point[2] - home[2])) > HORIZONTAL_RANGE:
                distant.append(action.evidence)

        async def reachable(state, terrain):
            origin = stand_position(state.point)
            for point in by_stand[state.point]:
                if await strategy.work_block_reachable(snap, point, origin=origin, terrain=terrain):
                    return True
            return False

        if by_stand and (action := await strategy.resource_route(
                snap, None, by_stand, "前往能安全采集的站位", avoid=mine_stands,
                check=reachable, walk_span=HORIZONTAL_RANGE)):
            return action

    if search is not None:
        if search.get("heading") or search.get("goal"):
            return None
        if target := search.get("distant"):
            distant = [point for point in distant if point == tuple(target)]
    for point in distant:
        if action := await strategy.move_toward(
                snap, point, "靠近远处的资源", avoid=mine_stands, detour=True, work_block=True):
            if action.evidence not in visited:
                if search is not None:
                    search["distant"] = list(point)
                return action
    if search is not None:
        search.pop("distant", None)
    return None


async def scout_surface(route, snap, inventory, bag, state):
    """Keep a safe heading or follow a checked route to an unvisited stand."""
    home = stand_cell(snap)
    strategy = route.strategy
    mine_stands = strategy.mine_exit.mine_stands
    recent = set(route.probe.walked) | {home}
    visited = route.probe.visited_stands | recent
    if saved_goal := state.get("goal"):
        goal = tuple(saved_goal)
        if goal not in visited:
            if action := await strategy.resource_route(
                    snap, goal, (goal,), "沿已核对的路线探查岔路", avoid=mine_stands):
                return action
        state.pop("goal")

    heading = tuple(state.get("heading") or ())
    if heading:
        dx, dz = heading
        directions = ((dx, dz), (-dz, dx), (dz, -dx), (-dx, -dz))
    else:
        directions = CARDINAL
    for direction in directions:
        avoid = () if direction == heading else visited
        if action := await route.scout(snap, surface=True, inventory=inventory, bag=bag, direction=direction, avoid=avoid):
            state["heading"] = list(direction)
            return action

    stands = {(x + dx, y + dy, z + dz) for x, y, z in recent - mine_stands
              for dx, dz in CARDINAL for dy in (0, -1, 1)} - visited - mine_stands
    if action := await strategy.resource_route(snap, None, stands, "沿已核对的路线探查岔路", avoid=mine_stands):
        state.pop("heading", None)
        state["goal"] = list(action.destination)
        return action
    return None
