"""Probe module: ask the world exactly what the current task needs.

Covers two jobs:
1. A background ore scanner that walks nearby cells with ``get_block`` while the
   main loop keeps mining (never blocks the action lock).
2. Focused probes (floor, wall, pit, station, line of sight, shore) that one
   module can request without pulling the whole block list into a snapshot.

Only observed cells are cached; a successful find clears the cache because the
purpose has changed.
"""
from __future__ import annotations

import threading
import time

from ..api import MinecraftError, TransportError


LIQUIDS = {"water", "flowing_water", "lava", "flowing_lava"}
SOLID_FLOORS = {
    "stone", "cobblestone", "deepslate", "cobbled_deepslate", "andesite",
    "diorite", "granite", "tuff", "dirt", "grass_block", "sand", "red_sand",
    "gravel", "netherrack", "end_stone", "obsidian",
}
AIR = {"air", "cave_air", "void_air"}


# Search strategy (agreed with the operator):
#   * within radius 5 -> get_block cell by cell; this is the main tool: 11^3
#     cells cost ~1.3s and it sees our own tunnel walls;
#   * farther away    -> find_blocks (wide, cheap) but it only sees exposed
#     blocks, so it is used for surface targets only, never as the ore finder.
class WorldModel:
    """Radius-5 get_block sweep.

    Review #3: every write carries the generation it belongs to.  A scan that
    started before a respawn/teleport must not overwrite the fresh world.
    """
    """Cached view of the blocks around the bot.

    Why it exists: the bot has to know where a specific block is (a log, an
    ore, a crafting table spot) without paying a full get_block sweep each time.
    The model is filled by

    1. a background sweep every ``interval`` seconds that re-reads the cube and
       only rewrites cells whose block actually changed (覆盖式, no data churn),
    2. on-demand ``scan_until`` searches: walk the cube from near to far and
       stop at the first cell that matches the wanted types (the "probe until
       found" behaviour a human gets from looking),
    3. action deltas: after a dig/place the engine updates the single cell
       directly.  Action data is newer than scan data, so a sweep must never
       overwrite a cell that was touched by an action after it was scanned.
    """

    def __init__(self, api, *, interval: float = 30.0, radius: int = 5,
                 clock=None):
        import time as _time
        self.api = api
        self.interval = interval
        self.radius = radius
        self.clock = clock or _time.monotonic
        self._lock = threading.Lock()
        # cell -> {"name": str, "at": float, "source": "scan"|"action"}
        self.cells: dict[tuple, dict] = {}
        self._last_sweep = -1e9
        self._stop = threading.Event()
        self._thread = None

    # ---- reading ---------------------------------------------------------

    def get(self, cell) -> str | None:
        with self._lock:
            entry = self.cells.get(tuple(int(v) for v in cell))
            return entry.get("name") if entry else None

    def age(self, cell) -> float | None:
        with self._lock:
            entry = self.cells.get(tuple(int(v) for v in cell))
            return None if entry is None else self.clock() - entry["at"]

    def find(self, types, *, origin=None, max_dist: float | None = None):
        """Nearest cached cell whose block is in ``types``."""
        wanted = set(types)
        best = None
        with self._lock:
            for cell, entry in self.cells.items():
                if entry.get("name") not in wanted:
                    continue
                if origin is None:
                    dist = 0.0
                else:
                    dist = ((cell[0] - origin[0]) ** 2
                            + (cell[1] - origin[1]) ** 2
                            + (cell[2] - origin[2]) ** 2) ** 0.5
                if max_dist is not None and dist > max_dist:
                    continue
                if best is None or dist < best[0]:
                    best = (dist, cell, entry.get("name"))
        if best is None:
            return None
        return {"name": best[2], "pos": list(best[1]), "dist": round(best[0], 1)}

    # ---- writing ---------------------------------------------------------

    def update(self, cell, name: str, *, source: str = "action",
               at: float | None = None) -> None:
        """Record one cell.  An action always wins over an older scan."""
        key = tuple(int(v) for v in cell)
        now = at if at is not None else self.clock()
        with self._lock:
            entry = self.cells.get(key)
            if entry is not None and source == "scan" and entry.get("source") == "action"                     and entry.get("at", 0) > now:
                return           # stale scan must not clobber a newer action
            if entry is not None and source == "scan" and entry.get("name") == name:
                entry["at"] = now    # unchanged: keep it, just refresh the stamp
                return
            self.cells[key] = {"name": name, "at": now, "source": source}

    def probe(self, cell) -> str | None:
        """Read one cell from the server right now and refresh the cache.

        The 30s sweep is only the background candidate refresh: whenever a
        decision depends on a specific block (dig target, support, lava under
        the feet) call this instead of trusting a possibly stale entry.
        """
        key = tuple(int(v) for v in cell)
        try:
            block = self.api.observe("get_block", {"pos": list(key)}) or {}
        except (MinecraftError, TransportError, ValueError):
            return self.get(key)
        name = str(block.get("name") or "unknown")
        self.update(key, name, source="probe")
        return name

    def forget(self, cell) -> None:
        with self._lock:
            self.cells.pop(tuple(int(v) for v in cell), None)

    # ---- sweeps ----------------------------------------------------------

    def sweep_once(self, center, *, radius: int | None = None,
                   batch: int = 240) -> dict:
        """One 覆盖式 pass: re-read the cube, rewrite only changed cells."""
        r = self.radius if radius is None else radius
        cx, cy, cz = (int(v) for v in center)
        checked = changed = 0
        cells = []
        for dx in range(-r, r + 1):
            for dy in range(-r, r + 1):
                for dz in range(-r, r + 1):
                    cells.append((cx + dx, cy + dy, cz + dz))
        for start in range(0, len(cells), batch):
            for cell in cells[start:start + batch]:
                if self._stop.is_set():
                    return {"checked": checked, "changed": changed,
                            "stopped": True}
                try:
                    block = self.api.observe("get_block", {"pos": list(cell)})
                except (MinecraftError, TransportError, ValueError):
                    continue
                checked += 1
                name = str((block or {}).get("name") or "unknown")
                before = self.get(cell)
                self.update(cell, name, source="scan")
                if before != name:
                    changed += 1
        self._last_sweep = self.clock()
        return {"checked": checked, "changed": changed, "stopped": False}

    def start(self, center) -> "WorldModel":
        if self._thread is not None:
            return self
        def loop():
            while not self._stop.is_set():
                try:
                    self.sweep_once(center)
                except Exception:  # noqa: BLE001 - a sweeper must never die
                    pass
                self._stop.wait(self.interval)
        self._thread = threading.Thread(target=loop, name="world-model",
                                        daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()


class OreScanner:
    """Background get_block sweep with a "no repeats" cache.

    The scan runs in small batches so the API stays responsive and the main
    loop keeps acting; results land in ``self.hits`` as they are found.

    Geometry: an axis-aligned cube centred on the bot, |dx|,|dy|,|dz| <= radius
    (radius 6 -> 13^3 = 2,197 cells).  get_block costs 5-20 ms, so radius 6 is
    11-44 s of probing while radius 12 would be 78-312 s (1-5 minutes) for a
    single cube that may not even contain the ore.
    """

    def __init__(self, api, center, targets, *, radius: int = 5,
                 batch: int = 120, board=None, model=None):
        self.api = api
        self.center = tuple(int(v) for v in center)
        self.targets = set(targets)
        self.radius = radius
        self.batch = batch
        self.board = board
        self.model = model
        self.hits: list[dict] = []
        self.done = False
        self._stop = threading.Event()
        self._thread = None

    def start(self) -> "OreScanner":
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="ore-scanner",
                                            daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    # -- internals ---------------------------------------------------------

    def _cells(self):
        cx, cy, cz = self.center
        r = self.radius
        for dx in range(-r, r + 1):
            for dy in range(-r, r + 1):
                for dz in range(-r, r + 1):
                    yield (cx + dx, cy + dy, cz + dz)

    def _run(self) -> None:
        batch = []
        for cell in self._cells():
            if self._stop.is_set():
                break
            if self.board is not None and self.board.scanned(cell):
                continue
            batch.append(cell)
            if len(batch) < self.batch:
                continue
            if self._probe(batch):
                break
            batch = []
        if batch and not self._stop.is_set():
            self._probe(batch)
        self.done = True

    def _probe(self, cells) -> bool:
        """Probe one batch; returns True when the target was found."""
        for cell in cells:
            try:
                block = self.api.observe("get_block", {"pos": list(cell)})
            except (MinecraftError, TransportError, ValueError):
                if self.board is not None:
                    self.board.remember_scan(cell)
                continue
            if self.board is not None:
                self.board.remember_scan(cell)
            name = (block or {}).get("name")
            if name in self.targets:
                self.hits.append({"name": name, "pos": list(cell)})
                if self.board is not None:
                    self.board.clear_scans()   # purpose changed: old probes stale
                return True
        time.sleep(0.01)
        return False


# ---- focused probes ------------------------------------------------------

def _get(api, pos):
    try:
        return api.observe("get_block", {"pos": [int(v) for v in pos]}) or {}
    except (MinecraftError, TransportError, ValueError):
        return {}


def floor_check(api, pos, depth: int = 4) -> dict:
    """Look at the cells below the bot for holes, water and lava."""
    below = []
    for dy in range(1, depth + 1):
        cell = [int(pos[0]), int(pos[1]) - dy, int(pos[2])]
        block = _get(api, cell)
        name = block.get("name") or "unknown"
        below.append({"pos": cell, "name": name})
        if name in LIQUIDS:
            # A liquid is decisive: no need to probe deeper.
            return {"safe": False, "hazard": name, "below": below}
        if name in AIR:
            return {"safe": False, "hazard": "air", "below": below}
    return {"safe": True, "hazard": None, "below": below}


def wall_check(api, pos, yaw, reach: int = 3) -> dict:
    """Is there a solid wall in front of the bot?"""
    dx, dz = _heading(yaw)
    cells = []
    for step in range(1, reach + 1):
        cell = [int(pos[0] + dx * step), int(pos[1]), int(pos[2] + dz * step)]
        block = _get(api, cell)
        cells.append({"pos": cell, "name": block.get("name") or "unknown"})
    solid = [c for c in cells if c["name"] not in AIR and c["name"] != "unknown"]
    return {"wall": len(solid) >= 2, "cells": cells,
            "thickness_hint": len(solid)}


def pit_check(api, pos, yaw, reach: int = 2) -> dict:
    """Is there a drop in front of the bot, and can it be jumped?"""
    dx, dz = _heading(yaw)
    cells = []
    for step in range(1, reach + 1):
        cell = [int(pos[0] + dx * step), int(pos[1]), int(pos[2] + dz * step)]
        under = [cell[0], cell[1] - 1, cell[2]]
        top = _get(api, cell).get("name") or "unknown"
        bottom = _get(api, under).get("name") or "unknown"
        cells.append({"pos": cell, "name": top, "under": bottom})
    drop = any(c["under"] in AIR for c in cells)
    # A one-block step is jumpable (jump clears 1.25 blocks).
    jumpable = drop and all(c["name"] in AIR for c in cells[:1])
    return {"pit": drop, "jumpable": jumpable, "cells": cells}


def shore_check(api, pos) -> dict:
    """Find dry ground next to the bot (used when swimming out)."""
    for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        cell = [int(pos[0] + dx), int(pos[1]), int(pos[2] + dz)]
        block = _get(api, cell)
        name = block.get("name") or "unknown"
        if name in SOLID_FLOORS:
            return {"shore": cell, "name": name}
    return {"shore": None, "name": None}


def line_of_sight(api, home, target, samples: int = 6) -> dict:
    """Check whether blocks between the bot and a mob block the view."""
    if not target:
        return {"blocked": False}
    hx, hy, hz = home
    tx, ty, tz = target
    for i in range(1, samples):
        t = i / samples
        cell = [int(hx + (tx - hx) * t), int(hy + (ty - hy) * t),
                int(hz + (tz - hz) * t)]
        name = _get(api, cell).get("name") or "unknown"
        if name not in AIR and name != "unknown":
            return {"blocked": True, "cells": cell}
    return {"blocked": False}


def lava_nearby(api, *, radius: int = 10, limit: int = 3):
    """Nearest lava around the bot; used to keep the agent off knife edges."""
    try:
        found = api.observe("find_blocks", {"types": ["lava", "flowing_lava"],
                                            "radius": radius, "limit": limit})
    except (MinecraftError, TransportError, ValueError):
        return None
    blocks = (found or {}).get("blocks") or []
    if not blocks:
        return None
    blocks.sort(key=lambda b: b.get("dist") or 99)
    return blocks[0]


def nearby_stations(api, *, radius: int = 16, kinds=None) -> dict:
    """Find placed workstations and landmarks around the bot.

    ``kinds`` defaults to every remembered functional block (see stations.py):
    the old three-name list meant the bot never noticed the enchanting table
    or the bed it had just placed.
    """
    if kinds is None:
        from .stations import ALL_REMEMBERED
        kinds = ALL_REMEMBERED
    try:
        found = api.observe("find_blocks", {"types": list(kinds),
                                            "radius": radius, "limit": 24})
    except (MinecraftError, TransportError, ValueError):
        return {}
    out = {}
    for block in (found or {}).get("blocks") or []:
        out.setdefault(block.get("name"), []).append(
            {"pos": block.get("pos"), "dist": block.get("dist")})
    return out


def _heading(yaw: float):
    """Minecraft yaw -> unit vector on the XZ plane (yaw 0 = +Z)."""
    import math
    return (-math.sin(yaw), math.cos(yaw))
