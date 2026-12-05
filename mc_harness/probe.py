import asyncio
import json
import math
import time
from collections import deque
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import chain, islice, product

from .api import GameError
from .minerals import MINE_ORES
from .safety import ATTACK_ONLY, IMMEDIATE_THREAT_RADIUS, THROUGH_TERRAIN_THREATS, hostile_entities, nearby_archers
from .world import ARROW_FLIGHT_MAX_AGE, LOW_FLOOR_HEIGHTS, cell, position, stand_cell, stand_position

AIR = {"air", "cave_air", "void_air"}
CAVE_SOLID_BLOCKS = {"sculk", "sculk_catalyst", "moss_block"}
NETHER_PICKAXE_BLOCKS = {
    "netherrack", "crimson_nylium", "warped_nylium", "basalt", "smooth_basalt", "polished_basalt", "bone_block",
    "blackstone", "gilded_blackstone", "polished_blackstone", "chiseled_polished_blackstone",
    "polished_blackstone_bricks", "cracked_polished_blackstone_bricks",
    "nether_bricks", "red_nether_bricks", "chiseled_nether_bricks", "cracked_nether_bricks",
}
NETHER_SOFT_BLOCKS = {
    "soul_soil", "glowstone", "shroomlight", "nether_wart_block", "warped_wart_block",
    "crimson_stem", "warped_stem", "stripped_crimson_stem", "stripped_warped_stem",
    "crimson_hyphae", "warped_hyphae", "stripped_crimson_hyphae", "stripped_warped_hyphae",
}
NETHER_GROUND_COVER = {
    "crimson_roots", "warped_roots", "nether_sprouts", "crimson_fungus", "warped_fungus",
    "brown_mushroom", "red_mushroom",
}
REPLACEABLE_CAVE_COVER = {"vine", "glow_lichen"}
NON_REPLACEABLE_CAVE_COVER = {
    "sculk_vein", "cave_vines", "cave_vines_plant", "weeping_vines", "weeping_vines_plant",
    "twisting_vines", "twisting_vines_plant",
}
HAZARDS = {"lava", "fire", "soul_fire", "powder_snow", "magma_block", "campfire",
           "soul_campfire", "cactus", "sweet_berry_bush", "pointed_dripstone", "portal",
           "nether_portal", "end_portal"}
FLOORS = {"stone", "cobblestone", "cobbled_deepslate", "deepslate", "grass_block", "dirt",
          "coarse_dirt", "rooted_dirt", "podzol", "sand", "red_sand", "gravel", "andesite",
          "diorite", "granite", "tuff", "calcite", "obsidian", "bedrock",
          "terracotta", "snow_block", "end_stone", "dripstone_block", "clay", "sandstone",
          "stone_bricks", "mossy_stone_bricks", "cracked_stone_bricks", "end_portal_frame",
          "end_stone_bricks", "purpur_block", "purpur_pillar"}
FLOORS.update(MINE_ORES, CAVE_SOLID_BLOCKS, NETHER_PICKAXE_BLOCKS, NETHER_SOFT_BLOCKS)
FALLING_BLOCKS = {"sand", "red_sand", "gravel"}
ICE_FLOORS = {"ice", "packed_ice", "blue_ice"}
PASSABLE = AIR | REPLACEABLE_CAVE_COVER | NON_REPLACEABLE_CAVE_COVER | NETHER_GROUND_COVER | {
    "short_grass", "tall_grass", "short_dry_grass", "tall_dry_grass", "fern", "large_fern",
    "leaf_litter", "wildflowers", "bush", "firefly_bush", "pink_petals", "torch", "wall_torch",
}
TORCHES = {"torch", "wall_torch"}
TORCH_PATH_REACH = 7
WATER = {"water", "seagrass", "tall_seagrass", "kelp", "kelp_plant", "bubble_column"}
SHOT_CLEAR_BLOCKS = PASSABLE | WATER
STONE = {"stone", "cobblestone", "deepslate", "cobbled_deepslate", "blackstone"}
SCAN_REACH = 12
TYPED_SCAN_MAX_RADIUS = 128
CUBE_REQUESTS_PER_SECOND = 32
STONE_REACH = 5
OVERWORLD_BUILD_LIMIT = 320
SCAN_OFFSETS = sorted(product(range(-SCAN_REACH, SCAN_REACH + 1), repeat=3),
                      key=lambda offset: sum(axis * axis for axis in offset))


def cube_scan_interval(batch):
    return max(0.04, batch / CUBE_REQUESTS_PER_SECOND)


SCAN_REFRESH = 120
WAYPOINT_RANGE = 0.3
SPRINT_MIN_STEPS = 3
SPRINT_MAX_STEPS = 9
EVADE_MAX_STEPS = 3
COVER_BLOCKS = {"bricks", "stone_bricks", "mossy_stone_bricks", "deepslate_bricks",
                "deepslate_tiles", "smooth_stone", "packed_mud", "mud_bricks", "blackstone"}
CARDINAL = ((1, 0), (-1, 0), (0, 1), (0, -1))
# Grid edges can be longer than the direct distance. Converting positions to cells
# can add one edge per axis.
MINING_THREAT_STEPS = math.ceil(math.sqrt(3) * IMMEDIATE_THREAT_RADIUS) + 3
MINING_SHELTER_READS = 256
MINING_SHELTER_REFRESH = 0.75
MINING_SHELTER_AGE = 1.5
MINING_SHELTER_TIMEOUT = 0.65
MINING_SHELTER_STAND_STEPS = 3
CLIMBING_MOBS = {"spider", "cave_spider"}
FLYING_MOBS = {"blaze", "ghast", "phantom", "wither"}
SWIMMING_MOBS = {"drowned", "guardian", "elder_guardian", "zombie_nautilus"}
PLACEMENT_OFFSETS = sorted(
    ((dx, dz) for dx in range(-2, 3) for dz in range(-2, 3) if 0 < dx * dx + dz * dz <= 5),
    key=lambda step: step[0] * step[0] + step[1] * step[1],
)


def solid_ground(name):
    return name in FLOORS or bool(name and name.endswith(("_planks", "_log", "_wood")))


def solid_placement_support(name):
    return solid_ground(name) or name in ICE_FLOORS


def solid_wall(name):
    return name in COVER_BLOCKS or (solid_ground(name) and name not in FALLING_BLOCKS)


def opening_cells(origin, landing, *, height=2):
    top = max(origin[1], landing[1]) + height - 1
    points = [(landing[0], y, landing[2]) for y in range(landing[1], top + 1)]
    if landing[1] > origin[1]:
        points.append((origin[0], top, origin[2]))
    return tuple(points)


def wet_block(block):
    return (block.get("name") in WATER
            or (block.get("properties") or {}).get("waterlogged") in (True, "true"))


def walk_clearance(block):
    name = block.get("name")
    if name == "snow":
        # A single snow layer has no movement collision.
        layers = (block.get("properties") or {}).get("layers")
        return str(layers) == "1" and not wet_block(block)
    return name in PASSABLE and not wet_block(block)


def thin_snow(block):
    return block.get("name") == "snow" and walk_clearance(block)


def pillar_site_safe(floor, feet, head):
    support = floor.get("name")
    return (solid_ground(support) and support not in FALLING_BLOCKS and not wet_block(floor)
            and all(block.get("name") in PASSABLE and not wet_block(block) for block in (feet, head)))


def standing_support(block):
    name = block.get("name")
    if solid_placement_support(name):
        return True
    if name in LOW_FLOOR_HEIGHTS:
        return not wet_block(block)
    if name and name.endswith("_leaves"):
        props = block.get("properties") or {}
        distance = props.get("distance")
        return props.get("persistent") is True or (type(distance) is int and 1 <= distance < 7)
    return False


def ray_cells(start, end):
    current = list(cell(start))
    delta = [b - a for a, b in zip(start, end)]
    step = [(axis > 0) - (axis < 0) for axis in delta]
    stride = [abs(1 / axis) if axis else math.inf for axis in delta]
    crossing = [(n + (direction > 0) - origin) / length if direction else math.inf
                for n, direction, origin, length in zip(current, step, start, delta)]
    target = cell(end)
    while (first := min(crossing)) < 1:
        for i, distance in enumerate(crossing):
            if abs(distance - first) < 1e-9:
                current[i] += step[i]
                crossing[i] += stride[i]
        point = tuple(current)
        if point == target:
            break
        yield point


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


@dataclass(frozen=True)
class ArrowThreat:
    ident: int
    point: tuple
    direction: tuple
    seconds: float


@dataclass(frozen=True)
class MobApproach:
    origin: tuple
    reached: frozenset
    walls: frozenset
    checked_blocks: frozenset
    can_approach: bool | None
    fully_explored: bool

    def covers_origin(self, origin):
        return origin == self.origin or (self.fully_explored and origin in self.reached)

    def reaches(self, origin, target, *, local):
        if self.covers_origin(origin):
            if target in self.reached:
                return True
            if self.can_approach is False and (local or self.fully_explored):
                return False
        return None


class Probe:
    def __init__(self, api, bounds=None, *, cube_batch=0):
        self.api = api
        self.bounds = bounds or {}
        self.shared_dimensions = set()
        self.cube_batch = cube_batch
        self.cache = {}
        self.block_reads = {}
        self.block_revision = 0
        self.cube_seen = {}
        self.cube_ores = {}
        self.cube_stones = {}
        self.visible_cache = {}
        self.drop_observation = (None, ())
        self.scope = None
        self.remembered = {}
        self.failed = {}
        self.stalled_origin = None
        self.stalled_waypoints = set()
        self.walked = deque(maxlen=24)
        self.visited_stands = set()
        self.torches = {}
        self.mining_shelter_enabled = False
        self.mining_shelter = None
        self.mining_shelter_lock = asyncio.Lock()
        self.cube_requested = asyncio.Event()

    def enter(self, snap):
        if self.scope != snap.scope:
            self.scope = snap.scope
            self.cache.clear()
            self.cube_seen.clear()
            self.cube_ores.clear()
            self.cube_stones.clear()
            self.visible_cache.clear()
            self.invalidate_drops()
            self.failed.clear()
            self.clear_stalled_moves()
            self.remembered.clear()
            self.walked.clear()
            self.visited_stands.clear()
            self.torches.clear()
            self.mining_shelter = None

    def remember_stand(self, snap):
        if (snap.status.get("on_ground") and not snap.status.get("in_water")
                and not snap.status.get("submerged")):
            point = stand_cell(snap)
            self.visited_stands.add(point)
            if not self.walked or self.walked[-1] != point:
                self.walked.append(point)

    def has_mining_light(self, snap):
        if not self.torches or snap.scope != self.scope:
            return False
        home = stand_cell(snap)
        path = [home]
        distance = 0
        for point in reversed(self.walked):
            previous = path[-1]
            if point == previous:
                continue
            horizontal = abs(point[0] - previous[0]) + abs(point[2] - previous[2])
            vertical = abs(point[1] - previous[1])
            if horizontal != 1 or vertical > 1 or distance + horizontal + vertical > TORCH_PATH_REACH - 2:
                break
            distance += horizontal + vertical
            path.append(point)
        return any((x + dx, y + dy, z + dz) in self.torches
                   for x, y, z in path for dx, dz in ((0, 0), *CARDINAL) for dy in (0, 1))

    def inside(self, snap, pos, margin=0):
        return self.inside_dimension(snap.scope[2], pos, margin)

    def inside_dimension(self, dimension, pos, margin=0):
        border = self.bounds.get(dimension)
        return border.contains(pos, margin) if border else self.dimension_allowed(dimension)

    def dimension_allowed(self, dimension):
        return not self.bounds or dimension in self.bounds or dimension in self.shared_dimensions

    def cached_block(self, scope, point):
        entry = self.cache.get((scope, point))
        return entry[1] if entry else {}

    def observed_blocks(self, snap, types, radius):
        """Return matching terrain observations without sending another query."""
        if snap.scope != self.scope or self.api.session != snap.scope[0]:
            return []
        origin = stand_cell(snap)
        return [(block["name"], point) for (scope, point), (_, block) in self.cache.items()
                if scope == snap.scope and block.get("name") in types
                and max(abs(a - b) for a, b in zip(point, origin)) <= radius
                and self.inside(snap, point, 1)]

    def shelter_mobs(self, snap, *, target=None):
        target = snap.pos if target is None else target
        if not self.mining_shelter_enabled or target is None:
            return ()
        return tuple((ident, pos, mob["name"]) for ident, mob in hostile_entities(snap).items()
                     if (name := mob.get("name")) and name not in THROUGH_TERRAIN_THREATS
                     and name not in ATTACK_ONLY and name != "ender_dragon" and (pos := position(mob.get("pos")))
                     and math.dist(target, pos) <= IMMEDIATE_THREAT_RADIUS)

    def shelter_key(self, snap):
        return snap.scope, stand_cell(snap), self.block_revision

    def current_shelter(self, snap):
        if not self.mining_shelter_enabled or not self.mining_shelter or not snap.pos:
            return None
        (scope, home, revision), at, routes = self.mining_shelter
        if (scope == snap.scope and revision == self.block_revision
                and time.monotonic() - at < MINING_SHELTER_AGE
                and math.dist(home, stand_cell(snap)) <= MINING_SHELTER_STAND_STEPS):
            return routes
        return None

    def approach_evidence(self, snap, target=None, *, work=False):
        target = snap.pos if target is None else target
        if not snap.pos or target is None:
            return {}
        destination = cell(target)
        local = math.dist(stand_cell(snap), destination) <= MINING_SHELTER_STAND_STEPS + int(work)
        routes = {} if snap.status.get("submerged") else (self.current_shelter(snap) or {})
        evidence = {}
        for ident, pos, _ in self.shelter_mobs(snap, target=target):
            origin = cell(pos)
            if origin == destination:
                evidence[ident] = True
            else:
                route = routes.get(ident)
                evidence[ident] = route.reaches(origin, destination, local=local) if route else None
        return evidence

    def isolated_mobs(self, snap, point=None, *, work=False):
        target = None if point is None else stand_position(point)
        return {ident for ident, reachable in self.approach_evidence(snap, target, work=work).items()
                if reachable is False}

    async def refresh_hostile_cover(self, snap):
        await self.refresh_mining_shelter(snap)
        await self.refresh_archer_lanes(snap)

    async def refresh_mining_shelter(self, snap):
        mobs = self.shelter_mobs(snap)
        if not mobs:
            return
        if (self.scope != snap.scope
                or snap.status.get("submerged")
                or snap.status.get("in_lava") or snap.status.get("on_fire")
                or self.incoming_arrow(snap)):
            return
        async with self.mining_shelter_lock:
            key = self.shelter_key(snap)
            cached = self.current_shelter(snap)
            if (cached and time.monotonic() - self.mining_shelter[1] < MINING_SHELTER_REFRESH
                    and all((route := cached.get(ident)) and route.can_approach is not None
                            and route.covers_origin(cell(pos))
                            for ident, pos, _ in mobs)
                    and (self.mining_shelter[0] == key or
                         all(cached[ident].can_approach is False for ident, _, _ in mobs))):
                return
            routes = {ident: cached[ident] for ident, _, _ in mobs if ident in cached} if (
                cached and self.mining_shelter[0] == key) else {}

            async def check(ident, pos, name):
                route = await self.read_mob_approach(snap, cell(pos), name)
                if self.scope == snap.scope and key == self.shelter_key(snap):
                    routes[ident] = route
                    self.mining_shelter = key, time.monotonic(), routes

            await asyncio.gather(*(check(ident, pos, name) for ident, pos, name in mobs))

    async def scan_mining_shelter(self, observer):
        while True:
            snap = observer.latest
            if observer.usable(snap):
                await self.refresh_mining_shelter(snap)
            await asyncio.sleep(min(observer.interval, 0.15))

    async def read_mob_approach(self, snap, origin, name, *, removed=None):
        """Return a proven route, separation, or missing terrain evidence."""
        home = stand_cell(snap)
        climbs = name in CLIMBING_MOBS
        flies = name in FLYING_MOBS
        swims = name in SWIMMING_MOBS
        height = 1 if climbs else 2
        frontier = [(0, 0, origin)]
        reached = {origin: 0}
        walls = set()
        checked_blocks = set()
        observed = {}
        uncertain = False

        async def read(point):
            checked_blocks.add(point)
            if point == removed:
                return {"name": "air"}
            if block := self.cached_block(snap.scope, point):
                return block
            if point not in observed:
                if len(observed) >= MINING_SHELTER_READS:
                    return {}
                observed[point] = await self.block(snap, point)
            return observed[point]

        async def clearance(points):
            for point in points:
                name = (await read(point)).get("name")
                if not name:
                    return None
                if solid_wall(name):
                    walls.add(point)
                    return False
            return True

        async def step(current, x, z):
            y = current[1]
            head = await clearance((x, y + offset, z) for offset in range(1, height))
            if head is not True:
                return head
            feet = (x, y, z)
            if flies:
                opened = await clearance((feet,))
                return feet if opened else opened
            foot = await read(feet)
            if not (foot_name := foot.get("name")):
                return None
            if solid_wall(foot_name):
                walls.add(feet)
                landing = x, y + 1, z
                opened = await clearance(opening_cells(current, landing, height=height))
                return landing if opened else opened
            if swims and wet_block(foot):
                return feet
            for drop in range(4):
                floor = x, y - drop - 1, z
                if not (name := (await read(floor)).get("name")):
                    return None
                if name not in SHOT_CLEAR_BLOCKS:
                    if solid_wall(name):
                        walls.add(floor)
                    return x, y - drop, z
            return None

        async def vertical_moves(current):
            x, y, z = current
            if climbs:
                sides = [await read((x + dx, y, z + dz)) for dx, dz in CARDINAL]
                if any(solid_wall(block.get("name")) for block in sides):
                    up = (x, y + 1, z)
                    opened = await clearance((up,))
                    return (up if opened else opened,)
                return (None,) if any(not block.get("name") for block in sides) else ()
            if flies or (swims and wet_block(await read(current))):
                landings = []
                for dy in (-1, 1):
                    landing = x, y + dy, z
                    opened = await clearance((x, y + dy + offset, z) for offset in range(height))
                    landings.append(landing if opened else opened)
                return landings
            return ()

        can_approach = None
        try:
            async with asyncio.timeout(MINING_SHELTER_TIMEOUT):
                while frontier:
                    _, steps, current = heappop(frontier)
                    if current == home:
                        can_approach = True
                        break
                    if steps != reached[current] or steps >= MINING_THREAT_STEPS:
                        continue
                    x, y, z = current
                    distance = steps + 1
                    landings = await asyncio.gather(*(step(current, x + dx, z + dz) for dx, dz in CARDINAL))
                    for landing in chain(landings, await vertical_moves(current)):
                        if landing is None:
                            uncertain = True
                        elif landing and distance < reached.get(landing, math.inf):
                            reached[landing] = distance
                            estimate = abs(landing[0] - home[0]) + abs(landing[2] - home[2])
                            if flies:
                                estimate += abs(landing[1] - home[1])
                            heappush(frontier, (distance + estimate, distance, landing))
                else:
                    can_approach = None if uncertain else False
        except TimeoutError:
            pass
        # A step at the search limit was reached, but its exits were never checked.
        fully_explored = can_approach is False and max(reached.values()) < MINING_THREAT_STEPS
        return MobApproach(origin, frozenset(reached), frozenset(walls), frozenset(checked_blocks),
                           can_approach, fully_explored)

    async def preserves_mining_shelter(self, snap, point):
        routes = self.current_shelter(snap) or {}
        isolated = self.isolated_mobs(snap)
        for ident, pos, name in self.shelter_mobs(snap):
            if ident not in isolated:
                continue
            route = routes[ident]
            if point in route.walls:
                after = await self.read_mob_approach(snap, cell(pos), name, removed=point)
                if after.can_approach is not False:
                    return False
        return True

    def shot_lanes(self, snap, shooter, target):
        source = shooter[0], shooter[1] + 1.65, shooter[2]
        for height in (1.0, 1.55):
            end = target[0], target[1] + height, target[2]
            unknown = []
            partial = False
            # 从落脚点向射手检查，先看能在近处挡箭的方块。
            for point in ray_cells(end, source):
                name = self.cached_block(snap.scope, point).get("name")
                if solid_ground(name) or name in COVER_BLOCKS:
                    yield False, ()
                    break
                if not name:
                    unknown.append(point)
                elif name not in SHOT_CLEAR_BLOCKS:
                    partial = True
            else:
                yield (None if unknown or partial else True), unknown

    def reachable_shooters(self, snap, target, shooters):
        if not self.mining_shelter_enabled or not shooters:
            return shooters
        approaches = self.approach_evidence(snap, target)
        entities = hostile_entities(snap)
        return tuple((ident, shooter) for ident, shooter in shooters
                     if approaches.get(ident) is True or entities.get(ident, {}).get("name") in THROUGH_TERRAIN_THREATS)

    def archer_lanes(self, snap, target=None, *, shooters=None):
        target = snap.pos if target is None else target
        if target is None:
            return []
        shooters = nearby_archers(snap, target) if shooters is None else shooters
        return [(ident, shooter, any(exposed is True for exposed, _ in self.shot_lanes(snap, shooter, target)))
                for ident, shooter in self.reachable_shooters(snap, target, shooters)]

    def incoming_arrow(self, snap, target=None):
        if not snap.arrows or snap.pos is None:
            return None
        now = time.monotonic()
        x, y, z = snap.pos if target is None else target
        held = snap.status.get("held_controls") or {}
        motion = position(snap.status.get("velocity")) if target is None and "forward" in held.get("keys", ()) else None
        press_left = max(0, held.get("release_in_ms", 0) / 1000 - (now - snap.at)) if motion else 0
        threats = []
        for ident, at, (px, py, pz), (vx, vy, vz) in snap.arrows:
            age = now - at
            speed = math.hypot(vx, vz)
            if speed < 4 or not 0 <= age <= ARROW_FLIGHT_MAX_AGE:
                continue
            t = ((x - px) * vx + (z - pz) * vz) / speed ** 2
            if not age <= t <= age + 0.40:
                continue
            # Arrows lose about 0.05 blocks/tick of vertical velocity every tick.
            impact = px + vx * t, py + vy * t - 10 * t ** 2, pz + vz * t
            if math.hypot(x - impact[0], z - impact[2]) > 0.75 or not y - 0.25 <= impact[1] <= y + 2.05:
                continue
            if press_left:
                side = ((x - impact[0]) * vz - (z - impact[2]) * vx) / speed
                lateral_speed = (motion[0] * vz - motion[2] * vx) / speed
                # A verified movement already taking us clear can finish its press.
                if side * lateral_speed >= 0 and abs(side + min(t - age, press_left) * lateral_speed) > 0.85:
                    continue
            for point in ray_cells((px, py, pz), impact):
                name = self.cached_block(snap.scope, point).get("name")
                if solid_ground(name) or name in COVER_BLOCKS:
                    break
            else:
                threats.append(ArrowThreat(ident, impact, (vx / speed, vz / speed), t - age))
        return min(threats, key=lambda arrow: arrow.seconds, default=None)

    async def refresh_archer_lanes(self, snap, *, limit=None):
        if snap.scope != self.scope or snap.pos is None:
            return
        missing = {}
        shooters = self.reachable_shooters(snap, snap.pos, nearby_archers(snap))
        for _, shooter in shooters:
            for _, unknown in self.shot_lanes(snap, shooter, snap.pos):
                for point in unknown:
                    if self.inside(snap, point) and not self.cached_block(snap.scope, point):
                        missing.setdefault(point, None)
        batch = tuple(islice(missing, limit))
        if batch:
            await asyncio.gather(*(self.block(snap, point) for point in batch))

    async def scan_archer_lanes(self, observer):
        while True:
            snap = observer.latest
            if observer.usable(snap):
                await self.refresh_archer_lanes(snap, limit=10)
            await asyncio.sleep(0.15)

    async def block(self, snap, point, *, renewed=False):
        if snap.scope != self.scope or not self.inside(snap, point):
            return {}
        point = tuple(point)
        key = (snap.scope, point)
        if not renewed and (cached := self.cached_block(snap.scope, point)):
            return cached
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
                now = time.monotonic()
                self.cache.pop(key, None)
                self.cache[key] = now, value
                if len(self.cache) > 4096:
                    self.cache.pop(next(iter(self.cache)))
                name = value.get("name")
                if name in TORCHES:
                    self.torches[point] = None
                    if len(self.torches) > 64:
                        self.torches.pop(next(iter(self.torches)))
                else:
                    self.torches.pop(point, None)
                if self.cube_batch and isinstance(name, str):
                    self.cube_seen[point] = now
                    if name in MINE_ORES or name.endswith("_ore"):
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
        self.visible_cache.clear()
        self.invalidate_drops()
        self.block_revision += 1
        if point is not None:
            point = tuple(point)
            if self.mining_shelter:
                (scope, home, _), at, routes = self.mining_shelter
                unaffected = {ident: route for ident, route in routes.items() if point not in route.checked_blocks}
                key = (scope, home, self.block_revision)
                self.mining_shelter = (key, at, unaffected) if unaffected else None
            self.cache.pop((self.scope, point), None)
            self.remembered.pop(point, None)
            self.cube_seen.pop(point, None)
            self.cube_ores.pop(point, None)
            self.cube_stones.pop(point, None)
            self.torches.pop(point, None)
        else:
            self.mining_shelter = None
            self.cache.clear()
            self.cube_seen.clear()
            self.cube_ores.clear()
            self.cube_stones.clear()

    async def scan_cube(self, observer):
        center_scope = None
        remaining = iter(())
        retry_at = 0
        batch_size = min(2, self.cube_batch)
        interval = cube_scan_interval(batch_size)
        while True:
            await self.cube_requested.wait()
            snap = observer.latest
            if self.block_reads or observer.combat_polling or not observer.usable(snap) or snap.scope != self.scope:
                await asyncio.sleep(0.1)
                continue
            origin = stand_cell(snap)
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
            batch = tuple(islice(selected, batch_size))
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
        origin = stand_cell(snap)
        hits = [(name, point) for point, name in chain(self.cube_ores.items(), self.cube_stones.items()) if name in types
                and max(abs(a - b) for a, b in zip(point, origin)) <= SCAN_REACH
                and self.inside(snap, point, 1)]
        return sorted(hits, key=lambda hit: math.dist(hit[1], snap.pos))

    async def ore_candidates(self, snap, types, *, scout_types=()):
        if self.cube_batch:
            self.cube_requested.set()
        try:
            exposed = await self.visible(snap, types)
        except GameError:
            exposed = []
        names = {point: name for name, point in self.mineral_hits(snap, types)}
        if scout_types and not any(name in scout_types and not self.deferred("mining_target", point)
                                   for name, point in exposed):
            exposed = [*exposed, *await self.scout(snap, scout_types)]
        names.update((point, name) for name, point in exposed)
        hits = [(name, point) for point, name in names.items()]
        return sorted(hits, key=lambda hit: (math.dist(hit[1], snap.pos), hit[1])), {point for _, point in exposed}

    async def scout(self, snap, types, *, limit=16):
        try:
            return await self.visible(snap, types, radius=TYPED_SCAN_MAX_RADIUS, extra={"limit": limit})
        except GameError:
            return []

    async def clear_mining_face(self, snap, target, *, origin=None):
        x, y, z = snap.pos if origin is None else origin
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
        return self.defer_remaining(name, target) > 0

    def defer_remaining(self, name, target):
        return max(0, self.failed.get((name, target), 0) - time.monotonic())

    def defer_edge(self, origin, landing, kind, seconds):
        self.defer("route_edge", (origin, landing, kind), seconds)

    def edge_deferred(self, origin, landing, kind="walk"):
        return self.deferred("route_edge", (origin, landing, kind))

    async def visible(self, snap, types, *, extra=None, radius=None):
        if not types or snap.scope != self.scope or self.api.session != snap.scope[0]:
            return []
        origin = stand_cell(snap)
        args = {"types": sorted(types), "radius": 23 if radius is None else radius, "limit": 48, **(extra or {})}
        reach = SCAN_REACH if radius is None else radius
        key = origin, json.dumps(args, sort_keys=True)
        now = time.monotonic()
        self.visible_cache = {key: entry for key, entry in self.visible_cache.items() if now - entry[0] < 1.5}
        if key in self.visible_cache:
            return sorted(self.visible_cache[key][1], key=lambda hit: math.dist(hit[1], snap.pos))
        revision = self.block_revision
        result = await self.api.observe("find_blocks", args)
        if snap.scope != self.scope or self.api.session != snap.scope[0] or revision != self.block_revision:
            return []
        blocks = result.get("blocks")
        if not isinstance(blocks, list):
            return []
        hits = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            pos = position(block.get("pos"))
            if pos is not None and block.get("name") in types:
                point = cell(pos)
                offset = max(abs(a - b) for a, b in zip(point, origin))
                if offset <= reach and self.inside(snap, point, 1):
                    name = block["name"]
                    hits.append((name, point))
                    if (self.cube_batch and offset <= SCAN_REACH and (name in MINE_ORES or name.endswith("_ore"))
                            and point not in self.cube_seen):
                        # 搜索已确认的暴露矿会加入观察索引，采掘前仍核对安全条件。
                        self.cube_seen[point] = now
                        self.cube_ores[point] = name
        self.visible_cache[key] = now, frozenset(hits)
        return sorted(self.visible_cache[key][1], key=lambda hit: math.dist(hit[1], snap.pos))

    def recent_visible(self, snap, name):
        if snap.scope != self.scope or self.api.session != snap.scope[0]:
            return []
        origin = stand_cell(snap)
        now = time.monotonic()
        hits = {hit for (center, _), (stamp, entries) in self.visible_cache.items()
                if center == origin and now - stamp < 1.5 for hit in entries if hit[0] == name
                and max(abs(a - b) for a, b in zip(hit[1], origin)) <= SCAN_REACH}
        if self.cube_batch and (name in MINE_ORES or name.endswith("_ore") or name in STONE):
            hits.update(self.mineral_hits(snap, {name}))
        return sorted(hits, key=lambda hit: math.dist(hit[1], snap.pos))

    async def dropped_items(self, snap, *, radius=6):
        previous = self.drop_observation[0]
        if previous is None or previous[0] is not snap or previous[1] != radius:
            result = await self.api.observe("get_entities", {"types": ["item"], "radius": radius})
            self.drop_observation = (snap, radius), result.get("entities", ())
        return self.drop_observation[1]

    def invalidate_drops(self):
        self.drop_observation = (None, ())

    async def floor_check(self, snap, point, *, renewed=False):
        x, y, z = point
        values = await asyncio.gather(*(self.block(snap, (x, y + dy, z), renewed=renewed) for dy in (-1, 0, 1)))
        names = tuple(entry.get("name") for entry in values)
        safe = (standing_support(values[0]) and all(map(walk_clearance, values[1:]))
                and self.inside(snap, point, 1))
        return Hazard(tuple(point), names, safe, None in names)

    async def retreat_margin(self, snap, point, *, heading=None):
        x, _, z = stand_cell(snap)
        a, b, c = point
        dx, dz = heading if heading is not None else ((a > x) - (a < x), (c > z) - (c < z))
        if not self.inside(snap, (a + dx, b, c + dz), 1):
            return False
        below, ahead = await asyncio.gather(
            self.block(snap, (a + dx, b - 1, c + dz)),
            self.block(snap, (a + dx, b, c + dz)),
        )
        return standing_support(below) or solid_ground(ahead.get("name"))

    def cached_retreat_margin(self, snap, point):
        x, y, z = point
        below = self.cached_block(snap.scope, (x, y - 1, z))
        return (self.inside(snap, point, 1)
                and (standing_support(below) or solid_ground(self.cached_block(snap.scope, point).get("name"))))

    async def cornered(self, snap, threats):
        if not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged"):
            return False
        home = stand_cell(snap)
        x, y, z = home

        async def exit_blocked(point):
            if not self.inside(snap, point, 1):
                return True
            site = await self.floor_check(snap, point)
            if site.unknown:
                return False
            if not site.safe:
                return True
            end = stand_position(point)
            if any(math.dist(end, foe) <= 2 for foe in threats):
                return True
            body = await asyncio.gather(*(self.block(snap, part) for part in opening_cells(home, point)))
            return any(block.get("name") and not walk_clearance(block) for block in body)

        exits = ((x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, 1, -1))
        return all(await asyncio.gather(*(exit_blocked(point) for point in exits)))

    async def place_check(self, snap, point, *, renewed=False, any_support=False, item=""):
        x, y, z = point
        home = stand_cell(snap)
        if (x, z) == (home[0], home[2]) or not self.inside(snap, point, 1):
            return False
        neighbors = [(x, y - 1, z), (x, y + 1, z), *((x + dx, y, z + dz) for dx, dz in CARDINAL)]
        target, *supports = await asyncio.gather(
            self.block(snap, point, renewed=renewed),
            *(self.block(snap, neighbor, renewed=renewed) for neighbor in neighbors),
        )
        name = target.get("name")
        if item in FALLING_BLOCKS:
            floor, above, *sides = supports
            replaceable = name in AIR or thin_snow(target)
            support = floor.get("name")
            return (replaceable and (solid_wall(support) or support in ICE_FLOORS) and not wet_block(floor)
                    and walk_clearance(above)
                    and all(block and block.get("name") not in HAZARDS and not wet_block(block) for block in sides))
        if name not in PASSABLE or name in NON_REPLACEABLE_CAVE_COVER or wet_block(target):
            return False
        if any_support:
            return any(solid_placement_support(block.get("name")) for block in supports)
        return solid_placement_support(supports[0].get("name"))

    async def pit_check(self, snap, delta):
        home = stand_cell(snap)
        dx, dz = delta
        return tuple(await asyncio.gather(*(
            self.floor_check(snap, (home[0] + dx * step, home[1], home[2] + dz * step))
            for step in (1, 2)
        )))

    def can_sprint(self, snap):
        return (snap.status.get("on_ground") and not snap.status.get("in_water")
                and not snap.status.get("submerged") and snap.status.get("food", 0) >= 8
                and not self.deferred("sprint", ()))

    async def sprint_args(self, snap, limit):
        if not self.can_sprint(snap):
            return None
        home = stand_cell(snap)
        dx, dz = limit[0] - home[0], limit[2] - home[2]
        steps = abs(dx) + abs(dz)
        if limit[1] != home[1] or (dx and dz) or not SPRINT_MIN_STEPS <= steps <= SPRINT_MAX_STEPS:
            return None
        sx, sz = dx // steps, dz // steps
        x, _, z = snap.pos
        lateral = z - (home[2] + 0.5) if dx else x - (home[0] + 0.5)
        if abs(lateral) > 0.2:
            return None
        lane = [(home[0] + sx * step, home[1], home[2] + sz * step) for step in range(steps + 1)]
        floors = await asyncio.gather(*(self.floor_check(snap, point) for point in lane))
        if not all(floor.safe and solid_ground(floor.cells[0]) for floor in floors):
            return None
        # 按保守速度估算按键时长，并在已核对的路段末端为减速留空间。
        distance = abs(limit[0] + 0.5 - x) if dx else abs(limit[2] + 0.5 - z)
        duration = min(1100, 50 * math.floor((distance - 1.2) * 1000 / (7.0 * 50)))
        return {"forward": True, "sprint": True, "yaw": math.atan2(-sx, -sz), "ms": duration, "wait": False}

    async def evade_args(self, snap, point, *, running=False):
        if snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        x, y, z = stand_cell(snap)
        a, b, c = point
        if not snap.status.get("on_ground") and (not running or b != y):
            return None
        dx, dz = a - x, c - z
        steps = abs(dx) + abs(dz)
        if (dx and dz or not 1 <= steps <= EVADE_MAX_STEPS or abs(b - y) > 1
                or steps > 1 and b != y):
            return None
        dx, dz = dx // steps, dz // steps
        lane = [(x + dx * step, y, z + dz * step) for step in range(steps)] + [point]
        velocity = position(snap.status.get("velocity")) if running and b == y else None
        across = 2 if dx else 0
        if velocity:
            # Forward momentum persists for a few ticks when sprinting around a corner.
            drift = math.floor(snap.pos[across] + velocity[across] * 0.13) - stand_cell(snap)[across]
            if drift:
                sx, sz = (0, drift) if dx else (drift, 0)
                swept = [(px + sx, py, pz + sz) for px, py, pz in lane]
                if abs(drift) != 1 or not await self.retreat_margin(snap, swept[-1], heading=(dx, dz)):
                    return None
                lane.extend(swept)
        floors = await asyncio.gather(*(self.floor_check(snap, step) for step in lane))
        if not all(floor.safe for floor in floors):
            return None
        if b > y and not await self.step_up_clearance(snap, point):
            return None
        if b < y:
            ceiling = await self.block(snap, (a, y + 1, c))
            if not walk_clearance(ceiling):
                return None
        dx, dz = a + 0.5 - snap.pos[0], c + 0.5 - snap.pos[2]
        yaw = math.atan2(-dx, -dz)
        distance = math.hypot(dx, dz)
        sprint = running and b == y and self.can_sprint(snap)
        duration = max(110, min(650, round(1000 * (distance + 0.1) / (5.6 if sprint else 4.8))))
        # Momentum can carry a running bot beyond the last checked block after releasing forward.
        beyond = a + (a - x) // steps, b, c + (c - z) // steps
        if not (await self.floor_check(snap, beyond)).safe:
            duration = min(duration, max(110, round(1000 * (distance - 0.35) / 6.5)))
        args = {"forward": True, "yaw": yaw, "ms": duration, "wait": False}
        if sprint:
            args["sprint"] = True
        if b > y:
            args["jump"] = True
        return args

    def escape_floor_hint(self, snap, point):
        if not self.inside(snap, point, 1):
            return False
        x, y, z = point
        floor, feet, head = [self.cached_block(snap.scope, (x, y + dy, z)) for dy in (-1, 0, 1)]
        if ((floor.get("name") and not standing_support(floor))
                or any(block.get("name") and not walk_clearance(block) for block in (feet, head))):
            return False
        return True if point in self.walked or all(block.get("name") for block in (floor, feet, head)) else None

    def burst_args(self, snap, point):
        if snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        x, y, z = stand_cell(snap)
        dx, dz = point[0] - x, point[2] - z
        steps = abs(dx) + abs(dz)
        if point[1] != y or (dx and dz) or not 1 <= steps <= EVADE_MAX_STEPS:
            return None
        dx, dz = dx // steps, dz // steps
        hints = [self.escape_floor_hint(snap, (x + dx * step, y, z + dz * step)) for step in range(1, steps + 1)]
        if False in hints or (steps > 1 and None in hints):
            return None
        target_x, _, target_z = stand_position(point)
        yaw = math.atan2(snap.pos[0] - target_x, snap.pos[2] - target_z)
        return {"forward": True, "sprint": bool(self.can_sprint(snap)), "yaw": yaw,
                "ms": 165 if steps == 1 else steps * 120, "wait": False}

    def waypoint_available(self, snap, point, *, retreat=False):
        return (stand_cell(snap) != point
                and (retreat or not (self.deferred("move_to", point) or self.deferred("avoid_return", point)
                                     or (self.stalled_at(snap) and point in self.stalled_waypoints))))

    def stalled_at(self, snap):
        return self.stalled_origin == stand_cell(snap) and bool(self.stalled_waypoints)

    def record_stalled_move(self, origin, point):
        origin = cell(origin)
        if self.stalled_origin != origin:
            self.clear_stalled_moves()
            self.stalled_origin = origin
        self.stalled_waypoints.add(tuple(point))

    def clear_stalled_moves(self):
        self.stalled_origin = None
        self.stalled_waypoints.clear()

    async def step_up_clearance(self, snap, point):
        x, y, z = stand_cell(snap)
        if (point[1] != y + 1 or abs(point[0] - x) + abs(point[2] - z) != 1
                or not snap.status.get("on_ground")):
            return False
        ceiling = await self.block(snap, (x, y + 2, z))
        return walk_clearance(ceiling)

    async def covered_mining_stand(self, snap, point):
        x, y, z = point
        roof = await self.block(snap, (x, max(y, stand_cell(snap)[1]) + 2, z))
        return solid_ground(roof.get("name")) and not wet_block(roof)

    async def underground_cover(self, snap, point, *, renewed=False):
        x, y, z = point
        top = min(y + 33, OVERWORLD_BUILD_LIMIT)
        for bottom in range(y + 1, top, 8):
            blocks = await asyncio.gather(*(self.block(snap, (x, height, z), renewed=renewed)
                                            for height in range(bottom, min(bottom + 8, top))))
            if any(solid_ground(block.get("name")) and not wet_block(block) for block in blocks):
                return True
        return False

    async def placement_anchor(self, snap, point, *, renewed=False):
        x, y, z = point
        neighbors = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y - 1, z), (x, y + 1, z)]
        blocks = await asyncio.gather(*(self.block(snap, node, renewed=renewed) for node in neighbors))
        return any(solid_ground(block.get("name")) and not wet_block(block) for block in blocks)

    async def enclosed_mining_step(self, snap, point, *, renewed=False):
        home = stand_cell(snap)
        x, y, z = point
        dx, dz = x - home[0], z - home[2]
        if abs(dx) + abs(dz) != 1:
            return False
        top = max(home[1], y) + 1
        walls = [(x + sx, height, z + sz)
                 for sx, sz in ((dx, dz), (dz, -dx), (-dz, dx))
                 for height in range(y, top + 1)]
        walls.extend(((x, top + 1, z), (x, y - 1, z)))
        shell = await asyncio.gather(*(self.block(snap, block, renewed=renewed) for block in walls))
        return all(solid_ground(block.get("name")) and not wet_block(block) for block in shell)

    async def surface_step_open(self, snap):
        x, y, z = stand_cell(snap)
        overhead = await self.block(snap, (x, y + 2, z))
        name = overhead.get("name") or ""
        return (name in PASSABLE or name.endswith("_leaves")) and not wet_block(overhead)

    async def surface_mining_step(self, snap, point):
        if snap.scope[2] != "overworld":
            return False
        home_x, home_y, home_z = stand_cell(snap)
        x, y, z = point
        dx, dz = x - home_x, z - home_z
        if y != home_y - 1 or abs(dx) + abs(dz) != 1:
            return False
        if not await self.surface_step_open(snap):
            return False
        walls = [(x + a, h, z + b) for a, b in ((dx, dz), (dz, -dx), (-dz, dx))
                 for h in (y, y - 1)]
        shell = await asyncio.gather(*(self.block(snap, block) for block in [*walls, (x, y - 1, z)]))
        return all(solid_ground(block.get("name")) and not wet_block(block) for block in shell)

    async def dry_destination(self, snap, points, *, returning=False):
        for point in points:
            if (self.waypoint_available(snap, point) and self.inside(snap, point, 1)
                    and (returning or not self.deferred("mining_detour", point))
                    and (await self.floor_check(snap, point)).safe):
                return point
        return None

    async def canopy_descent(self, snap, *, obstruction=False, max_drop=3, directions=CARDINAL):
        x, y, z = stand_cell(snap)
        support = await self.block(snap, (x, y - 1, z))
        if not (support.get("name") or "").endswith(("_leaves", "_log")):
            return None
        candidates, blocked = [], []
        if max_drop > 3 and (snap.status.get("health", 0) < 18 or not snap.status.get("on_ground")):
            max_drop = 3
        levels = range(-max_drop - 1, 2)
        for dx, dz in directions:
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
                    if not all(walk_clearance(column[level]) for level in range(-drop, 1)):
                        continue
                    head = column[1].get("name")
                    if walk_clearance(column[1]):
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

    async def escape_step(self, snap, target):
        home = stand_cell(snap)
        if not self.inside(snap, target, 1):
            return None
        dx, dz = target[0] - home[0], target[2] - home[2]
        direct = [tuple((v > 0) - (v < 0) for v in axis)
                  for axis in sorted(((dx, 0), (0, dz)), key=lambda d: -max(map(abs, d))) if any(axis)]
        for dx, dz in dict.fromkeys((*direct, *CARDINAL)):
            near, far = await self.pit_check(snap, (dx, dz))
            if near.safe:
                if far.safe and math.dist(far.target, target) < math.dist(near.target, target):
                    return far.target
                return near.target
            for dy in (-1, 1):
                point = home[0] + dx, home[1] + dy, home[2] + dz
                if (await self.floor_check(snap, point)).safe:
                    return point
        return None

    async def explore(self, snap, *, avoid=(), directions=CARDINAL):
        home = stand_cell(snap)
        lower = await self.canopy_descent(snap, directions=directions)
        if lower is not None and lower not in avoid and not self.edge_deferred(home, lower):
            return lower
        x, y, z = home
        for dx, dz in directions:
            point = (x + dx, y - 1, z + dz)
            if (point in avoid or not self.waypoint_available(snap, point) or self.deferred("explore", point)
                    or self.edge_deferred(home, point) or not (await self.floor_check(snap, point)).safe):
                continue
            clearance = await self.block(snap, (point[0], y + 1, point[2]))
            if walk_clearance(clearance):
                return point
        for dx, dz in directions:
            near, far = await self.pit_check(snap, (dx, dz))
            if not near.safe or near.target in avoid or self.edge_deferred(home, near.target):
                continue
            for hit in (far, near):
                if (hit.safe and hit.target not in avoid and self.waypoint_available(snap, hit.target)
                        and not self.deferred("explore", hit.target)
                        and (hit is near or not self.edge_deferred(near.target, hit.target))):
                    return hit.target
        for dx, dz in directions:
            point = (x + dx, y + 1, z + dz)
            if (point not in avoid and self.waypoint_available(snap, point) and not self.deferred("explore", point)
                    and not self.edge_deferred(home, point) and (await self.floor_check(snap, point)).safe):
                return point
        return None
