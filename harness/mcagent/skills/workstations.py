"""Placement and reach rules shared by planning and execution."""
from math import floor

from ..api import valid_position
from ..exploration import rank_targets
from ..task_graph import TOOL_FOR_BLOCK, has_tool
from .survival import SOLID_FLOORS


WORKSTATION_REACH = 4.5
STATION_FAILURES = {"need_crafting_table", "no_window", "stalled", "path_not_found",
                    "out_of_reach", "out_of_range"}
PLACEMENT_CELLS = ((1, 0), (0, 1), (-1, 0), (0, -1))
FREE_CELLS = {"air", "cave_air"}
CLEARABLE = SOLID_FLOORS - {"sand", "gravel"}


def stations(world, name):
    # /craft opens a table automatically. Use the nearest observed table for
    # the same choice when preparing a craft or attributing a failure.
    if name == "crafting_table":
        return rank_targets(world, [name], limit=64, risk_weight=0)
    return rank_targets(world, [name], limit=64)


def within_reach(target):
    return target["distance"] <= WORKSTATION_REACH


def failed_crafting_table(decision, error):
    if decision["action"] != "craft" or error.get("code") not in STATION_FAILURES:
        return None
    table = error.get("details", {}).get("table")
    if not valid_position(table, block=True):
        table = decision["args"].get("station_pos")
    return tuple(table) if valid_position(table, block=True) else None


def placement(world, name, recent, allowed=lambda *_: True):
    """Prefer a verified adjacent spot. Probe each missing fact at most once per round."""
    pos = world["status"].get("pos")
    if not valid_position(pos):
        return None
    x, y, z = map(floor, pos)
    cells = [[x + dx, y, z + dz] for dx, dz in PLACEMENT_CELLS]
    observed = {tuple(t["pos"]): t["name"] for t in rank_targets(
        world, radius=4, include_open_cells=True, limit=100)}
    probed, stale = set(), set()
    for row in recent:
        cell = row.get("args", {}).get("pos")
        if not valid_position(cell, block=True):
            continue
        if row.get("action") == "get_block":
            probed.add(tuple(cell))
            stale.discard(tuple(cell))
        elif row.get("action") == "dig" and (row.get("error") or {}).get("code") == "nothing_to_dig":
            stale.add(tuple(cell))
        elif row.get("action") in {"dig", "place"} and not row.get("error"):
            probed.discard(tuple(cell))
    for cell in cells:
        if tuple(cell) in stale and allowed("get_block", {"pos": cell}):
            return "get_block", {"pos": cell}
    counts = world["inventory"]["counts"]
    spare = None
    for cell in cells:
        support = (cell[0], y - 1, cell[2])
        if observed.get(support) not in SOLID_FLOORS:
            continue
        block = observed.get(tuple(cell))
        place = {"item": name, "pos": cell}
        if block in FREE_CELLS and allowed("place", place):
            return "place", place
        dig = {"pos": cell, "collect": True}
        if (spare is None and block in CLEARABLE and has_tool(counts, TOOL_FOR_BLOCK.get(block))
                and allowed("dig", dig)):
            spare = dig
    for cell in cells:
        support = (cell[0], y - 1, cell[2])
        query = {"pos": cell}
        if (observed.get(support) in SOLID_FLOORS and tuple(cell) not in observed and tuple(cell) not in probed
                and allowed("get_block", query)):
            return "get_block", query
    if spare is not None:
        return "dig", spare
    for cell in cells:
        support = [cell[0], y - 1, cell[2]]
        query = {"pos": support}
        if tuple(support) not in observed and tuple(support) not in probed and allowed("get_block", query):
            return "get_block", query
    default = {"item": name}
    if allowed("place", default) and not any(r.get("action") == "place" and r.get("args") == default for r in recent):
        return "place", default
    return None
