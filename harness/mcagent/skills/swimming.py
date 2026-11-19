"""Use short, synchronous control inputs to get out of water."""
from math import atan2, cos, dist, floor, pi, sin

from ..api import valid_position
from ..exploration import rank_targets
from ..task_graph import TOOL_FOR_BLOCK, has_tool
from .navigation import TERRAIN
from .survival import SOLID_FLOORS


SHORE_FLOORS = SOLID_FLOORS | {"sand", "red_sand", "gravel", "mud"}
SWIM_MS = 1100


def in_water(status):
    return not status.get("in_vehicle") and (status.get("in_water") is True or status.get("submerged") is True)


def on_dry_ground(status):
    return status.get("in_water") is False and not in_water(status) and status.get("on_ground") is True


def water_cell(pos):
    return floor(pos[0]), floor(pos[2])


def heading(yaw):
    return round(yaw / (pi / 2)) % 4 if yaw is not None else None


def swim_control(world, recent, last_dry):
    status = world["status"]
    pos = status.get("pos")
    if not valid_position(pos):
        return None
    cleared = max((index for index, row in enumerate(recent)
                   if row.get("action") == "dig" and not row.get("error")
                   and row.get("reason") == "leave_water_clear obstruction"), default=-1)
    recent = recent[cleared + 1:]
    cell = water_cell(pos)
    failed = {heading(row["args"].get("yaw")) for row in recent
              if row.get("action") == "control" and row.get("error")
              and row.get("reason", "").startswith("leave_water ")
              and tuple(row.get("water_cell", cell)) == cell}
    if status.get("submerged") is True and None not in failed:
        vertical_starts = [row["swim_start"] for row in recent[-3:] if row.get("action") == "control"
                           and row.get("reason", "").startswith("leave_water ")
                           and "yaw" not in row["args"] and row.get("water_cell") == cell
                           and valid_position(row.get("swim_start"))]
        if len(vertical_starts) < 2 or pos[1] - vertical_starts[0][1] >= 0.35:
            return "surface", {"jump": True, "ms": SWIM_MS}

    # A floor close to water level is a shore candidate. Prefer the last
    # position actually observed on land when it is still nearby.
    banks = []
    if valid_position(last_dry) and dist(pos, last_dry) <= 10 and abs(last_dry[1] - pos[1]) <= 2:
        banks.append(last_dry)
    for block in rank_targets(world, sorted(SHORE_FLOORS), radius=12, limit=128):
        if block["kind"] == "block":
            x, y, z = block["pos"]
            if -0.4 <= y + 1 - pos[1] <= 2:
                banks.append([x + 0.5, y + 1, z + 0.5])
    angles = []
    for x, _, z in banks:
        dx, dz = x - pos[0], z - pos[2]
        if dist((dx, dz), (0, 0)) >= 0.4:
            angles.append(atan2(-dx, -dz))
    angles.extend((0, -pi / 2, pi, pi / 2))
    for yaw in angles:
        if heading(yaw) not in failed:
            return "shore", {"forward": True, "jump": True, "yaw": yaw, "ms": SWIM_MS}
    return None


def swim_obstruction(world, recent):
    """Check the overhead cells after swim inputs fail to move the character."""
    status = world["status"]
    pos = status.get("pos")
    if not in_water(status) or not valid_position(pos):
        return None
    x, y, z = map(floor, pos)
    blocks = {tuple(b["pos"]): b for b in rank_targets(world, radius=4, limit=128, include_open_cells=True)
              if b["kind"] == "block"}
    attempted = {(row.get("action"), tuple((row.get("args") or {}).get("pos") or ()))
                 for row in recent if row.get("error")}
    for height in (y + 2, y + 3):
        cell = (x, height, z)
        block = blocks.get(cell)
        if block is None and ("get_block", cell) not in attempted:
            return "get_block", {"pos": list(cell)}
        if (block and block["name"] in TERRAIN and "dig" in block and ("dig", cell) not in attempted
                and has_tool(world["inventory"]["counts"], TOOL_FOR_BLOCK.get(block["name"]))):
            return "dig", {"pos": list(cell), "collect": False}
    return None


def swim_progress(before, status, yaw):
    """Check the fresh position and water state after a control input."""
    start, end = before["pos"], status.get("pos")
    if not valid_position(end):
        return None
    dx, dy, dz = (b - a for a, b in zip(start, end))
    forward = -dx * sin(yaw) - dz * cos(yaw) if yaw is not None else 0
    surfaced = before.get("submerged") is True and status.get("submerged") is False
    dry = on_dry_ground(status)
    return {"actual_pos": end, "in_water": status.get("in_water"), "submerged": status.get("submerged"),
            "forward_progress": forward, "rise": dy, "dry": dry,
            "progressed": dry or surfaced or (yaw is None and dy >= 0.2) or forward >= 0.2}
