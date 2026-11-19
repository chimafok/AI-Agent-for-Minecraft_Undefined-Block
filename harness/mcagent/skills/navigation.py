"""Plan horizontal exploration and verified local routes through terrain."""
import json
from math import atan2, dist, floor

from ..api import valid_position
from ..task_graph import TOOL_FOR_BLOCK, has_tool
from .survival import SOLID_FLOORS


MAX_DESCENT = 16
OPEN = {"air", "cave_air"}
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


def can_descend(feet, goal):
    if feet is None:
        return False
    x, y, z = feet
    gx, gy, gz = goal
    return 1 <= y - floor(gy) <= MAX_DESCENT and dist((x, z), (gx, gz)) <= 8


def local_walk(landing):
    return {"pos": list(landing), "range": 0.5, "arrive_within": 0.9, "land_on_block": True}


def _terrain_step(landing, clearance, blocks, counts, allowed, *, clear, reserved=(), repair=False, jump_from=None):
    x, y, z = landing
    support = (x, y - 1, z)
    floor_block = blocks.get(support)
    solids = [cell for cell in clearance if cell in blocks and blocks[cell]["name"] not in OPEN]
    for cell in solids:
        block = blocks[cell]
        if (not clear or cell in reserved or block["name"] not in TERRAIN or "dig" not in block
                or not has_tool(counts, TOOL_FOR_BLOCK.get(block["name"]))):
            return None
    move = ("move_to", local_walk(landing))
    if not allowed(*move):
        if jump_from is None:
            return None
        yaw = atan2(jump_from[0] - x, jump_from[2] - z)
        move = ("control", {"forward": True, "jump": y >= jump_from[1], "yaw": yaw, "ms": 400,
                            "land_at": list(landing)})
        if not allowed(*move):
            return None
    if floor_block is not None and floor_block["name"] not in WALK_SUPPORT:
        if repair and floor_block["name"] in OPEN:
            return _repair_support(support, blocks, counts, allowed)
        return None
    unknown = next((cell for cell in (support, *clearance) if cell not in blocks), None)
    if unknown is not None:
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


def descent_step(feet, goal, blocks, counts, allowed, *, reserved=()):
    """Inspect, open or descend one adjacent step toward a block or an entity."""
    if not can_descend(feet, goal):
        return None
    x, y, z = feet
    gx, _, gz = goal
    sides = sorted(SIDES, key=lambda side: dist((x + side[0], z + side[1]), (gx, gz)))
    for dx, dz in sides:
        sx, sz = x + dx, z + dz
        clearance = [(sx, height, sz) for height in (y + 1, y, y - 1)]
        action = _terrain_step((sx, y - 1, sz), clearance, blocks, counts, allowed, clear=True, reserved=reserved,
                               jump_from=feet)
        if action:
            return action
    return None


def return_step(feet, landing, blocks, counts, allowed):
    """Recheck the landing and jumping clearance before returning up a known step."""
    x, y, z = landing
    clearance = [(x, y, z), (x, y + 1, z), (feet[0], feet[1] + 2, feet[2])]
    return _terrain_step(landing, clearance, blocks, counts, allowed, clear=False, repair=True, jump_from=feet)


def local_exits(feet, blocks, counts, allowed, reserved, *, away=None):
    """Find neighboring level or uphill steps when long-distance navigation fails."""
    x, y, z = feet
    sides = SIDES if away is None else sorted(SIDES, key=lambda side: dist((x + side[0], z + side[1]),
                                                                          (away[0], away[2])), reverse=True)
    for height in (y + 1, y):
        for dx, dz in sides:
            sx, sz = x + dx, z + dz
            if away is not None and dist((sx, sz), (away[0], away[2])) <= dist((x, z), (away[0], away[2])):
                continue
            clearance = [(sx, height + 1, sz), (sx, height, sz)]
            if height > y:
                clearance.insert(0, (x, y + 2, z))
            action = _terrain_step((sx, height, sz), clearance, blocks, counts, allowed,
                                   clear=away is None, reserved=reserved, jump_from=feet)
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
    if abs(source[1] - target[1]) != 1 or abs(source[0] - target[0]) + abs(source[2] - target[2]) != 1:
        return None
    key = (status.get("username"), proof.get("dimension", status.get("dimension")))
    return key, source, target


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
                if source[1] == target[1] + 1:
                    parents.setdefault(key, {})[target] = source
    return parents
