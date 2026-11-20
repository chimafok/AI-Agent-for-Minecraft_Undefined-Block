import asyncio
import math
import time
from dataclasses import dataclass

from .api import GameError
from .world import cell, position

AIR = {"air", "cave_air", "void_air"}
HAZARDS = {"lava", "fire", "soul_fire", "powder_snow", "magma_block", "campfire",
           "soul_campfire", "cactus", "sweet_berry_bush", "pointed_dripstone", "portal",
           "nether_portal", "end_portal"}
FLOORS = {"stone", "cobblestone", "cobbled_deepslate", "deepslate", "grass_block", "dirt",
          "coarse_dirt", "rooted_dirt", "podzol", "sand", "red_sand", "gravel", "andesite",
          "diorite", "granite", "tuff", "calcite", "obsidian", "netherrack", "bedrock",
          "terracotta", "snow_block", "end_stone", "dripstone_block", "clay", "sandstone"}
PASSABLE = AIR | {"short_grass", "tall_grass", "fern", "large_fern", "torch", "wall_torch"}
WATER = {"water", "seagrass", "tall_seagrass", "kelp", "kelp_plant", "bubble_column"}
SCAN_REACH = 12


@dataclass(frozen=True)
class Boundary:
    x: float
    z: float
    radius: float

    def contains(self, pos, margin=0):
        return self.radius > margin and math.hypot(pos[0] - self.x, pos[2] - self.z) <= self.radius - margin


@dataclass(frozen=True)
class Hazard:
    target: tuple
    cells: tuple
    safe: bool
    unknown: bool


class Probe:
    def __init__(self, api, bounds=None):
        self.api = api
        self.bounds = bounds or {}
        self.cache = {}
        self.scope = None
        self.remembered = {}
        self.failed = {}

    def enter(self, snap):
        if self.scope != snap.scope:
            self.scope = snap.scope
            self.cache.clear()
            self.failed.clear()
            self.remembered.clear()

    def inside(self, snap, pos, margin=0):
        border = self.bounds.get(snap.scope[2])
        return border.contains(pos, margin) if border else not self.bounds

    async def block(self, snap, point, *, renewed=False):
        if snap.scope != self.scope or not self.inside(snap, point):
            return {}
        key = (snap.scope, tuple(point))
        now = time.monotonic()
        if not renewed and key in self.cache and now - self.cache[key][0] < 1.5:
            return self.cache[key][1]
        try:
            value = await self.api.observe("get_block", {"pos": list(point)})
        except GameError:
            return {}
        if self.scope == snap.scope and self.api.session == snap.scope[0]:
            self.cache[key] = now, value
            if len(self.cache) > 4096:
                self.cache.pop(next(iter(self.cache)))
            return value
        return {}

    def invalidate(self, point=None):
        # 方块变化可能同时改变邻格支撑和可见性。
        self.cache.clear()
        if point is not None:
            self.remembered.pop(tuple(point), None)

    def defer(self, name, target, seconds=25):
        now = time.monotonic()
        if len(self.failed) >= 2048:
            self.failed = {key: until for key, until in self.failed.items() if until > now}
            if len(self.failed) >= 2048:
                self.failed.pop(next(iter(self.failed)))
        self.failed[(name, target)] = now + seconds

    def deferred(self, name, target):
        return self.failed.get((name, target), 0) > time.monotonic()

    async def visible(self, snap, types, *, extra=None):
        if snap.scope != self.scope:
            return []
        origin = cell(snap.pos)
        args = {"types": sorted(types), "radius": 23, "limit": 48, **(extra or {})}
        result = await self.api.observe("find_blocks", args)
        if snap.scope != self.scope or self.api.session != snap.scope[0]:
            return []
        hits = []
        for block in result.get("blocks", ()):
            pos = position(block.get("pos"))
            if pos is not None and block.get("name") in types:
                point = cell(pos)
                if (max(abs(a - b) for a, b in zip(point, origin)) <= SCAN_REACH
                        and self.inside(snap, point, 1)):
                    hits.append((block["name"], point))
        return sorted(set(hits), key=lambda hit: math.dist(hit[1], snap.pos))

    async def floor_check(self, snap, point):
        x, y, z = point
        values = await asyncio.gather(*(self.block(snap, (x, y + dy, z)) for dy in (-1, 0, 1)))
        names = tuple(entry.get("name") for entry in values)
        floor, feet, head = names
        solid = floor in FLOORS or bool(floor and floor.endswith(("_planks", "_log", "_wood")))
        safe = solid and feet in PASSABLE and head in PASSABLE and self.inside(snap, point, 1)
        return Hazard(tuple(point), names, safe, None in names)

    async def pit_check(self, snap, delta):
        home = cell(snap.pos)
        dx, dz = delta
        return tuple(await asyncio.gather(*(
            self.floor_check(snap, (home[0] + dx * step, home[1], home[2] + dz * step))
            for step in (1, 2)
        )))

    async def approach(self, snap, target, *, retreat=False):
        home = cell(snap.pos)
        if not self.inside(snap, target, 1):
            return None
        dx, dz = target[0] - home[0], target[2] - home[2]
        steps = []
        for axis in sorted(((dx, 0), (0, dz)), key=lambda d: -max(map(abs, d))):
            step = tuple((v > 0) - (v < 0) for v in axis)
            if step != (0, 0):
                steps.append(step)
        if retreat:
            steps.extend(((1, 0), (-1, 0), (0, 1), (0, -1)))
        for dx, dz in dict.fromkeys(steps):
            near, far = await self.pit_check(snap, (dx, dz))
            if near.safe:
                if far.safe and math.dist(far.target, target) < math.dist(near.target, target):
                    return far.target
                return near.target
            for dy in (-1, 1):
                point = (home[0] + dx, home[1] + dy, home[2] + dz)
                if (await self.floor_check(snap, point)).safe:
                    return point
        return None

    async def explore(self, snap):
        for dx, dz in ((1, 0), (0, 1), (-1, 0), (0, -1)):
            near, far = await self.pit_check(snap, (dx, dz))
            for hit in (far, near):
                if hit.safe and not self.deferred("explore", hit.target):
                    return hit.target
        return None
