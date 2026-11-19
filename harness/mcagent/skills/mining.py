"""Find a walkable step down to a blocked ore vein through observed terrain."""
from math import dist

from ..api import valid_position
from ..task_graph import TOOL_FOR_BLOCK, has_tool


ORE_MATERIALS = {"raw_iron", "raw_gold", "coal", "diamond", "redstone", "lapis", "emerald"}
VEIN_RADIUS = 3
ORE_APPROACH_TIMEOUT_MS = 15000
MAX_DESCENT = 16
ROUTE_ERRORS = {"stalled", "timeout", "path_not_found", "postcondition_failed", "out_of_reach", "out_of_range"}
OPEN = {"air", "cave_air"}
TERRAIN = {"stone", "deepslate", "andesite", "granite", "diorite", "tuff",
           "dirt", "grass_block", "cobblestone", "cobbled_deepslate"}
SIDES = ((1, 0), (-1, 0), (0, 1), (0, -1))


def failed_ore_route(decision, error):
    skill, _, item = decision.get("reason", "").partition(" ")
    if (decision.get("action") == "move_to" and skill == "approach_resource"
            and item in ORE_MATERIALS and error.get("code") in ROUTE_ERRORS):
        pos = decision["args"].get("pos")
        if valid_position(pos, block=True):
            return item, tuple(pos)
    return None


def in_blocked_vein(pos, failed):
    return any(dist(pos, goal) <= VEIN_RADIUS for goal in failed)


def descent_step(feet, ore, blocks, counts, allowed):
    """Inspect support and clearance, then clear one block or move down one level."""
    x, y, z = feet
    ox, oy, oz = ore
    if not 2 <= y - oy <= MAX_DESCENT or dist((x, z), (ox, oz)) > 8:
        return None
    sides = sorted(SIDES, key=lambda side: dist((x + side[0], z + side[1]), (ox, oz)))
    for dx, dz in sides:
        sx, sz = x + dx, z + dz
        landing = [sx, y - 1, sz]
        support = (sx, y - 2, sz)
        clearance = [(sx, height, sz) for height in (y + 1, y, y - 1)]
        floor_block = blocks.get(support)
        if floor_block is not None and floor_block["name"] not in TERRAIN:
            continue
        if any((block := blocks.get(cell)) and block["name"] not in OPEN
               and (block["name"] not in TERRAIN or "dig" not in block
                    or not has_tool(counts, TOOL_FOR_BLOCK.get(block["name"]))) for cell in clearance):
            continue
        move = ("move_to", {"pos": landing, "range": 0.5, "arrive_within": 0.9})
        if not allowed(*move):
            continue
        for cell in [support, *clearance]:
            if cell not in blocks:
                action = ("get_block", {"pos": list(cell)})
                break
        else:
            solid = next((cell for cell in clearance if blocks[cell]["name"] not in OPEN), None)
            action = ("dig", {"pos": list(solid), "collect": False}) if solid else move
        if allowed(*action):
            return action
    return None
