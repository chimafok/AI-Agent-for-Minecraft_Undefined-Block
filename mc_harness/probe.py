import asyncio
import json
import math
import time
from collections import deque
from dataclasses import dataclass
from itertools import chain, islice, product

from .api import GameError
from .world import cell, position, stand_position

AIR = {"air", "cave_air", "void_air"}
HAZARDS = {"lava", "fire", "soul_fire", "powder_snow", "magma_block", "campfire",
           "soul_campfire", "cactus", "sweet_berry_bush", "pointed_dripstone", "portal",
           "nether_portal", "end_portal"}
FLOORS = {"stone", "cobblestone", "cobbled_deepslate", "deepslate", "grass_block", "dirt",
          "coarse_dirt", "rooted_dirt", "podzol", "sand", "red_sand", "gravel", "andesite",
          "diorite", "granite", "tuff", "calcite", "obsidian", "netherrack", "bedrock",
          "terracotta", "snow_block", "end_stone", "dripstone_block", "clay", "sandstone"}
FLOORS.update({prefix + ore for prefix in ("", "deepslate_")
               for ore in ("iron_ore", "copper_ore", "coal_ore", "diamond_ore")})
PASSABLE = AIR | {"short_grass", "tall_grass", "fern", "large_fern", "leaf_litter", "torch", "wall_torch"}
WATER = {"water", "seagrass", "tall_seagrass", "kelp", "kelp_plant", "bubble_column"}
STONE = {"stone", "cobblestone", "deepslate", "cobbled_deepslate", "blackstone"}
SCAN_REACH = 12
STONE_REACH = 5
SCAN_OFFSETS = sorted(product(range(-SCAN_REACH, SCAN_REACH + 1), repeat=3),
                      key=lambda offset: sum(axis * axis for axis in offset))
SCAN_REFRESH = 120
WAYPOINT_RANGE = 0.3
CARDINAL = ((1, 0), (-1, 0), (0, 1), (0, -1))
PLACEMENT_OFFSETS = sorted(
    ((dx, dz) for dx in range(-2, 3) for dz in range(-2, 3) if 0 < dx * dx + dz * dz <= 5),
    key=lambda step: step[0] * step[0] + step[1] * step[1],
)


def solid_ground(name):
    return name in FLOORS or bool(name and name.endswith(("_planks", "_log", "_wood")))


def wet_block(block):
    return (block.get("name") in WATER
            or (block.get("properties") or {}).get("waterlogged") in (True, "true"))


def standing_support(block):
    name = block.get("name")
    if solid_ground(name):
        return True
    if name and name.endswith("_leaves"):
        props = block.get("properties") or {}
        distance = props.get("distance")
        return props.get("persistent") is True or (type(distance) is int and 1 <= distance < 7)
    return False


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
    def __init__(self, api, bounds=None, *, cube_batch=0):
        self.api = api
        self.bounds = bounds or {}
        self.cube_batch = cube_batch
        self.cache = {}
        self.block_reads = {}
        self.block_revision = 0
        self.cube_seen = {}
        self.cube_ores = {}
        self.cube_stones = {}
        self.visible_cache = {}
        self.scope = None
        self.remembered = {}
        self.failed = {}
        self.walked = deque(maxlen=24)

    def enter(self, snap):
        if self.scope != snap.scope:
            self.scope = snap.scope
            self.cache.clear()
            self.cube_seen.clear()
            self.cube_ores.clear()
            self.cube_stones.clear()
            self.visible_cache.clear()
            self.failed.clear()
            self.remembered.clear()
            self.walked.clear()

    def remember_stand(self, snap):
        if (snap.status.get("on_ground") and not snap.status.get("in_water")
                and not snap.status.get("submerged")):
            point = cell(snap.pos)
            if not self.walked or self.walked[-1] != point:
                self.walked.append(point)

    def inside(self, snap, pos, margin=0):
        border = self.bounds.get(snap.scope[2])
        return border.contains(pos, margin) if border else not self.bounds

    async def block(self, snap, point, *, renewed=False):
        if snap.scope != self.scope or not self.inside(snap, point):
            return {}
        point = tuple(point)
        key = (snap.scope, point)
        now = time.monotonic()
        if not renewed and key in self.cache and now - self.cache[key][0] < 1.5:
            return self.cache[key][1]
        revision = self.block_revision
        reading_key = key, revision
        if reading := self.block_reads.get(reading_key):
            return await asyncio.shield(reading)
        reading = self.block_reads[reading_key] = asyncio.get_running_loop().create_future()
        value = {}
        try:
            result = await self.api.observe("get_block", {"pos": list(point)})
            if (self.scope == snap.scope and self.api.session == snap.scope[0]
                    and revision == self.block_revision):
                value = result
                self.cache[key] = now, value
                if len(self.cache) > 4096:
                    self.cache.pop(next(iter(self.cache)))
                name = value.get("name")
                if self.cube_batch and isinstance(name, str):
                    self.cube_seen[point] = now
                    if name.endswith("_ore"):
                        self.cube_ores[point] = name
                    else:
                        self.cube_ores.pop(point, None)
                    if name in STONE and math.dist(point, snap.pos) <= STONE_REACH:
                        self.cube_stones[point] = name
                    else:
                        self.cube_stones.pop(point, None)
        except GameError:
            pass
        finally:
            self.block_reads.pop(reading_key, None)
            reading.set_result(value)
        return value

    def invalidate(self, point=None):
        # 方块变化可能同时改变邻格支撑和可见性。
        self.cache.clear()
        self.visible_cache.clear()
        self.block_revision += 1
        if point is not None:
            point = tuple(point)
            self.remembered.pop(point, None)
            self.cube_seen.pop(point, None)
            self.cube_ores.pop(point, None)
            self.cube_stones.pop(point, None)
        else:
            self.cube_seen.clear()
            self.cube_ores.clear()
            self.cube_stones.clear()

    async def scan_cube(self, observer):
        center_scope = None
        remaining = iter(())
        retry_at = 0
        interval = 0.04 if self.cube_batch >= 16 else 0.1
        while True:
            snap = observer.latest
            if not observer.usable(snap) or snap.scope != self.scope:
                await asyncio.sleep(0.1)
                continue
            origin = cell(snap.pos)
            now = time.monotonic()
            if center_scope != (snap.scope, origin) or now >= retry_at:
                if center_scope != (snap.scope, origin):
                    self.cube_seen = {point: stamp for point, stamp in self.cube_seen.items()
                                      if max(abs(a - b) for a, b in zip(point, origin)) <= SCAN_REACH + 3}
                    self.cube_ores = {point: name for point, name in self.cube_ores.items()
                                      if point in self.cube_seen}
                    self.cube_stones = {point: name for point, name in self.cube_stones.items()
                                        if math.dist(point, snap.pos) <= STONE_REACH}
                center_scope = snap.scope, origin
                retry_at = float("inf")
                x, y, z = origin
                remaining = ((x + dx, y + dy, z + dz) for dx, dy, dz in SCAN_OFFSETS)
            selected = (point for point in remaining if self.inside(snap, point)
                        and now - self.cube_seen.get(point, -math.inf) >= SCAN_REFRESH)
            batch = tuple(islice(selected, self.cube_batch))
            if batch:
                await asyncio.gather(*(self.block(snap, point) for point in batch))
                await asyncio.sleep(interval)
            else:
                if retry_at == float("inf"):
                    retry_at = now + 15
                await asyncio.sleep(0.25)

    def mineral_hits(self, snap, types):
        if snap.scope != self.scope or self.api.session != snap.scope[0]:
            return []
        origin = cell(snap.pos)
        hits = [(name, point) for point, name in chain(self.cube_ores.items(), self.cube_stones.items()) if name in types
                and max(abs(a - b) for a, b in zip(point, origin)) <= SCAN_REACH
                and self.inside(snap, point, 1)]
        return sorted(hits, key=lambda hit: math.dist(hit[1], snap.pos))

    async def ore_candidates(self, snap, types):
        try:
            exposed = await self.visible(snap, types)
        except GameError:
            exposed = []
        names = {point: name for name, point in self.mineral_hits(snap, types)}
        names.update((point, name) for name, point in exposed)
        hits = [(name, point) for point, name in names.items()]
        return sorted(hits, key=lambda hit: (math.dist(hit[1], snap.pos), hit[1]))

    async def clear_mining_face(self, snap, target):
        x, y, z = snap.pos
        eye = x, y + 1.62, z
        center = tuple(axis + 0.5 for axis in target)
        steps = max(1, math.ceil(math.dist(eye, center) * 8))
        crossings = {cell(tuple(a + (b - a) * i / steps for a, b in zip(eye, center)))
                     for i in range(steps)}
        crossings.discard(tuple(target))
        blocks = await asyncio.gather(*(self.block(snap, point) for point in crossings))
        return all(block.get("name") in PASSABLE and not wet_block(block) for block in blocks)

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
        key = origin, json.dumps(args, sort_keys=True)
        now = time.monotonic()
        self.visible_cache = {key: entry for key, entry in self.visible_cache.items() if now - entry[0] < 1.5}
        if key in self.visible_cache:
            return sorted(self.visible_cache[key][1], key=lambda hit: math.dist(hit[1], snap.pos))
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
        self.visible_cache[key] = now, frozenset(hits)
        return sorted(self.visible_cache[key][1], key=lambda hit: math.dist(hit[1], snap.pos))

    def recent_visible(self, snap, name):
        if snap.scope != self.scope or self.api.session != snap.scope[0]:
            return []
        origin = cell(snap.pos)
        now = time.monotonic()
        hits = {hit for (center, _), (stamp, entries) in self.visible_cache.items()
                if center == origin and now - stamp < 1.5 for hit in entries if hit[0] == name}
        if self.cube_batch and (name.endswith("_ore") or name in STONE):
            hits.update(self.mineral_hits(snap, {name}))
        return sorted(hits, key=lambda hit: math.dist(hit[1], snap.pos))

    async def floor_check(self, snap, point, *, renewed=False):
        x, y, z = point
        values = await asyncio.gather(*(self.block(snap, (x, y + dy, z), renewed=renewed) for dy in (-1, 0, 1)))
        names = tuple(entry.get("name") for entry in values)
        _, feet, head = names
        safe = (standing_support(values[0]) and feet in PASSABLE and head in PASSABLE
                and not any(wet_block(block) for block in values[1:]) and self.inside(snap, point, 1))
        return Hazard(tuple(point), names, safe, None in names)

    async def place_check(self, snap, point, *, renewed=False):
        x, y, z = point
        home = cell(snap.pos)
        if (x, z) == (home[0], home[2]) or not self.inside(snap, point, 1):
            return False
        support, target = await asyncio.gather(
            self.block(snap, (x, y - 1, z), renewed=renewed), self.block(snap, point, renewed=renewed),
        )
        return solid_ground(support.get("name")) and target.get("name") in AIR

    async def pit_check(self, snap, delta):
        home = cell(snap.pos)
        dx, dz = delta
        return tuple(await asyncio.gather(*(
            self.floor_check(snap, (home[0] + dx * step, home[1], home[2] + dz * step))
            for step in (1, 2)
        )))

    def waypoint_available(self, snap, point, *, retreat=False):
        # API 在距离不超过 range + 0.5 时会直接返回。
        return (math.dist(snap.pos, stand_position(point)) > WAYPOINT_RANGE + 0.5
                and (retreat or not (self.deferred("move_to", point) or self.deferred("avoid_return", point))))

    async def step_up_clearance(self, snap, point):
        x, y, z = cell(snap.pos)
        if (point[1] != y + 1 or abs(point[0] - x) + abs(point[2] - z) != 1
                or not snap.status.get("on_ground")):
            return False
        ceiling = await self.block(snap, (x, y + 2, z))
        return ceiling.get("name") in PASSABLE and not wet_block(ceiling)

    async def enclosed_mining_step(self, snap, point):
        home = cell(snap.pos)
        x, y, z = point
        dx, dz = x - home[0], z - home[2]
        if abs(dx) + abs(dz) != 1:
            return False
        top = max(home[1], y) + 1
        walls = [(x + sx, height, z + sz)
                 for sx, sz in ((dx, dz), (dz, -dx), (-dz, dx))
                 for height in range(y, top + 1)]
        shell = await asyncio.gather(*(self.block(snap, block) for block in
                                       [*walls, (x, top + 1, z), (x, y - 1, z)]))
        return all(solid_ground(block.get("name")) and not wet_block(block) for block in shell)

    async def surface_mining_step(self, snap, point):
        if snap.scope[2] != "overworld" or snap.status.get("is_day") is not True:
            return False
        home_x, home_y, home_z = cell(snap.pos)
        x, y, z = point
        dx, dz = x - home_x, z - home_z
        if y != home_y - 1 or abs(dx) + abs(dz) != 1:
            return False
        overhead = await asyncio.gather(*(self.block(snap, (home_x, home_y + h, home_z))
                                          for h in (2, 4, 6)))
        if not all((block.get("name") in PASSABLE or (block.get("name") or "").endswith("_leaves"))
                   and not wet_block(block) for block in overhead):
            return False
        walls = [(x + a, h, z + b) for a, b in ((dx, dz), (dz, -dx), (-dz, dx))
                 for h in (y, y - 1)]
        shell = await asyncio.gather(*(self.block(snap, block) for block in [*walls, (x, y - 1, z)]))
        return all(solid_ground(block.get("name")) and not wet_block(block) for block in shell)

    async def dry_destination(self, snap, points):
        for point in points:
            if (self.waypoint_available(snap, point) and self.inside(snap, point, 1)
                    and not self.deferred("mining_detour", point) and (await self.floor_check(snap, point)).safe):
                return point
        return None

    async def canopy_descent(self, snap, *, obstruction=False, max_drop=3):
        x, y, z = cell(snap.pos)
        support = await self.block(snap, (x, y - 1, z))
        if not (support.get("name") or "").endswith(("_leaves", "_log")):
            return None
        candidates, blocked = [], []
        if max_drop > 3 and (snap.status.get("health", 0) < 18 or not snap.status.get("on_ground")):
            max_drop = 3
        levels = range(-max_drop - 1, 2)
        for dx, dz in CARDINAL:
            column = dict(zip(levels, await asyncio.gather(*(
                self.block(snap, (x + dx, y + offset, z + dz)) for offset in levels
            ))))
            for drop in range(1, max_drop + 1):
                point = (x + dx, y - drop, z + dz)
                landing = column[-drop - 1]
                if (self.inside(snap, point, 1) and self.waypoint_available(snap, point)
                        and not self.deferred("explore", point) and standing_support(landing)):
                    if drop > 3 and not solid_ground(landing.get("name")):
                        continue
                    if not all(column[level].get("name") in PASSABLE
                               and not wet_block(column[level]) for level in range(-drop, 1)):
                        continue
                    head = column[1].get("name")
                    if head in PASSABLE and not wet_block(column[1]):
                        candidates.append((not solid_ground(landing.get("name")), drop, point))
                        break
                    leaf = point[0], y + 1, point[2]
                    if (obstruction and head and head.endswith("_leaves")
                            and not wet_block(column[1]) and not self.deferred("dig", leaf)):
                        blocked.append((drop, leaf, head))
                        break
        if obstruction:
            return min(blocked)[1:] if blocked and not candidates else None
        return min(candidates)[2] if candidates else None

    async def approach(self, snap, target, *, retreat=False, avoid=()):
        home = cell(snap.pos)
        if not self.inside(snap, target, 1):
            return None
        if not retreat and target[1] <= home[1] - 2:
            lower = await self.canopy_descent(snap)
            if lower is not None and lower not in avoid:
                return lower
        dx, dz = target[0] - home[0], target[2] - home[2]
        steps = []
        for axis in sorted(((dx, 0), (0, dz)), key=lambda d: -max(map(abs, d))):
            step = tuple((v > 0) - (v < 0) for v in axis)
            if step != (0, 0):
                steps.append(step)
        if retreat:
            steps.extend(CARDINAL)
        for dx, dz in dict.fromkeys(steps):
            near, far = await self.pit_check(snap, (dx, dz))
            if near.safe:
                if (far.safe and far.target not in avoid and self.waypoint_available(snap, far.target, retreat=retreat)
                        and math.dist(far.target, target) < math.dist(near.target, target)):
                    return far.target
                if near.target not in avoid and self.waypoint_available(snap, near.target, retreat=retreat):
                    return near.target
            for dy in (-1, 1):
                point = (home[0] + dx, home[1] + dy, home[2] + dz)
                if (point not in avoid and self.waypoint_available(snap, point, retreat=retreat)
                        and (await self.floor_check(snap, point)).safe):
                    return point
        return None

    async def explore(self, snap):
        lower = await self.canopy_descent(snap)
        if lower is not None:
            return lower
        x, y, z = cell(snap.pos)
        for dx, dz in CARDINAL:
            point = (x + dx, y - 1, z + dz)
            if (not self.waypoint_available(snap, point) or self.deferred("explore", point)
                    or not (await self.floor_check(snap, point)).safe):
                continue
            clearance = await self.block(snap, (point[0], y + 1, point[2]))
            if clearance.get("name") in PASSABLE and not wet_block(clearance):
                return point
        for dx, dz in CARDINAL:
            near, far = await self.pit_check(snap, (dx, dz))
            if not near.safe:
                continue
            for hit in (far, near):
                if hit.safe and self.waypoint_available(snap, hit.target) and not self.deferred("explore", hit.target):
                    return hit.target
        for dx, dz in CARDINAL:
            point = (x + dx, y + 1, z + dz)
            if (self.waypoint_available(snap, point) and not self.deferred("explore", point)
                    and (await self.floor_check(snap, point)).safe):
                return point
        return None
