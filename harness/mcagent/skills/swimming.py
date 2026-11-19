"""Use short, synchronous control inputs to get out of water."""
from collections import deque
from math import atan2, cos, dist, floor, pi, sin

from ..api import valid_position
from ..exploration import rank_targets
from ..task_graph import TOOL_FOR_BLOCK, has_tool
from .navigation import OPEN, TERRAIN
from .survival import SOLID_FLOORS


SHORE_FLOORS = SOLID_FLOORS | {"sand", "red_sand", "gravel", "mud"}
SWIM_MS = 1100
SEARCH_DISTANCE = 20


class SwimRoute:
    """Remember progress for the whole swim, including successful strokes."""

    def __init__(self):
        self.positions = deque(maxlen=6)
        self.rejected_banks = set()
        self.searched = set()
        self.search = None
        self.bank = None
        self.stalled = False

    def observe(self, pos, recent):
        if not recent or not valid_position(pos):
            return False
        last = recent[-1]
        args = last.get("args", {})
        if last.get("reason") == "leave_water_clear obstruction" and last.get("action") == "dig" and not last.get("error"):
            self.positions.clear()
            self.stalled = False
        if last.get("action") != "control" or "yaw" not in args or not last.get("reason", "").startswith("leave_water "):
            return False
        self.positions.append(tuple(pos))
        self.bank = args.get("shore_at")
        direction = heading(args["yaw"])
        if args.get("swim_search"):
            if self.search is None or self.search[0] != direction:
                self.search = direction, last.get("swim_start", pos)
            origin = self.search[1]
            if dist((origin[0], origin[2]), (pos[0], pos[2])) >= SEARCH_DISTANCE:
                self.searched.add(direction)
        else:
            self.search = None
        first = self.positions[0]
        looping = (len(self.positions) == self.positions.maxlen
                   and len({water_cell(point) for point in self.positions}) <= 2
                   and dist(first, pos) < 1)
        if not looping:
            self.stalled = False
            return False
        self.stalled = True
        for row in recent:
            route = row.get("args", {})
            if row.get("reason") == "leave_water shore":
                if "shore_at" in route:
                    self.rejected_banks.add(water_cell(route["shore_at"]))
                elif route.get("swim_search"):
                    self.searched.add(heading(route["yaw"]))
        self.positions.clear()
        return True

    def snapshot(self):
        return {"stalled": self.stalled, "rejected_banks": sorted(self.rejected_banks),
                "searched": sorted(self.searched), "bank": self.bank}


def in_water(status):
    return not status.get("in_vehicle") and (status.get("in_water") is True or status.get("submerged") is True)


def on_dry_ground(status):
    return status.get("in_water") is False and not in_water(status) and status.get("on_ground") is True


def water_cell(pos):
    return floor(pos[0]), floor(pos[2])


def heading(yaw):
    return round(yaw / (pi / 2)) % 4 if yaw is not None else None


def banks_near(world, route):
    pos = world["status"]["pos"]
    rejected = {tuple(cell) for cell in route.get("rejected_banks", [])}
    blocks = {tuple(b["pos"]): b["name"] for b in rank_targets(world, radius=14, limit=320,
                                                               include_open_cells=True) if b["kind"] == "block"}
    for (x, y, z), block in blocks.items():
        if block not in SHORE_FLOORS or not -0.4 <= y + 1 - pos[1] <= 1.5 or (x, z) in rejected:
            continue
        bank = [x + 0.5, y + 1, z + 0.5]
        if water_cell(pos) == (x, z):
            continue
        cells = ((x, y + 1, z), (x, y + 2, z))
        names = [blocks.get(cell) for cell in cells]
        if all(name is None or name in OPEN for name in names):
            yield bank, [cell for cell, name in zip(cells, names) if name is None]


def shore_probe(world, recent, route, threat=None):
    status = world["status"]
    if not in_water(status) or status.get("submerged") is True:
        return None
    if sum(row.get("reason") == "leave_water_check shore" for row in recent[-3:]) >= 3:
        return None
    pos = status["pos"]
    tried = {tuple(row.get("args", {}).get("pos", ())) for row in recent if row.get("action") == "get_block"}
    for bank, missing in banks_near(world, route):
        if (missing and dist(pos, bank) <= 6 and not any(cell in tried for cell in missing)
                and (threat is None or dist(bank, threat) > dist(pos, threat))):
            return {"pos": list(missing[0])}
    return None


def swim_control(world, recent, last_dry, route=None, threat=None):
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

    route = route or {}
    rejected = {tuple(cell) for cell in route.get("rejected_banks", [])}
    searched = set(route.get("searched", []))
    # Confirm dry foot/head cells. Underwater stone alone is not a bank.
    banks = []
    if valid_position(last_dry) and dist(pos, last_dry) <= 16 and abs(last_dry[1] - pos[1]) <= 2:
        banks.append(last_dry)
    banks.extend(bank for bank, missing in banks_near(world, route) if not missing)
    if threat is not None:
        banks.sort(key=lambda p: dist(p, threat), reverse=True)
    elif route.get("bank") in banks:
        banks.sort(key=lambda bank: bank != route["bank"])
    for bank in banks:
        if water_cell(bank) in rejected or dist((bank[0], bank[2]), (pos[0], pos[2])) < 0.4:
            continue
        yaw = atan2(pos[0] - bank[0], pos[2] - bank[2])
        if heading(yaw) not in failed:
            return "shore", {"forward": True, "jump": True, "yaw": yaw, "ms": SWIM_MS, "shore_at": bank}
    directions = [0, -pi / 2, pi, pi / 2]
    if threat is not None:
        away = atan2(threat[0] - pos[0], threat[2] - pos[2])
        directions.sort(key=lambda angle: cos(angle - away), reverse=True)
    for yaw in directions:
        if heading(yaw) not in failed | searched:
            return "shore", {"forward": True, "jump": True, "yaw": yaw, "ms": SWIM_MS, "swim_search": True}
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


def swim_progress(before, status, yaw, shore=None):
    """Check the fresh position and water state after a control input."""
    start, end = before["pos"], status.get("pos")
    if not valid_position(end):
        return None
    dx, dy, dz = (b - a for a, b in zip(start, end))
    forward = -dx * sin(yaw) - dz * cos(yaw) if yaw is not None else 0
    surfaced = before.get("submerged") is True and status.get("submerged") is False
    dry = on_dry_ground(status)
    if shore is not None:
        goal = (shore[0], shore[2])
        forward = dist((start[0], start[2]), goal) - dist((end[0], end[2]), goal)
    return {"actual_pos": end, "in_water": status.get("in_water"), "submerged": status.get("submerged"),
            "forward_progress": forward, "rise": dy, "dry": dry,
            "progressed": dry or surfaced or (yaw is None and dy >= 0.2) or forward >= 0.2}
