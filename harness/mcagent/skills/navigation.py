"""Plan horizontal exploration and verified local routes through terrain."""
import json
from collections import deque
from heapq import heappop, heappush
from itertools import count
from math import atan2, dist, floor

from ..api import valid_position
from ..task_graph import TOOL_FOR_BLOCK, has_tool
from .survival import SOLID_FLOORS


MAX_DESCENT = 16
MAX_ORE_DESCENT = 36
MAX_LOCAL_DROP = 3
WAYPOINT_RADIUS = 8
SCOUT_RETURN_RADIUS = 32
LOCAL_ROUTE_LENGTH = 5
ESCAPE_RUN_LENGTH = 4
OPEN = {"air", "cave_air"}
WATER_BLOCKS = ("water", "bubble_column", "kelp", "kelp_plant", "seagrass", "tall_seagrass")
HAZARD_BLOCKS = ("magma_block", "campfire", "soul_campfire", "lava", "fire", "soul_fire", "cactus")
TERRAIN_DAMAGE = {"hot_floor", "in_fire", "campfire", "lava", "cactus"}
TERRAIN = {"stone", "deepslate", "andesite", "granite", "diorite", "tuff",
           "dirt", "grass_block", "cobblestone", "cobbled_deepslate"}
WALK_SUPPORT = TERRAIN | SOLID_FLOORS
SIDES = ((1, 0), (-1, 0), (0, 1), (0, -1))
ACCESS_SKILLS = {"open_ore_access", "open_item_access"}
SUPPORT_BLOCKS = ("cobblestone", "dirt", "cobbled_deepslate", "stone", "deepslate", "andesite", "granite",
                  "diorite", "tuff")


def chunk_at(pos):
    return floor(pos[0] / 16), floor(pos[2] / 16)


def scout_destinations(pos):
    x, z = chunk_at(pos)
    return [((x + dx) * 16 + 8, (z + dz) * 16 + 8)
            for dx, dz in ((1, 0), (0, 1), (-1, 0), (0, -1))]


def survey_cell(pos):
    return tuple(floor(axis / 8) for axis in pos)


def terrain_damage(world):
    for event in reversed(world.get("events", {}).get("events", [])):
        if event.get("type") in {"death", "spawn", "respawn"}:
            break
        source = event.get("source")
        if event.get("type") == "hurt" and isinstance(source, str) and source in TERRAIN_DAMAGE:
            return source
    return None


def frontier_distance(start, visited, blocked, *, from_chunk):
    """Number of known chunks to cross to another unexplored frontier."""
    pending = deque([(start, 0)])
    seen = {start, from_chunk}
    while pending:
        origin, steps = pending.popleft()
        for dx, dz in SIDES:
            target = (origin[0] + dx, origin[1] + dz)
            if (origin, target) in blocked or target in seen:
                continue
            if target not in visited:
                return steps + 1
            seen.add(target)
            pending.append((target, steps + 1))
    return None


def crosses_water(origin, goal, liquids):
    """Reject a nearby stretch of observed water on the direct approach."""
    x, y, z = origin
    dx, dz = goal[0] - x, goal[2] - z
    distance = dist((dx, dz), (0, 0))
    if distance < 2:
        return False
    water_columns = {(wx, wz) for wx, wy, wz in liquids if floor(y) - 2 <= wy <= floor(y)}
    cells = dict.fromkeys((floor(x + dx * step / distance), floor(z + dz * step / distance))
                          for step in range(1, min(12, floor(distance)) + 1))
    wet = [cell in water_columns for cell in cells]
    return any(left and right for left, right in zip(wet, wet[1:]))


def can_descend(feet, goal, *, max_depth=MAX_DESCENT):
    if feet is None:
        return False
    x, y, z = feet
    gx, gy, gz = goal
    return 1 <= y - floor(gy) <= max_depth and dist((x, z), (gx, gz)) <= 8


def local_walk(landing):
    return {"pos": list(landing), "range": 0.5, "arrive_within": 0.9, "land_on_block": True}


def waypoint_walk(landing):
    return {**local_walk(landing), "waypoint": True}


def waypoint_cells(pos, blocks, avoided, *, radius=WAYPOINT_RADIUS):
    """Stage on observed dry floors. The executor checks the landing and headroom."""
    origin = tuple(map(floor, pos))
    for (x, y, z), support in blocks.items():
        landing = (x, y + 1, z)
        center = (x + 0.5, y + 1, z + 0.5)
        if (landing in avoided or landing == origin or not dry_support(support)
                or dist(pos, center) > radius):
            continue
        clearance = (landing, (x, y + 2, z))
        if all(cell not in blocks or blocks[cell]["name"] in OPEN for cell in clearance):
            yield landing, sum(cell not in blocks for cell in clearance)


def ore_approach_cost(pos, ore):
    x, y, z = map(floor, pos)
    horizontal = dist((x, z), (ore[0], ore[2]))
    depth = max(0, y - ore[1])
    return 2 * max(0, horizontal - 8) + max(0, depth - MAX_ORE_DESCENT) + 0.05 * (horizontal + depth)


def local_control(origin, landing, *, sprint=False):
    dx, dz = origin[0] - (landing[0] + 0.5), origin[2] - (landing[2] + 0.5)
    jump = landing[1] > floor(origin[1])
    duration = round(dist((dx, dz), (0, 0)) * (185 if sprint else 230))
    args = {"forward": True, "jump": jump, "yaw": atan2(dx, dz), "ms": max(100, min(900 if sprint else 400, duration)),
            "land_at": list(landing)}
    if sprint:
        args["sprint"] = True
    return args


def dry_support(block):
    return (block.get("name") in WALK_SUPPORT
            and (block.get("properties") or {}).get("waterlogged") not in (True, "true"))


def step_clearance(origin, landing):
    x, y, z = landing
    if y < origin[1]:
        return [(x, height, z) for height in range(origin[1] + 1, y - 1, -1)]
    cells = [(x, y, z), (x, y + 1, z)]
    if y > origin[1]:
        cells.append((origin[0], y + 1, origin[2]))
    return cells


def enemy_gap(pos, enemies):
    return min(dist(pos, enemy) for enemy in enemies)


def escape_runs(pos, blocks, enemies):
    """Prefer a clear straight run that increases distance from nearby mobs."""
    x, y, z = map(floor, pos)
    start_gap = enemy_gap(pos, enemies)
    options = []
    for dx, dz in SIDES:
        missing = 0
        for stride in range(1, ESCAPE_RUN_LENGTH + 1):
            sx, sz = x + dx * stride, z + dz * stride
            if not dry_support(blocks.get((sx, y - 1, sz), {})):
                break
            clearance = [blocks.get((sx, height, sz)) for height in (y, y + 1)]
            if any(block and block["name"] not in OPEN for block in clearance):
                break
            missing += clearance.count(None)
            gap = enemy_gap((sx + 0.5, y, sz + 0.5), enemies)
            if gap < start_gap - 0.1:
                break
            if gap >= start_gap + 0.25:
                args = local_control(pos, (sx, y, sz), sprint=True)
                args.update(escape_from=enemies, check_landing=bool(missing))
                options.append((gap - 0.2 * missing, args))
    return [args for _, args in sorted(options, key=lambda option: option[0], reverse=True)]


def escape_route(pos, blocks, enemies, allowed, *, seek_cover=False):
    """Find a dry route away from threats, with turns and changes in height."""
    origin = tuple(map(floor, pos))
    initial_gap = enemy_gap(pos, enemies)
    order = count()
    frontier = [(0, next(order), origin, ())]
    visited = set()
    best = None
    while frontier:
        cost, _, cell, path = heappop(frontier)
        if cell in visited:
            continue
        visited.add(cell)
        gap = enemy_gap((cell[0] + 0.5, cell[1], cell[2] + 0.5), enemies)
        if path and gap >= initial_gap + 0.25:
            cover = (sum(has_cover((cell[0] + 0.5, cell[1], cell[2] + 0.5), enemy, blocks)
                         for enemy in enemies) if seek_cover else 0)
            score = gap + cover * 2 - 0.15 * cost
            if best is None or score > best[0]:
                best = score, path
        if len(path) == LOCAL_ROUTE_LENGTH:
            continue
        for landing, _, weight in _neighbors(cell, blocks, {}, (), clear=False):
            gap = enemy_gap((landing[0] + 0.5, landing[1], landing[2] + 0.5), enemies)
            args = {"land_at": list(landing)}
            if (landing in visited or gap < max(1, initial_gap - 0.2)
                    or (not path and not allowed("control", args))):
                continue
            heappush(frontier, (cost + weight, next(order), landing, (*path, landing)))
    if best is None:
        return None
    waypoints = []
    start = previous = origin
    for cell in best[1]:
        dx, dy, dz = (a - b for a, b in zip(cell, previous))
        run_x, run_z = previous[0] - start[0], previous[2] - start[2]
        can_extend = (waypoints and dy == 0 and cell[1] == start[1]
                      and dx * run_x + dz * run_z == abs(run_x) + abs(run_z)
                      and dist(start, cell) <= ESCAPE_RUN_LENGTH)
        if can_extend:
            waypoints[-1] = cell
        else:
            waypoints.append(cell)
            start = previous
        previous = cell
    landing, *following = waypoints
    args = local_control(pos, landing, sprint=landing[1] == origin[1])
    args["escape_from"] = enemies
    if following:
        args["escape_route"] = [list(cell) for cell in following]
    return args


def passed_escape_waypoint(start, landing, pos, on_ground):
    """Catch a waypoint crossed between status samples, including sprint overshoot."""
    if floor(pos[1]) != landing[1] or (floor(start[1]) != landing[1] and on_ground is False):
        return False
    axis = 0 if floor(start[0]) != landing[0] else 2
    across = 2 - axis
    if floor(pos[across]) != landing[across]:
        return False
    forward = landing[axis] > floor(start[axis])
    advance = (floor(pos[axis]) - landing[axis]) * (1 if forward else -1)
    return 0 <= advance <= 1


def _terrain_step(landing, clearance, blocks, counts, allowed, *, clear, reserved=(), repair=False,
                  jump_from=None, prefer_control=False):
    x, y, z = landing
    support = (x, y - 1, z)
    floor_block = blocks.get(support)
    solids = [cell for cell in clearance if cell in blocks and blocks[cell]["name"] not in OPEN]
    for cell in solids:
        block = blocks[cell]
        if (not clear or cell in reserved or block["name"] not in TERRAIN or "dig" not in block
                or not has_tool(counts, TOOL_FOR_BLOCK.get(block["name"]))):
            return None
    moves = [("move_to", local_walk(landing))]
    if jump_from is not None and landing[1] >= jump_from[1] - 1:
        origin = [jump_from[0] + 0.5, jump_from[1], jump_from[2] + 0.5]
        control = ("control", local_control(origin, landing))
        moves.insert(0 if prefer_control or y == jump_from[1] else 1, control)
    move = next((move for move in moves if allowed(*move)), None)
    if move is None:
        return None
    if floor_block is not None and not dry_support(floor_block):
        if repair and floor_block["name"] in OPEN:
            return _repair_support(support, blocks, counts, allowed)
        return None
    unknown = next((cell for cell in (support, *clearance) if cell not in blocks), None)
    if unknown is not None:
        if prefer_control and not clear and floor_block is not None and move[0] == "control":
            # Evasion can check the missing clearance and move in the same action.
            action = ("control", {**move[1], "check_landing": True})
        else:
            action = ("get_block", {"pos": list(unknown)})
    elif solids:
        action = ("dig", {"pos": list(solids[0]), "collect": False})
    else:
        action = move
    return action if allowed(*action) else None


def _repair_support(support, blocks, counts, allowed):
    item = next((name for name in SUPPORT_BLOCKS if counts.get(name)), None)
    if not item:
        return None
    x, y, z = support
    neighbors = [(x, y - 1, z), *((x + dx, y, z + dz) for dx, dz in SIDES)]
    if any(blocks.get(cell, {}).get("name") in WALK_SUPPORT for cell in neighbors):
        action = ("place", {"pos": list(support), "item": item})
        return action if allowed(*action) else None
    for cell in neighbors:
        action = ("get_block", {"pos": list(cell)})
        if cell not in blocks and allowed(*action):
            return action
    return None


def mining_floor(target, blocks, counts, expected, allowed):
    """Check the block that will catch drops from a face mined from above."""
    x, y, z = target
    below = (x, y - 1, z)
    info = blocks.get(below)
    if info is None:
        args = {"pos": list(below)}
        return ("get_block", args) if allowed("get_block", args) else None
    if info["name"] in WALK_SUPPORT and (info.get("properties") or {}).get("waterlogged") not in (True, "true"):
        return True
    if info["name"] in OPEN:
        material = next((name for name in SUPPORT_BLOCKS if counts.get(name) and name != expected), None)
        if material:
            # The mining face itself supplies the top attachment for the catch block.
            args = {"pos": list(below), "item": material}
            if allowed("place", args):
                return "place", args
    return None


def descent_step(feet, goal, blocks, counts, allowed, *, reserved=(), max_depth=MAX_DESCENT, repair=False,
                 route=None, clear=True):
    """Find a way around a ledge or confirm a lower landing before opening it."""
    if not can_descend(feet, goal, max_depth=max_depth):
        return None
    def closer_below(cell):
        return cell[1] < feet[1] and dist(cell, goal) < dist(feet, goal)

    if action := _short_route(feet, blocks, counts, allowed, closer_below, reserved, route=route, clear=clear):
        return action
    x, y, z = feet
    gx, _, gz = goal
    sides = sorted(SIDES, key=lambda side: dist((x + side[0], z + side[1]), (gx, gz)))
    # Probe one column at a time. Air under the first step can still have a
    # lower floor, as in Mineflayer Pathfinder's getLandingBlock.
    for dx, dz in sides:
        sx, sz = x + dx, z + dz
        for drop in range(1, MAX_LOCAL_DROP + 1):
            landing = (sx, y - drop, sz)
            support = blocks.get((sx, y - drop - 1, sz), {})
            clearance = step_clearance(feet, landing)
            if _clearance_cost(clearance, blocks, counts, reserved, clear=clear) is None:
                break
            if support.get("name") not in OPEN:
                action = _terrain_step(landing, clearance, blocks, counts, allowed, clear=clear, reserved=reserved,
                                       jump_from=feet)
                if action:
                    return action
                break
    if repair:
        for dx, dz in sides:
            landing = (x + dx, y - 1, z + dz)
            action = _terrain_step(landing, step_clearance(feet, landing), blocks, counts, allowed,
                                   clear=True, reserved=reserved, repair=True, jump_from=feet)
            if action:
                return action
    return None


def _clearance_cost(clearance, blocks, counts, reserved, *, clear=True):
    cost = 0
    for cell in clearance:
        block = blocks.get(cell)
        if block is None:
            cost += 1
        elif block["name"] not in OPEN:
            if (not clear or cell in reserved or block["name"] not in TERRAIN or "dig" not in block
                    or not has_tool(counts, TOOL_FOR_BLOCK.get(block["name"]))):
                return None
            cost += 3
    return cost


def _neighbors(cell, blocks, counts, reserved, *, clear=True):
    x, y, z = cell
    for dx, dz in SIDES:
        sx, sz = x + dx, z + dz
        for dy in (0, 1, -1, -2, -3):
            landing = (sx, y + dy, sz)
            if dy < -1 and any(blocks.get((sx, height, sz), {}).get("name") not in OPEN
                               for height in range(y + dy, y - 1)):
                continue
            if not dry_support(blocks.get((sx, y + dy - 1, sz), {})):
                continue
            clearance = step_clearance(cell, landing)
            cost = _clearance_cost(clearance, blocks, counts, reserved, clear=clear)
            if cost is not None:
                yield landing, clearance, 1 + cost + abs(dy) * 0.4


def _short_route(feet, blocks, counts, allowed, reaches, reserved, *, route=None, clear=True):
    """Compare short three-dimensional routes by movement, probes and digging."""
    order = count()
    frontier = [(0, 0, next(order), (feet,), None)]
    visited = set()
    while frontier:
        cost, length, _, path, first = heappop(frontier)
        cell = path[-1]
        if (cell, length) in visited:
            continue
        visited.add((cell, length))
        if first is not None and reaches(cell):
            if route is not None:
                route.extend(path)
            return first
        if length == LOCAL_ROUTE_LENGTH:
            continue
        for landing, clearance, weight in _neighbors(cell, blocks, counts, reserved, clear=clear):
            if landing in path or (landing, length + 1) in visited:
                continue
            action = first or _terrain_step(landing, clearance, blocks, counts, allowed, clear=clear,
                                            reserved=reserved, jump_from=feet,
                                            prefer_control=landing[1] == feet[1])
            if action:
                heappush(frontier, (cost + weight, length + 1, next(order), (*path, landing), action))
    return None


def clear_sight(start, end, blocks, *, require_known=False, solid_only=False):
    first, last = tuple(map(floor, start)), tuple(map(floor, end))
    samples = max(1, int(dist(start, end) * 6))
    for n in range(1, samples):
        cell = tuple(floor(a + (b - a) * n / samples) for a, b in zip(start, end))
        if cell not in (first, last):
            block = blocks.get(cell)
            occluded = dry_support(block or {}) if solid_only else block and block["name"] not in OPEN
            if (block is None and require_known) or occluded:
                return False
    return True


def has_cover(pos, enemy, blocks):
    return not clear_sight((pos[0], pos[1] + 1.5, pos[2]),
                           (enemy[0], enemy[1] + 1.5, enemy[2]), blocks, solid_only=True)


def block_in_reach(cell, target, blocks, *, require_known=False, eye_reach=False):
    x, y, z = cell
    feet = (x + 0.5, y, z + 0.5)
    eye = (feet[0], y + 1.62, feet[2])
    face = tuple(p + 0.5 for p in target)
    support = (x, y - 1, z)
    reach = dist(eye, face) if eye_reach else dist(feet, target)
    return (reach <= 3 and support != tuple(target) and dry_support(blocks.get(support, {}))
            and clear_sight(eye, face, blocks, require_known=require_known))


def mining_stance(feet, ore, blocks, counts, allowed, *, reserved=(), route=None, clear=True, eye_reach=False):
    """Move to a nearby dry position with an unobstructed view of the block."""
    def reaches(cell):
        return block_in_reach(cell, ore, blocks, require_known=clear, eye_reach=eye_reach)

    if dist(feet, ore) <= LOCAL_ROUTE_LENGTH + 3 and not reaches(feet):
        return _short_route(feet, blocks, counts, allowed, reaches, set(reserved) | {tuple(ore)}, route=route,
                            clear=clear)
    return None


def mining_route_step(feet, landing, blocks, counts, allowed, *, reserved, clear=True):
    return _terrain_step(landing, step_clearance(feet, landing), blocks, counts, allowed,
                         clear=clear, reserved=reserved, jump_from=feet)


def pickup_step(feet, goal, blocks, counts, allowed, *, reserved=()):
    """Bring the player onto a supported neighboring cell at a drop's height."""
    dest = tuple(map(floor, goal))
    if abs(feet[0] - dest[0]) + abs(feet[2] - dest[2]) == 1 and abs(feet[1] - dest[1]) <= 1:
        x, y, z = dest
        clearance = [(x, y, z), (x, y + 1, z)]
        if y < feet[1]:
            clearance.append((x, y + 2, z))
        elif y > feet[1]:
            clearance.append((feet[0], feet[1] + 2, feet[2]))
        if action := _terrain_step(dest, clearance, blocks, counts, allowed, clear=True, reserved=reserved,
                                   jump_from=feet, prefer_control=True):
            return action
    if dist(dest, feet) <= LOCAL_ROUTE_LENGTH:
        def reaches(cell):
            return cell[1] == dest[1] and dist((cell[0] + 0.5, cell[2] + 0.5), (goal[0], goal[2])) <= 0.8

        if not reaches(feet):
            action = _short_route(feet, blocks, counts, allowed, reaches, reserved)
            if action:
                return action
    return descent_step(feet, goal, blocks, counts, allowed, reserved=reserved, repair=True)


def return_step(feet, landing, blocks, counts, allowed):
    """Recheck a known adjacent step before returning to a fork."""
    return _terrain_step(landing, step_clearance(feet, landing), blocks, counts, allowed,
                         clear=False, repair=True, jump_from=feet)


def local_exits(feet, blocks, counts, allowed, reserved, *, away=None):
    """Find neighboring level or uphill steps when long-distance navigation fails."""
    x, y, z = feet
    sides = SIDES if away is None else sorted(SIDES, key=lambda side: dist((x + side[0], z + side[1]),
                                                                          (away[0], away[2])), reverse=True)
    for height in ((y, y - 1, y + 1) if away is not None else (y + 1, y)):
        for dx, dz in sides:
            sx, sz = x + dx, z + dz
            if away is not None and dist((sx, sz), (away[0], away[2])) <= dist((x, z), (away[0], away[2])):
                continue
            clearance = [(sx, height + 1, sz), (sx, height, sz)]
            if height > y:
                clearance.insert(0, (x, y + 2, z))
            elif height < y:
                clearance.append((sx, height + 2, sz))
            action = _terrain_step((sx, height, sz), clearance, blocks, counts, allowed,
                                   clear=away is None, reserved=reserved, jump_from=feet,
                                   prefer_control=away is not None)
            if action:
                yield action


def walk_edge(decision, execution, status):
    """Extract two adjacent, observed stair cells from a verified movement."""
    if (decision.get("action") not in {"move_to", "control"} or execution.get("status") != "success"):
        return None
    proof = execution.get("verification", {})
    start = proof.get("start_pos", status.get("pos"))
    end = proof.get("actual_pos")
    if not proof.get("verified") or not valid_position(start) or not valid_position(end):
        return None
    source, target = tuple(map(floor, start)), tuple(map(floor, end))
    if abs(source[1] - target[1]) > 1 or abs(source[0] - target[0]) + abs(source[2] - target[2]) != 1:
        return None
    key = (status.get("username"), proof.get("dimension", status.get("dimension")))
    return key, source, target


def remember_access_step(parents, source, target):
    if source[1] < target[1] or target in parents:
        return False
    ancestor = source
    while ancestor in parents and ancestor != target:
        ancestor = parents[ancestor]
    if ancestor == target:
        return False
    parents[target] = source
    return True


def load_access_parents(path):
    """Load verified descents from an earlier trace as waypoints to check again."""
    parents = {}
    with path.open(encoding="utf-8-sig") as stream:
        for line in stream:
            if not line.strip():
                continue
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError("A trace row must be an object")
            decision = row.get("decision") or {}
            if row.get("type") != "trace" or decision.get("reason", "").partition(" ")[0] not in ACCESS_SKILLS:
                continue
            status = row["observation"]["world"]["status"]
            edge = walk_edge(decision, row["execution"], status)
            if edge:
                key, source, target = edge
                remember_access_step(parents.setdefault(key, {}), source, target)
    return parents
