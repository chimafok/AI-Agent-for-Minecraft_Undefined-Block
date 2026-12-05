import asyncio
import math
import time
from collections import Counter
from dataclasses import dataclass, replace

from .achievement_rules import COLORS, IRON_ARMOR, UPGRADE_TOOLS
from .actions import FOOD_SUPPLY, INVENTORY_CLEANUP, PASSAGE_SHELL_CLEARANCE, Action
from .api import GameError
from .drops import collectible_drops
from .furnace import FURNACE_COOK_SECONDS, take_action, view_action, view_is_current, view_sections
from .inventory import (
    ANIMALS, BRIDGE_BLOCKS, COOKED_MEAT, FOOD_PRIORITY, LOGS, LOW_FOOD_HEALTH, MEAT_RESERVE,
    PICK_DURABILITY, PICK_GROUPS, PICK_TIERS, PICKS, PLANKS, RAW_MEAT, WOODS,
    can_eat, count_items, inventory_cleanup_amounts, meets_pick_requirement, needs_food, pick_choices, stock, worn_pick,
)
from .minerals import (
    MINERAL_COMPANION_ITEMS, MINERAL_DROPS, MINERAL_FACE_REACH, MINERAL_FUEL_RESERVE, MINERAL_SEARCH_LEVEL,
    MINERAL_TARGETS, MINE_ORES, follows_vein, vein_neighbors,
)
from .mine_exit import MINE_EXIT_DIRECT, MINE_EXIT_FLOOR_REPAIR, MINE_FLOOR_REPLACEMENT, MINE_SUPPLY_RETURN, MineExit
from .navigation import (
    DIG_COST, HORIZONTAL_RANGE, PLACE_COST, STEP_COST, SURFACE_NARROW_DRIFT, SURFACE_RANGE, SURFACE_SWIM_DRIFT,
    SURFACE_WIDE_DRIFT, WALK_COST, Edge, Route, SearchState, SurfaceCrossing, Terrain, adjacent_stands, dry_air, dry_wall, find_walk_route,
    follows_surface, on_dry_shore,
    lower_bound, return_cell_protected, search, walk_prefix,
)
from .probe import (
    AIR, CARDINAL, CAVE_SOLID_BLOCKS, EVADE_MAX_STEPS, FALLING_BLOCKS, FLOORS, HAZARDS,
    NETHER_GROUND_COVER, NETHER_PICKAXE_BLOCKS, NETHER_SOFT_BLOCKS, NON_REPLACEABLE_CAVE_COVER,
    PASSABLE, PLACEMENT_OFFSETS, REPLACEABLE_CAVE_COVER, SPRINT_MAX_STEPS, SPRINT_MIN_STEPS, STONE, WATER, WAYPOINT_RANGE,
    pillar_site_safe, ray_cells, solid_ground, solid_wall, standing_support, walk_clearance, wet_block,
)
from .safety import (
    ARCHER_RANGE, AVOID_ON_SIGHT, HOSTILE_REASONS, RANGED_REASONS, approaching_hostile, counted_threats, crowded_mining_area,
    low_oxygen, nearby_archers, needs_air, unsafe_destination,
)
from .world import cell, position, stand_cell, stand_position

STAIR_EARTH = {"grass_block", "dirt", "coarse_dirt", "rooted_dirt", "podzol"}
STAIR_ROCK = STONE | NETHER_PICKAXE_BLOCKS | {"andesite", "diorite", "granite", "tuff", "calcite", "sandstone"}
STAIR_BLOCKS = STAIR_EARTH | STAIR_ROCK | CAVE_SOLID_BLOCKS | NETHER_SOFT_BLOCKS
BRIDGE_ROCK_DROPS = {block: block for block in STAIR_ROCK.intersection(BRIDGE_BLOCKS)}
BRIDGE_ROCK_DROPS.update(stone="cobblestone", deepslate="cobbled_deepslate")
PASSAGE_RECESS_CUTS = {"workstation_clearance", "passage_material"}
CAVE_OBSTRUCTIONS = {"sculk_sensor", "calibrated_sculk_sensor", "sculk_shrieker", "moss_carpet"}
STAIR_OBSTRUCTIONS = STAIR_BLOCKS | CAVE_OBSTRUCTIONS | {"snow", "soul_sand"}
PASSAGE_SHELL_OBSTRUCTIONS = NON_REPLACEABLE_CAVE_COVER | CAVE_OBSTRUCTIONS | NETHER_GROUND_COVER
PASSAGE_LIQUIDS = WATER | {"lava"}
ORE_SEAL_LIQUIDS = {"water", "lava"}
WOOD_SEARCH_RADIUS = 12
RESOURCE_WALK_SPAN = 6
LONG_WOOD_WALK_RANGE = 64
WOOD_DIG_FOOT_RANGE = 3.75
MINERAL_DIG_FOOT_RANGE = 4
MIN_ORE_Y = -57
MINE_RETREAT_REACH = 4
BULK_WOOD_MINIMUM = 6
WOOD_AXES = {f"{material}_axe" for material in
             ("wooden", "stone", "copper", "iron", "golden", "diamond", "netherite")}
WOOD_AXE_RECIPES = {"wooden_axe", "stone_axe"}
MINING_LOG_RESERVE = 16
MINING_COAL_RESERVE = 2
PASSAGE_MATERIAL_RESERVE = 32
MIN_TUNNEL_FOOD = 14
MIN_TUNNEL_HEALTH = 10
MINED_DROP_RECOVERY_SECONDS = 8
MINED_DROP_SETTLE_SECONDS = 0.6
SURFACE_CLIMB_RETRY_SECONDS = 90
ORE_APPROACH_RADIUS = 24
PASSAGE_ORES = set(MINE_ORES)
HUNT_SEARCH_RADII = (10, 20, 40, 64)
SOIL_DROPS = {"grass_block": "dirt", "podzol": "dirt", "dirt": "dirt",
              "coarse_dirt": "coarse_dirt", "rooted_dirt": "rooted_dirt"}
WORKSTATIONS = {"crafting_table": "工作台", "furnace": "熔炉", "smithing_table": "锻造台"}
STATION_RECOVERY_SECONDS = 12
BLOCK_BREAKS = {"break_block", "break_ore", "break_log", "break_workbench"}
DIAMOND_GOALS = {"diamond", "diamond_pickaxe", "diamond_sword", "diamond_helmet", "diamond_chestplate",
                 "diamond_leggings", "diamond_boots"}
FUELS = {"coal": 8, "charcoal": 8, **{wood + "_planks": 1.5 for wood in WOODS}}
DEFENSE_WEAPONS = tuple(f"{material}_{tool}" for tool in ("sword", "axe")
                        for material in ("netherite", "diamond", "iron", "stone", "copper", "wooden", "golden"))
SMELTS = {"iron_ingot": "raw_iron", "gold_ingot": "raw_gold", "copper_ingot": "raw_copper",
          "netherite_scrap": "ancient_debris", "charcoal": "@log",
          **{cooked: raw for raw, cooked in COOKED_MEAT.items()}}
RECIPES = {
    **{wood + "_planks": (4, {wood + "_log": 1}, False) for wood in WOODS},
    **{color + "_bed": (1, {"@planks": 3, color + "_wool": 3}, True) for color in COLORS},
    "stick": (4, {"@planks": 2}, False),
    "crafting_table": (1, {"@planks": 4}, False),
    "wooden_pickaxe": (1, {"@planks": 3, "stick": 2}, True),
    "wooden_sword": (1, {"@planks": 2, "stick": 1}, True),
    "stone_pickaxe": (1, {"@stone": 3, "stick": 2}, True),
    "stone_sword": (1, {"@stone": 2, "stick": 1}, True),
    "wooden_axe": (1, {"@planks": 3, "stick": 2}, True),
    "stone_axe": (1, {"@stone": 3, "stick": 2}, True),
    "furnace": (1, {"@stone": 8}, True),
    # 先做好木棍，防止熔炉烧掉制造铁镐所需的最后两块木板。
    "iron_pickaxe": (1, {"stick": 2, "iron_ingot": 3}, True),
    "diamond_pickaxe": (1, {"stick": 2, "diamond": 3}, True),
    "iron_boots": (1, {"iron_ingot": 4}, True),
    "iron_helmet": (1, {"iron_ingot": 5}, True),
    "iron_chestplate": (1, {"iron_ingot": 8}, True),
    "iron_leggings": (1, {"iron_ingot": 7}, True),
    "diamond_boots": (1, {"diamond": 4}, True),
    "diamond_chestplate": (1, {"diamond": 8}, True),
    "torch": (4, {"@coal": 1, "stick": 1}, False),
    "shield": (1, {"@planks": 6, "iron_ingot": 1}, True),
    "bucket": (1, {"iron_ingot": 3}, True),
    "flint_and_steel": (1, {"flint": 1, "iron_ingot": 1}, False),
    "diamond_sword": (1, {"stick": 1, "diamond": 2}, True),
    "diamond_helmet": (1, {"diamond": 5}, True),
    "diamond_leggings": (1, {"diamond": 7}, True),
    "diamond_hoe": (1, {"diamond": 2, "stick": 2}, True),
    "smithing_table": (1, {"iron_ingot": 2, "@planks": 4}, True),
    "netherite_ingot": (1, {"netherite_scrap": 4, "gold_ingot": 4}, True),
    "netherite_upgrade_smithing_template": (
        2, {"netherite_upgrade_smithing_template": 1, "diamond": 7, "netherrack": 1}, True
    ),
    "spyglass": (1, {"copper_ingot": 2, "amethyst_shard": 1}, True),
    "enchanting_table": (1, {"book": 1, "diamond": 2, "obsidian": 4}, True),
    "book": (1, {"paper": 3, "leather": 1}, False),
    "paper": (3, {"sugar_cane": 3}, True),
    "blaze_powder": (2, {"blaze_rod": 1}, False),
    "ender_eye": (1, {"ender_pearl": 1, "blaze_powder": 1}, False),
    "wooden_hoe": (1, {"@planks": 2, "stick": 2}, True),
    "fishing_rod": (1, {"stick": 3, "string": 2}, True),
    "compass": (1, {"iron_ingot": 4, "redstone": 1}, True),
    "respawn_anchor": (1, {"crying_obsidian": 6, "glowstone": 3}, True),
    "glowstone": (1, {"glowstone_dust": 4}, False),
    "brewing_stand": (1, {"blaze_rod": 1, "@stone": 3}, True),
    "glass_bottle": (3, {"glass": 3}, True),
    "bread": (1, {"wheat": 3}, True),
}
GATHER = {
    **{log: ({log}, 0) for log in LOGS},
    "@log": (LOGS, 0),
    "@planks": (PLANKS, 0),
    "@stone": (STONE, 1),
    **MINERAL_TARGETS,
    "wheat": ({"wheat"}, 0),
    "wheat_seeds": ({"short_grass", "tall_grass"}, 0),
    "netherrack": ({"netherrack"}, 1),
    "carrot": ({"carrots"}, 0),
    "sugar_cane": ({"sugar_cane"}, 0),
}
ROUTES = {
    "minecraft:story/mine_stone": ("@stone", 1, 4),
    UPGRADE_TOOLS: ("stone_pickaxe", 1, 8),
    "minecraft:story/smelt_iron": ("iron_ingot", 1, 12),
    "minecraft:story/iron_tools": ("iron_pickaxe", 1, 15),
    IRON_ARMOR: ("iron_boots", 1, 17),
    "minecraft:story/mine_diamond": ("diamond", 1, 28),
    "minecraft:story/shiny_gear": ("diamond_boots", 1, 65),
}
LABELS = {"@log": "采木", "@planks": "采集木板", "@stone": "采石", "raw_iron": "采铁", "coal": "采煤",
          "diamond": "采钻石", "stick": "制作木棍", "crafting_table": "制作工作台",
          "furnace": "制作熔炉", "wooden_pickaxe": "制作木镐", "wooden_sword": "制作木剑", "stone_pickaxe": "制作石镐",
          "wooden_axe": "制作木斧", "stone_axe": "制作石斧",
          "iron_pickaxe": "制作铁镐", "iron_ingot": "熔炼铁锭", "iron_boots": "制作铁靴", "shield": "制作盾牌",
          "diamond_boots": "制作钻石靴", "diamond_chestplate": "制作钻石胸甲", "diamond_pickaxe": "制作钻石镐",
          "raw_copper": "采铜", "raw_gold": "采金", "lapis_lazuli": "采青金石", "redstone": "采红石",
          "emerald": "采绿宝石", "gold_nugget": "采下界金矿", "quartz": "采下界石英", "ancient_debris": "采远古残骸"}


@dataclass(frozen=True)
class MiningPassage:
    origin: tuple
    landing: tuple
    connect_dry: bool = False
    liquid_source: tuple | None = None
    liquid: str | None = "lava"
    build_shell: bool = False
    ore: tuple | None = None

    @classmethod
    def for_ore(cls, origin, ore, *, block=None):
        x, y, z = ore
        height = y - origin[1]
        if abs(x - origin[0]) + abs(z - origin[2]) != 1 or not -1 <= height <= 2:
            return None
        landing_y = y if height <= 0 else y - 1
        return cls(origin, (x, landing_y, z))

    def contains_body(self, point):
        x, y, z = self.origin
        a, b, c = self.landing
        return (bool(point) and ((point[0] == a and point[2] == c and b <= point[1] <= max(y, b) + 1)
                                 or (b > y and tuple(point) == (x, y + 2, z))))

    def liquid_opening(self):
        if self.liquid_source is None:
            return None
        x, y, z = self.landing
        tx, ty, tz = self.liquid_source
        work_level = y if self.liquid == "obsidian_drop" else y - 1
        if ty == work_level and abs(tx - x) + abs(tz - z) == 1:
            return tx, y, tz
        return None

    def layout(self):
        hx, hy, hz = self.origin
        x, y, z = self.landing
        dx, dz = x - hx, z - hz
        # The swept volume includes the old head height on a descent and the jump on an ascent.
        top = max(hy, y) + 1
        body = [(x, level, z) for level in range(top, y - 1, -1)]
        lateral = ((dz, -dx), (-dz, dx))
        sides = [(x + sx, level, z + sz) for level in range(y, top + 1) for sx, sz in lateral]
        floor = (x, y - 1, z)
        roofs = [(x, top + 1, z)]
        if y > hy:
            body.append((hx, top, hz))
            roofs.append((hx, top + 1, hz))
            sides.extend((hx + sx, top, hz + sz) for sx, sz in (*lateral, (-dx, -dz)))
        cap = [(x + dx, level, z + dz) for level in range(y, top + 1)]
        return body, floor, sides, roofs, cap


@dataclass(frozen=True)
class PassageSupply:
    origin: tuple
    required: int
    target: tuple | None
    step: MiningPassage | None

    @property
    def stock_target(self):
        return max(self.required, PASSAGE_MATERIAL_RESERVE)

    @classmethod
    def restore(cls, data):
        step = data["step"]
        return cls(tuple(data["origin"]), data["required"], tuple(data["target"]) if data["target"] else None,
                   MiningPassage(tuple(step["origin"]), tuple(step["landing"])) if step else None)


@dataclass(frozen=True)
class Candidate:
    objective: str
    action: Action
    rank: float


def ore_target_allowed(block, point):
    return point[1] >= MIN_ORE_Y or block == "obsidian" or block not in MINE_ORES


def eye_distance(snap, point):
    x, y, z = snap.pos
    return math.dist((x, y + 1.62, z), tuple(n + 0.5 for n in point))


def interaction_stands(point, heights=(0, 1, 2)):
    x, y, z = point
    return {(x + dx, y + dy, z + dz) for dy in heights for dx, dz in PLACEMENT_OFFSETS}


def wood_dig_in_reach(pos, point):
    # API /dig 在脚到方块坐标超过 4 格时会启动寻路。
    return math.dist(pos, point) <= WOOD_DIG_FOOT_RANGE


def log_in_reach(pos, point):
    x, y, z = cell(pos)
    eye = pos[0], pos[1] + 1.62, pos[2]
    return (point[1] >= y - 1 and point != (x, y - 1, z) and wood_dig_in_reach(pos, point)
            and math.dist(eye, tuple(axis + 0.5 for axis in point)) <= 4.1)


def path_timeout(distance):
    return max(5000, round(4000 + 700 * distance))


def move(point, description, *, emergency=False, purpose=""):
    x, y, z = stand_position(point)
    args = {"x": x, "y": y, "z": z, "range": WAYPOINT_RANGE, "allow_partial": False,
            "timeout": 2000 if emergency else 5000}
    if emergency:
        args["stop_on"] = []
    return Action("move_to", args, description, "move", emergency=emergency,
                  evidence=tuple(point), purpose=purpose)


def pathfinder_move(origin, point, description, *, purpose="", reason=None, target=None):
    action = move(point, description, purpose=purpose)
    route = {"origin": origin, "landing": point, "kind": "pathfinder", "target": point if target is None else target,
             "goal": point, "cost": math.dist(origin, point), "complete": True,
             "reason": reason or description, "waypoints": []}
    return replace(action, args={**action.args, "range": 0, "timeout": 60_000}, route=route)


def retreat_edge(origin, point):
    return origin, tuple((end > start) - (end < start) for start, end in zip(origin, point))


def has_shield(inventory, bag):
    return bool(bag["shield"] or any((inventory.get(slot) or {}).get("name") == "shield"
                                     for slot in ("held", "offhand")))


def shield_action(inventory, hostile, *, ms=1600):
    if not has_shield(inventory, count_items(inventory)):
        return None
    return Action("posture", {"shield": True, "ms": ms},
                  "无安全退路，举盾防御", "shield", "shield", emergency=True, target_entity=hostile["id"])


class Strategy:
    def __init__(self, api, probe, *, allow_pickup=True, buried_routes=False, enclosed_mining=False,
                 continuous_approach=False, journal=None):
        self.api = api
        self.probe = probe
        self.journal = journal
        self.allow_pickup = allow_pickup
        self.buried_routes = buried_routes
        self.enclosed_mining = enclosed_mining
        self.continuous_approach = continuous_approach
        self.controlled_collection = allow_pickup and enclosed_mining
        self.furnaces = {}
        self.food_batches = {}
        self.restocking_meat = False
        self.food_reserves = {}
        self.food_search_failed = False
        self.waiting_for_food = False
        self.placed_stations = {}
        self.station_stands = {}
        self.used_stations = set()
        self.station_drops = {}
        self.cleanup_round = {}
        self.mine_exit = MineExit()
        self.mining_retreat_target = None
        self.shield_due = False
        self.scope = None
        self.tunnel_anchor = None
        self.detour_heading = None
        self.stone_step = None
        self.mining_wood_checked = False
        self.mined_drop = None
        self.mined_drops = []
        self.drop_search = None, set()
        self.vein_item = None
        self.vein_frontier = set()
        self.pending_veins = {}
        self.abandoned_vein_points = set()
        self.mining_targets = {}
        self.mining_route = None
        self.mining_supply = None
        self.mining_supply_stands = set()
        self.wood_scout_target = None
        self.mining_passage = None
        self.surface_crossing = None
        self.surface_landing = None
        self.passage_rooms = set()
        self.passage_air = set()
        self.passage_shell = set()
        self.passage_built = set()
        self.passage_ore_sites = {}
        self.excavated_cells = {}
        self.passage_links = {}
        self.blocked_mining_stands = set()
        self.blocked_reason = None
        self.waiting_for_furnace = False
        self.mining_route_blocked = False
        self.reclaiming = None
        self.climb_target = None
        self.climb_heading = None
        self.climb_visited = set()
        self.climb_retry_until = 0

    def enter(self, snap):
        if self.scope != snap.scope:
            if self.scope is None or self.scope[1] != snap.scope[1] or self.scope[3] != snap.scope[3]:
                self.food_search_failed = False
            self.scope = snap.scope
            self.furnaces.clear()
            self.food_batches.clear()
            self.restocking_meat = False
            self.placed_stations.clear()
            self.station_stands.clear()
            self.used_stations.clear()
            self.station_drops.clear()
            self.cleanup_round.clear()
            self.mine_exit = MineExit()
            self.mining_retreat_target = None
            self.shield_due = False
            self.tunnel_anchor = None
            self.detour_heading = None
            self.stone_step = None
            self.mining_wood_checked = False
            self.mined_drop = None
            self.mined_drops.clear()
            self.vein_item = None
            self.vein_frontier.clear()
            self.pending_veins.clear()
            self.abandoned_vein_points.clear()
            self.mining_targets.clear()
            self.mining_route = None
            self.mining_supply = None
            self.mining_supply_stands.clear()
            self.wood_scout_target = None
            self.mining_passage = None
            self.surface_crossing = None
            self.surface_landing = None
            self.passage_rooms.clear()
            self.passage_air.clear()
            self.passage_shell.clear()
            self.passage_built.clear()
            self.passage_ore_sites.clear()
            self.excavated_cells.clear()
            self.passage_links.clear()
            self.blocked_mining_stands.clear()
            self.reclaiming = None
            self.climb_target = None
            self.climb_heading = None
            self.climb_visited.clear()
            self.climb_retry_until = 0

    def record_craft(self, action):
        if action.name == "craft" and action.item in {"iron_pickaxe", "shield"}:
            self.shield_due = action.item == "iron_pickaxe"

    def shield_preparation_pending(self, inventory, bag):
        if self.shield_due and has_shield(inventory, bag):
            self.shield_due = False
        return self.shield_due

    def inventory_cleanup_candidate(self, snap, inventory, bag, *, protected_goals=()):
        self.enter(snap)
        status = snap.status
        if status.get("on_ground") is False or status.get("in_water") or status.get("submerged"):
            return None
        if not self.cleanup_round and inventory.get("empty_slots") != 0:
            return None
        eligible = inventory_cleanup_amounts(inventory, bag)
        if not self.cleanup_round:
            self.cleanup_round = eligible.copy()
        for item, limit in tuple(self.cleanup_round.items()):
            amount = min(limit, eligible.get(item, 0))
            if (not amount or self.probe.deferred("drop", item)
                    or any(stock({item: 1}, goal) for goal in protected_goals)):
                self.cleanup_round.pop(item)
                continue
            action = Action("drop", {"item": item, "count": amount}, f"丢弃 {item} ×{amount}",
                            "spend", item, amount=amount, purpose=INVENTORY_CLEANUP)
            return Candidate("整理背包", action, 1000)
        return None

    def record_inventory_cleanup(self, action):
        self.cleanup_round.pop(action.item, None)

    async def candidates(self, snap, inventory, completed, scores, *, goal=None, advancement=None,
                         elapsed=0, remaining=28800, compare_mining_targets=False,
                         preferred_advancement=None, compare_advancements=False, shared_iron=0,
                         achievement_route=None, allow_supplies=True, task_deadline=None):
        self.enter(snap)
        self.blocked_reason = None
        self.waiting_for_furnace = False
        self.mining_route_blocked = False

        bag = count_items(inventory)
        if self.mine_exit.floor_repair:
            if action := await self.restore_mine_floor(snap, bag):
                return [Candidate("恢复矿道底板", action, 1000)]
            if self.mine_exit.floor_repair:
                self.blocked_reason = "等待确认矿道底板已恢复"
                return []
        if self.surface_crossing and (crossing := await self.continue_surface_crossing(snap)):
            return [Candidate("地表通行", crossing, 1000)]
        if snap.status.get("in_water") or snap.status.get("submerged"):
            if snap.status.get("submerged"):
                return [Candidate("地表通行", await self.recover_air(snap, emergency=True), 1000)]
            if self.surface_crossing is None and (crossing := await self.find_nearby_shore(snap)):
                return [Candidate("地表通行", crossing, 1000)]
            self.blocked_reason = self.blocked_reason or "在水中，等待确认可上岸的路线"
            return []
        if snap.status.get("on_ground") is False:
            self.blocked_reason = "等待落地后再选路"
            return []
        if self.reclaiming:
            destination, mining, crafting, finishing, departing = self.reclaiming
            if action := await self.reclaim_station(
                    snap, inventory, destination, mining=mining, crafting=crafting,
                    finishing=finishing, departing=departing):
                return [Candidate("回收工作站", action, 1000)]
            self.reclaiming = None
        if allow_supplies:
            if supply := await self.supplies(snap, inventory, bag, achievement_route=achievement_route):
                return [Candidate("补给", supply, 1000)]
            if self.waiting_for_food:
                return []

        task_time = None if task_deadline is None else max(0, task_deadline - time.monotonic())
        async with asyncio.timeout(task_time):
            return await self._task_candidates(
                snap, inventory, bag, completed, scores, goal=goal, advancement=advancement,
                elapsed=elapsed, remaining=remaining, compare_mining_targets=compare_mining_targets,
                preferred_advancement=preferred_advancement, compare_advancements=compare_advancements,
                shared_iron=shared_iron, achievement_route=achievement_route,
            )

    async def _task_candidates(self, snap, inventory, bag, completed, scores, *, goal, advancement,
                               elapsed, remaining, compare_mining_targets, preferred_advancement,
                               compare_advancements, shared_iron, achievement_route):
        if self.climb_target:
            if time.monotonic() < self.climb_retry_until:
                if action := await self.climb_surface(snap, inventory, bag, self.climb_target):
                    return [Candidate("开挖上行台阶", action, 1000)]
                self.blocked_reason = "等待上行施工面刷新"
                return []
            self.climb_target = None
        if self.mining_retreat_target is not None:
            target = self.mining_retreat_target
            if action := await self.follow_mine_route(snap, target, retreat=True):
                return [Candidate("矿道回退", action, 1000)]
            self.mining_retreat_target = None
            if stand_cell(snap) != target:
                self.probe.defer("mine_retreat", target, 10)
        protected_goals = [goal]
        if advancement in ROUTES and advancement not in completed:
            protected_goals.append(ROUTES[advancement][0])
        if achievement_route is not None:
            if ("minecraft:adventure/spyglass_at_ghast" in scores
                    and "minecraft:adventure/spyglass_at_ghast" not in completed and not bag["spyglass"]):
                protected_goals.extend(("raw_copper", "copper_ingot"))
            for early_goal, step in ((UPGRADE_TOOLS, 1), (IRON_ARMOR, 2)):
                item = ROUTES[early_goal][0]
                if item in bag and early_goal not in completed and achievement_route.state["stage"] <= step:
                    protected_goals.append(item)
        if cleanup := self.inventory_cleanup_candidate(snap, inventory, bag, protected_goals=protected_goals):
            return [cleanup]
        if pickup := await self.recover_stations(snap, inventory, bag):
            return [Candidate("回收工作站", pickup, 1000)]
        pickup, waiting = await self.recover_mined_drops(snap, bag)
        if pickup:
            label = "回收刚砍下的原木" if pickup.item in LOGS else "回收刚挖出的矿物"
            return [Candidate(label, pickup, 1000)]
        if waiting:
            self.blocked_reason = "等待刚挖出的矿物进入可拾取范围"
            return []
        if supply := self.mining_supply:
            if stock(bag, "@bridge_blocks") >= supply.stock_target:
                if stand_cell(snap) != supply.origin:
                    action = await self.follow_mine_route(snap, supply.origin)
                    if action is None:
                        action = await self.resource_route(snap, supply.origin, (supply.origin,),
                                                           "沿已核对的矿道返回原施工站位", known_only=True)
                    if action:
                        return [Candidate("返回原施工站位", replace(action, summary="沿已核对的矿道返回原施工站位",
                                                                  purpose=MINE_SUPPLY_RETURN), 1000)]
                    self.blocked_reason = "搭路材料已补足，等待确认返回原施工站位的矿道"
                    return []
                self.mining_supply = None
                self.mining_supply_stands.clear()
                self.mining_route = None
                self.probe.invalidate()
                if supply.step and supply.step.origin == supply.origin:
                    action = await self.continue_mining_passage(snap, inventory, bag, step=supply.step,
                                                                 supply_target=supply.target)
                elif supply.step and supply.target:
                    action = await self.plan_mining_approach(snap, inventory, bag, (supply.target,))
                else:
                    action = None
                if action:
                    return [Candidate("继续原矿道施工", action, 1000)]
            elif action := await self.replenish_passage_materials(snap, inventory, bag, supply.required,
                                                                 target=supply.target, step=supply.step):
                return [Candidate("补充搭路材料", action, 1000)]
            else:
                self.mining_route_blocked = bool(goal or advancement)
                return []
        await self.queue_passage_ores(snap, bag)
        while self.vein_frontier or self.pending_veins:
            if not self.vein_frontier:
                self.vein_item = next(iter(self.pending_veins))
                self.vein_frontier = self.pending_veins.pop(self.vein_item)
            if (follows_vein(self.vein_item, bag[self.vein_item])
                    and (action := await self.finish_vein(snap, inventory, bag))):
                return [Candidate("采相邻矿物", action, 1000)]
            if self.journal is not None:
                await self.journal.abandon_vein(snap.scope, self.vein_item, self.vein_frontier, self.pending_veins)
            self.abandoned_vein_points.update((self.vein_item, point) for point in self.vein_frontier)
            self.vein_frontier.clear()
            self.vein_item = None
        preparing_shield = self.shield_preparation_pending(inventory, bag)
        if not preparing_shield:
            spare = await self.prepare_spare_pickaxe(snap, inventory, bag, goal)
            if spare and not self.probe.deferred(spare.name, action_key(spare)):
                return [Candidate("预备替换镐", spare, 1000)]
        if preparing_shield:
            route = [("shield", "shield", 1, 1)]
        elif achievement_route is not None:
            choices = await achievement_route.candidates(snap, inventory, bag, completed, scores, remaining)
            result = [Candidate(objective, action, rank)
                      for objective, action, rank in choices if not self.probe.deferred(action.name, action_key(action))]
            self.mining_route_blocked = False
            return result
        elif goal:
            route = [(goal, goal, 1, 1)]
        else:
            route = [(aid, item, quantity, cost) for aid, (item, quantity, cost) in ROUTES.items()
                     if (aid == advancement if advancement else aid not in completed and aid in scores)]
        available = []
        for objective, item, quantity, cost in route:
            points = scores.get(objective, 1)
            missing = max(0, quantity - stock(bag, item))
            if not missing:
                continue
            # 开局优先保证工具链，后段利用已获得的材料。
            effective = max(1, cost * (0.45 + 0.55 * missing / quantity))
            if not (goal or advancement) and remaining < cost * 4:
                effective *= cost * 4 / max(1, remaining)
            if elapsed < 1800 and not bag.get("iron_pickaxe") and item in DIAMOND_GOALS:
                effective *= 8
            available.append((points / effective, objective, item, quantity))
        result = []
        available.sort(key=lambda route: (route[1] == preferred_advancement, route[0], route[1]), reverse=True)
        for rank, objective, item, quantity in available:
            if objective == preferred_advancement and bag["iron_ingot"] < shared_iron:
                action = await self.need(snap, inventory, bag, "iron_ingot", shared_iron)
            else:
                action = await self.need(snap, inventory, bag, item, quantity)
            if not action or self.probe.deferred(action.name, action_key(action)):
                if objective == preferred_advancement and self.waiting_for_furnace:
                    return []
                continue
            result.append(Candidate(objective, action, rank))
            if not compare_advancements or objective == preferred_advancement or len(result) >= 3:
                break
        bounded_request = goal is not None or advancement is not None
        if not result and available and self.mining_route_blocked and not self.waiting_for_furnace:
            home = stand_cell(snap)
            if home in self.passage_rooms and (action := await self.retreat_in_mine(snap)):
                return [Candidate("矿道回退", action, 0)]
            if action := await self.change_mining_stand(snap):
                return [Candidate("换位置找矿", action, 0)]
            # A bounded request has no broader objective to recover, but a
            # full score run can still search for another resource surface.
            if not bounded_request:
                self.mining_route_blocked = False
        if not result and available and not (self.waiting_for_furnace or self.mining_route_blocked):
            point = await self.probe.explore(snap)
            if point and (action := await self.explore_action(snap, point)):
                result.append(Candidate("探路", action, 0))
            elif trim := await self.probe.canopy_descent(snap, obstruction=True):
                leaf, block = trim
                action = Action("dig", {"pos": list(leaf), "collect": False},
                                "清理挡住安全落脚点的树叶", "dig", block=block, evidence=leaf)
                result.append(Candidate("探路", action, 0))
            elif (landing := await self.probe.canopy_descent(snap, max_drop=4)) and not unsafe_destination(snap, landing):
                if stand_cell(snap)[1] - landing[1] == 4:
                    x, _, z = stand_position(landing)
                    yaw = math.atan2(snap.pos[0] - x, snap.pos[2] - z)
                    action = Action("control", {"forward": True, "yaw": yaw, "ms": 330},
                                    "落到已核对的干燥地面", "move", evidence=landing)
                    result.append(Candidate("探路", action, 0))
        if compare_mining_targets and len(result) == 1:
            return await self.mining_choices(snap, result[0])
        return result

    async def prepare_spare_pickaxe(self, snap, inventory, bag, goal):
        held = inventory.get("held") or {}
        picks = [item for item in inventory.get("items") or () if item.get("name") in PICKS]

        name = held.get("name")
        diamond_goal = goal in DIAMOND_GOALS
        diamond_tools = [item for item in picks if item.get("name") in pick_choices(3)]
        if worn_pick(held) and (name != "wooden_pickaxe" or not meets_pick_requirement(bag, 2)):
            same = [item for item in picks if item.get("name") == name]
            if name in RECIPES and all(worn_pick(item) for item in same):
                if (name == "stone_pickaxe" and diamond_goal and not diamond_tools
                        and bag["iron_ingot"] and 2 <= bag["stick"] < 4
                        and stock(bag, "@planks") < 2 and not stock(bag, "@log")
                        and PICK_DURABILITY[name] - held.get("durability_used", 0) >= 8):
                    return None
                action = await self.need(snap, inventory, bag, name, bag[name] + 1)
                if action:
                    return replace(action, summary=f"耐久较低，准备备用镐，{action.summary}")

        if diamond_goal and diamond_tools and all(worn_pick(item) for item in diamond_tools):
            action = await self.need(snap, inventory, bag, "iron_pickaxe", bag["iron_pickaxe"] + 1)
            if action:
                return replace(action, summary=f"耐久较低，提前补铁镐，{action.summary}")
        return None

    async def mining_choices(self, snap, primary):
        action = primary.action
        if (action.name != "dig" or not action.item or action.block in WORKSTATIONS or action.purpose
                or self.mining_targets.get(action.item) == (action.block, action.evidence)):
            return [primary]
        stone_stairs = action.item == "@stone" and self.enclosed_mining and self.probe.cube_batch
        if stone_stairs and self.stone_step and self.stone_step[0] == stand_cell(snap):
            return [primary]
        hits = self.probe.recent_visible(snap, action.block)

        x, y, z = stand_cell(snap)
        support = (x, y - 1, z)
        points = [action.evidence]
        for _, point in hits:
            if (point in (action.evidence, support) or eye_distance(snap, point) > 4.1
                    or not ore_target_allowed(action.block, point)
                    or self.probe.deferred("dig", point) or self.probe.deferred("approach", point)
                    or not await self.passage_cut_allowed(snap, point, action.block)):
                continue
            if (action.block in MINE_ORES or (self.probe.cube_batch and action.block in STONE)) and not (
                    await self.safe_ore_face(snap, point)):
                continue
            points.append(point)
            if len(points) == 3:
                break
        if len(points) == 1:
            return [primary]

        return [replace(primary, action=replace(
            action, args={**action.args, "pos": list(point)}, evidence=point,
            summary=f"{action.summary}，{action.block} 坐标 {point}，距离 {eye_distance(snap, point):.1f} 格",
        )) for point in points]

    def can_use_food(self, item, status, bag=None):
        if not can_eat(item, status):
            return False
        reserve = self.food_reserves.get(item, 0) if status.get("health", 20) > LOW_FOOD_HEALTH else 0
        return bag is None or bag[item] > reserve

    @staticmethod
    def low_mining_vitals(status, *, default=20):
        return status.get("food", default) < MIN_TUNNEL_FOOD or status.get("health", default) < MIN_TUNNEL_HEALTH

    async def leave_for_food(self, snap, inventory, bag, achievement_route):
        dim = snap.scope[2]
        if dim == "nether":
            if achievement_route is None:
                return True, None
            action = await achievement_route.return_for_food(snap, inventory, bag)
            self.waiting_for_food = action is None and achievement_route.food_portal_pending()
            return True, action
        if dim != "overworld":
            return False, None
        home = stand_cell(snap)
        entrance = self.mine_exit.entrance
        if entrance is not None and home[1] <= entrance[1] and self.mine_exit.in_mine(snap, self.passage_rooms):
            if action := await self.return_to_mine_entrance(snap, bag, direct=True):
                return True, action
        if not await self.probe.underground_cover(snap, home):
            return False, None
        x, y, z = home
        target = entrance if entrance is not None and entrance[1] > y else (x, y + 16, z)
        return True, await self.climb_surface(snap, inventory, bag, target, stand_goal=True)

    async def finish_food_search(self, snap, *, reached_surface):
        self.food_search_failed = True
        if self.journal is not None:
            await self.journal.event("补给搜索结束", 结果="继续任务", 到达地表=reached_surface, 坐标=snap.pos,
                                     饱食度=snap.status.get("food"), 血量=snap.status.get("health"))

    async def supplies(self, snap, inventory, bag, *, achievement_route=None, search=True):
        def available(action):
            if action and not self.probe.deferred(action.name, action_key(action)):
                return replace(action, food_supply=True)
            return None

        def preference(name):
            return (bag[name] <= self.food_reserves.get(name, 0), name in RAW_MEAT)

        self.waiting_for_food = False
        low_vitals = self.low_mining_vitals(snap.status)
        if not low_vitals:
            self.food_search_failed = False
        meat_count = sum(bag[raw] + bag[COOKED_MEAT[raw]] for raw in ANIMALS.values())
        if meat_count >= MEAT_RESERVE:
            self.restocking_meat = False
        eligible = [name for name in FOOD_PRIORITY if self.can_use_food(name, snap.status, bag)]
        for name in sorted(eligible, key=preference):
            if action := available(Action("use_item", {"item": name, "timeout": 2500},
                                          "进食恢复", "food", name)):
                return action

        cooking_here = False
        for point, product in tuple(self.food_batches.items()):
            if math.dist(snap.pos, point) > 3.5:
                continue
            view = self.furnaces.get(point)
            if self.probe.deferred(FOOD_SUPPLY, point):
                cooking_here |= view is None or (view[1].get("info") or {}).get("burning") is True
                continue
            if not await self.work_block_reachable(snap, point):
                continue
            block = (await self.probe.block(snap, point, renewed=True)).get("name")
            if block and block != "furnace":
                self.forget_station(point)
                continue
            action = await self.smelt(snap, inventory, bag, product, 1, (), local_only=True, furnace=point)
            if action := available(action):
                return action
            if view_is_current(view):
                sections = view_sections(view)
                inputs = sections.get("input") or ()
                outputs = sections.get("output") or ()
                has_input = any(stack.get("name") == SMELTS[product] for stack in inputs)
                if not has_input and not any(stack.get("name") == product for stack in outputs):
                    self.food_batches.pop(point, None)
                else:
                    self.probe.defer(FOOD_SUPPLY, point, FURNACE_COOK_SECONDS / 2)
                    cooking_here |= has_input and (view[1].get("info") or {}).get("burning") is True

        if eligible:
            return None
        if cooking_here and snap.status.get("health", 20) > LOW_FOOD_HEALTH:
            if search and low_vitals and not self.food_search_failed:
                self.waiting_for_food = True
                self.blocked_reason = "等待附近的食物烤熟"
            return None
        raw = next((name for name in COOKED_MEAT if bag[name]), None)
        if raw and needs_food(snap.status):
            action = await self.smelt(snap, inventory, bag, COOKED_MEAT[raw], 1, (), local_only=True)
            if action := available(action):
                return action
        if not search or self.food_search_failed:
            return None
        needs_supplies = low_vitals and snap.status.get("food", 20) < 20
        if needs_supplies or self.restocking_meat:
            leaving, action = await self.leave_for_food(snap, inventory, bag, achievement_route)
            if leaving:
                if action := available(action):
                    return replace(action, summary=f"外出补给，{action.summary}")
                if not self.waiting_for_food:
                    self.restocking_meat = False
                    if needs_supplies:
                        await self.finish_food_search(snap, reached_surface=False)
                return None
        if meat_count < MEAT_RESERVE and (self.restocking_meat or needs_supplies):
            action = available(await self.pickup(snap, "@meat")) if self.allow_pickup else None
            if action is None:
                action = available(await self.hunt(snap))
            self.restocking_meat = action is not None
            if action:
                return action
        if not needs_supplies:
            return None
        if bag["wheat"] >= 3:
            action = await self.need(snap, inventory, bag, "bread", 1)
        else:
            action = await self.gather(snap, inventory, bag, "wheat")
        if action := available(action):
            return action
        await self.finish_food_search(snap, reached_surface=snap.scope[2] == "overworld")
        return None

    async def recover(self, snap, inventory, reason, *, combat=None):
        status = snap.status
        if needs_air(status, 12 if reason in HOSTILE_REASONS else 8):
            return await self.recover_air(snap, emergency=True)
        if reason in HOSTILE_REASONS:
            ranked = combat.threats(snap) if combat else counted_threats(snap, self.probe)
            blocked = combat.blocked_edges if combat else ()
            close_creeper = next((mob for _, dist, _, mob in ranked if mob.get("name") == "creeper"
                                  and -dist <= 3.3 and (pos := position(mob.get("pos")))
                                  and self.probe.inside(snap, pos, 1)), None)
            shield = shield_action(inventory, close_creeper) if close_creeper else None
            pursuit = combat.pursuit_threats(snap) if combat and combat.retreating else ()
            threats = [(coord, margin - negative_distance) for margin, negative_distance, _, mob in pursuit or ranked
                       if (coord := position(mob.get("pos"))) is not None]
            escape = None
            if not status.get("in_water") and (threats or reason in RANGED_REASONS):
                if combat:
                    try:
                        async with asyncio.timeout(0.35 if shield else 0.6):
                            escape = await self.retreat_from_hostiles(snap, threats, blocked=blocked,
                                                                     preferred=combat.direction, control_only=True,
                                                                     pathfinding=not close_creeper)
                    except TimeoutError:
                        pass
                else:
                    escape = await self.retreat_from_hostiles(snap, threats)
            if escape and (not shield or (escape.evidence and
                                          math.dist(stand_position(escape.evidence), position(close_creeper["pos"])) >= 3.3)):
                return escape
            if shield:
                return shield
            if threats and status.get("move_to_require_full_path") is True:
                try:
                    async with asyncio.timeout(0.35):
                        if escape := await self.retreat_over_water(snap, threats, blocked=blocked):
                            return escape
                except TimeoutError:
                    pass
            if threats and (combat is None or not combat.tried_unchecked):
                if burst := self.immediate_escape(snap, threats, blocked=blocked, keep_margin=combat is not None):
                    return burst
            if combat and ranked:
                if any(mob.get("name") in AVOID_ON_SIGHT for _, _, _, mob in ranked):
                    return None
                ident = combat.corner_target(snap, ranked) if not close_creeper else None
                if ident is not None:
                    nearby = [point for _, _, _, mob in ranked if (point := position(mob.get("pos")))]
                    try:
                        async with asyncio.timeout(0.25):
                            if await self.probe.cornered(snap, nearby):
                                return combat.corner_defense(snap, inventory, ident)
                    except TimeoutError:
                        pass
                _, _, _, nearest = max(ranked, key=lambda row: row[1])
                return shield_action(inventory, nearest, ms=450)
            return None
        border = self.probe.bounds.get(snap.scope[2])
        target = (border.x, snap.pos[1], border.z) if border else stand_cell(snap)
        if point := await self.probe.escape_step(snap, target):
            return move(point, "撤离危险地面", emergency=True)
        return None

    def retreat_water_lane_clear(self, snap, landing):
        end = stand_position(landing)
        steps = max(1, math.ceil(math.dist(snap.pos, end)))
        for step in range(1, steps + 1):
            sample = tuple(a + (b - a) * step / steps for a, b in zip(snap.pos, end))
            if approaching_hostile(snap, sample, probe=self.probe):
                return False
        return True

    async def retreat_over_water(self, snap, threats, *, blocked):
        def clearance(pos):
            return min(math.dist(pos, foe) - reach for foe, reach in threats)

        start = clearance(snap.pos)

        def accepts(landing):
            return (retreat_edge(stand_cell(snap), landing) not in blocked
                    and clearance(stand_position(landing)) - start >= 0.15
                    and self.retreat_water_lane_clear(snap, landing))

        if snap.status.get("in_water"):
            return await self.find_nearby_shore(snap, radius=SPRINT_MAX_STEPS, accepts=accepts, retreat=True)
        x, y, z = stand_cell(snap)
        # Look for a dry bank along the same short retreat directions used on land.
        targets = [(x + dx * SPRINT_MAX_STEPS, y, z + dz * SPRINT_MAX_STEPS) for dx, dz in CARDINAL]
        for target in sorted(targets, key=lambda point: clearance(stand_position(point)), reverse=True):
            if action := await self.approach_over_water(snap, target, accepts=accepts, retreat=True):
                return action
        return None

    def uses_control_for_escape(self, snap):
        return (snap.scope[2] == "overworld"
                and (snap.status.get("is_day") is False or snap.arrow_hit is not None
                     or any(exposed is True for _, _, exposed in self.probe.archer_lanes(snap))))

    async def control_evade(self, snap, point, *, running=False):
        if not self.probe.deferred("control", point) and (args := await self.probe.evade_args(snap, point, running=running)):
            summary = "沿已核对的短路段躲避射击" if snap.arrow_hit else "转向沿已核对的短路段撤离"
            return Action("control", args, summary, "evade", emergency=True, evidence=point,
                          purpose="combat_movement" if running else "")
        return None

    def immediate_escape(self, snap, threats, *, blocked=(), keep_margin=False):
        def clearance(pos):
            return min(math.dist(pos, foe) - reach for foe, reach in threats)

        current = clearance(snap.pos)
        x, y, z = stand_cell(snap)
        candidates = []
        for dx, dz in CARDINAL:
            for distance in range(1, EVADE_MAX_STEPS + 1):
                point = (x + dx * distance, y, z + dz * distance)
                gain = clearance(stand_position(point)) - current
                if gain <= 0.15 or retreat_edge(stand_cell(snap), point) in blocked or self.probe.deferred("control", point):
                    continue
                if keep_margin and self.probe.escape_floor_hint(snap, (point[0] + dx, y, point[2] + dz)) is not True:
                    continue
                if args := self.probe.burst_args(snap, point):
                    target = stand_position(point)
                    away = not approaching_hostile(snap, target, probe=self.probe)
                    known = self.probe.escape_floor_hint(snap, point) is True
                    candidates.append((away, known, gain, point, args))
        if candidates:
            _, _, _, point, args = max(candidates, key=lambda candidate: candidate[:3])
            return Action("control", args, "危急短冲，使用已有观察", "burst", emergency=True, evidence=point)
        return None

    async def retreat_from_hostiles(self, snap, threats, *, blocked=(), preferred=None, control_only=None,
                                    pathfinding=False):
        home = stand_cell(snap)
        keep_margin = control_only is True
        if control_only is None:
            control_only = self.uses_control_for_escape(snap)
        walked = set(self.probe.walked)
        nearby = {(home[0] + dx, home[1] + dy, home[2] + dz)
                  for dx, dz in CARDINAL for dy in (0, 1, -1)}
        nearby.update(point for point in walked if math.dist(home, point) <= 4)
        straight = {}
        turn_ahead = False
        if keep_margin and preferred and not preferred[1]:
            dx, _, dz = preferred
            turn_ahead = any(self.probe.escape_floor_hint(snap, (home[0] + dx * step, home[1], home[2] + dz * step))
                             is False for step in range(1, 5))
        move_steps = 6 if snap.status.get("is_day") is False else 4
        allow_sprint = self.probe.can_sprint(snap)
        if snap.status.get("on_ground") or keep_margin:
            max_steps = SPRINT_MAX_STEPS if allow_sprint else move_steps
            for dx, dz in CARDINAL:
                path = tuple((home[0] + step * dx, home[1], home[2] + step * dz) for step in range(1, max_steps + 1))
                for count in range(2, max_steps + 1):
                    straight[path[count - 1]] = path[:count]
            nearby.update(straight)

        lanes = self.probe.archer_lanes(snap)
        archer = next((point for _, point, exposed in lanes if exposed is True), None)
        if archer is None and snap.arrow_hit:
            archer = next((point for ident, point in nearby_archers(snap) if ident == snap.arrow_hit[0]), None)
        if archer:
            reach = max(ARCHER_RANGE, max((reach for foe, reach in threats if foe == archer), default=0))
            threats = [(foe, limit) for foe, limit in threats if foe != archer] + [(archer, reach)]
        def clearance(pos):
            return min((math.dist(pos, foe) - reach for foe, reach in threats), default=0)

        current = clearance(snap.pos)
        if archer:
            shot_x, shot_z = archer[0] - snap.pos[0], archer[2] - snap.pos[2]
            shot_length = math.hypot(shot_x, shot_z)

        def escape_gain(pos):
            separation = clearance(pos) - current
            if not archer and not snap.arrow_hit:
                return separation
            if separation < -0.15:
                return separation
            if archer and shot_length:
                if math.dist(pos, archer) < math.dist(snap.pos, archer) - 0.15:
                    return -1
                dx, dz = pos[0] - snap.pos[0], pos[2] - snap.pos[2]
                lateral = abs(dx * shot_z - dz * shot_x) / shot_length
                return 0.7 * separation + 1.25 * lateral
            _, impact = snap.arrow_hit
            return separation + math.dist(pos, impact) - math.dist(snap.pos, impact)

        candidates = []
        for point in nearby:
            edge = retreat_edge(stand_cell(snap), point)
            if edge in blocked:
                continue
            if (point[1] < home[1] and point not in walked
                    and not (snap.status.get("is_day") is False and snap.status.get("on_ground"))):
                continue
            if not control_only and not self.probe.waypoint_available(snap, point, retreat=True):
                continue
            target = stand_position(point)
            path = straight.get(point, (point,))
            gain = escape_gain(target)
            heading = sum(a * b for a, b in zip(edge[1], preferred)) if preferred else 0
            detour = (keep_margin or bool(blocked)) and len(path) == 1 and -0.15 <= gain < 0.15 and heading >= 0
            min_gain = -0.15 if keep_margin else 0.15
            if detour or (gain >= 0.15 and all(escape_gain(stand_position(step)) >= min_gain for step in path)):
                fresh = not any(self.probe.deferred("avoid_return", step) for step in path)
                away = not any(approaching_hostile(snap, stand_position(step), probe=self.probe) for step in path)
                if detour and not away:
                    continue
                early_turn = turn_ahead and 2 <= len(path) <= EVADE_MAX_STEPS and heading == 0
                checked_turn = early_turn and all(self.probe.escape_floor_hint(snap, step) is True for step in path)
                score = gain + (0.75 if point in walked else 0)
                if control_only:
                    yaw = snap.status.get("yaw")
                    held = snap.status.get("held_controls") or {}
                    if isinstance(yaw, (int, float)) and "forward" in held.get("keys", ()):
                        x, _, z = stand_position(point)
                        next_yaw = math.atan2(snap.pos[0] - x, snap.pos[2] - z)
                        score -= 0.6 * abs(math.remainder(next_yaw - yaw, math.tau)) / math.pi
                    score -= 0.25 * abs(point[1] - home[1])
                    if edge[1] == preferred:
                        score += 0.5
                candidates.append((away, early_turn, checked_turn, fresh, not control_only and point in walked, score, point))
        async def control_route(point):
            path_size = len(straight.get(point, (point,)))
            direction = retreat_edge(stand_cell(snap), point)[1]
            turning = keep_margin and preferred and direction != preferred and path_size <= EVADE_MAX_STEPS
            sprint = allow_sprint and path_size >= SPRINT_MIN_STEPS and not turning
            evade = control_only and path_size <= EVADE_MAX_STEPS
            if not (sprint or evade) or self.probe.deferred("control", point):
                return None
            if keep_margin and not await self.probe.retreat_margin(snap, point):
                return None
            if sprint:
                if args := await self.probe.sprint_args(snap, point):
                    summary = "沿逐格核对的平地短时疾跑"
                    if archer or snap.arrow_hit:
                        summary = "沿已核对路段疾跑，避开射线"
                    return Action("control", args, summary, "sprint",
                                  emergency=True, evidence=point)
            if evade and (action := await self.control_evade(snap, point, running=keep_margin)):
                if archer and not snap.arrow_hit:
                    return replace(action, summary="沿短路段提前离开射线")
                return action
            return None

        ordered = sorted(candidates, reverse=True)
        if pathfinding and snap.status.get("on_ground") and not snap.status.get("in_water"):
            terrain = Terrain(self.probe, snap)
            directions = dict.fromkeys(retreat_edge(stand_cell(snap), row[-1])[1][::2] for row in ordered if row[0])
            waypoints = ()
            try:
                async with asyncio.timeout(0.32):
                    for dx, dz in directions:
                        path = []
                        previous = home
                        for step in range(1, SPRINT_MAX_STEPS + 1):
                            x, y, z = previous[0] + dx, previous[1], previous[2] + dz
                            if (step - 1) % 3 == 0:
                                # Read a short stretch together so a cold scan can still yield a usable prefix.
                                await terrain.read([(x + dx * n, y + dy, z + dz * n)
                                                    for n in range(3) for dy in (-1, 0, 1)], {})
                            for landing in ((x, y, z), (x, y + 1, z), (x, y - 1, z)):
                                target = stand_position(landing)
                                if (not self.probe.inside(snap, landing, 1)
                                        or escape_gain(target) < -0.15
                                        or approaching_hostile(snap, target, probe=self.probe)
                                        or not await terrain.dry_step(previous, landing)):
                                    continue
                                path.append(landing)
                                previous = landing
                                if (escape_gain(target) >= 0.15 and not self.probe.deferred("move_to", landing)
                                        and (len(path) >= 3 or len(path) > len(waypoints))):
                                    waypoints = tuple(path)
                                break
                            else:
                                break
                        if len(waypoints) >= 3:
                            break
            except TimeoutError:
                pass
            if waypoints:
                point = waypoints[-1]
                route = {"kind": "walk", "origin": home, "landing": point, "target": point, "goal": point,
                         "waypoints": waypoints, "cost": len(waypoints), "complete": False,
                         "reason": "沿干燥落脚点远离追击者"}
                action = move(point, "沿已核对的干燥路线撤离", emergency=True, purpose="retreat_walk")
                # The last checked cell also provides a runout when pathfinder stops on the preceding cell.
                return replace(action, route=route, args={**action.args, "range": 1 if len(waypoints) >= 3 else WAYPOINT_RANGE,
                                                         "timeout": 1000 + 330 * len(waypoints)})
        if keep_margin and ordered:
            point = ordered[0][-1]
            if action := await control_route(point):
                return action
            for offset in range(1, len(ordered), 6):
                routes = await asyncio.gather(*(control_route(choice[-1]) for choice in ordered[offset:offset + 6]))
                if action := next((route for route in routes if route), None):
                    return action
            return None

        for *_, point in ordered:
            if action := await control_route(point):
                return action
            path = straight.get(point, (point,))
            if control_only:
                continue
            if len(path) > move_steps:
                continue
            ground = await asyncio.gather(*(self.probe.floor_check(snap, step) for step in path))
            if not all(site.safe for site in ground):
                continue
            if point[1] < home[1] and point not in walked:
                clearance = await self.probe.block(snap, (point[0], home[1] + 1, point[2]))
                if not walk_clearance(clearance):
                    continue
            if not self.probe.deferred("move_to", point):
                description = "沿连续核对过的干燥地面拉开距离" if len(path) > 1 else "远离近处威胁，优先返回走过的干燥路点"
                return move(point, description, emergency=True)
            if (point in walked and not self.probe.deferred("control", point)
                    and await self.probe.step_up_clearance(snap, point)):
                target_x, _, target_z = stand_position(point)
                yaw = math.atan2(snap.pos[0] - target_x, snap.pos[2] - target_z)
                return Action("control", {"forward": True, "jump": True, "yaw": yaw, "ms": 350, "stop_on": []},
                              "短跳撤上确认过的台阶", "move", emergency=True, evidence=point)
        return None

    async def need(self, snap, inventory, bag, item, quantity, visited=(), *, workbench=None):
        have = stock(bag, item)
        if have >= quantity or item in visited:
            return None
        chain = (*visited, item)
        if item == "@planks":
            wood = max(WOODS, key=lambda w: (bag[w + "_log"], bag[w + "_planks"]))
            selected = wood + "_planks"
            if not bag[wood + "_log"]:
                if action := await self.gather(snap, inventory, bag, "@log"):
                    return action
                if self.controlled_collection:
                    return await self.gather(snap, inventory, bag, "@planks")
                return None
            return await self.need(snap, inventory, bag, selected, bag[selected] + quantity - have, chain)
        if item == "@coal":
            return await self.gather(snap, inventory, bag, "coal")
        if item == "cobblestone":
            return await self.gather(snap, inventory, bag, "@stone")
        if item in GATHER:
            if item == "@log" or item in LOGS:
                return await self.gather(snap, inventory, bag, item, remaining=quantity - have)
            return await self.gather(snap, inventory, bag, item)
        if item in SMELTS:
            return await self.smelt(snap, inventory, bag, item, quantity - have, chain)
        if item not in RECIPES:
            return None
        if item in WORKSTATIONS:
            if self.station_reserved(item):
                return None
            if self.allow_pickup and (pickup := await self.pickup(snap, item)):
                return pickup
        output, materials, table = RECIPES[item]
        # Copying a template consumes one of the two output templates' worth of stock.
        items = (1 if item == "netherite_upgrade_smithing_template"
                 else math.ceil((quantity - have) / output))
        for ingredient, amount in materials.items():
            if stock(bag, ingredient) < amount * items:
                return await self.need(snap, inventory, bag, ingredient, amount * items, chain)
        station = workbench
        if table:
            nearby_only = item in WOOD_AXE_RECIPES
            if station is None:
                station = await self.station(snap, inventory, bag, "crafting_table", nearby_only=nearby_only)
            if isinstance(station, Action):
                return station
            if not station:
                return await self.need(snap, inventory, bag, "crafting_table", 1, chain)
            if not nearby_only and not await self.work_block_reachable(snap, station):
                return await self.move_toward(snap, station, "走近工作台", detour=True, work_block=True)
        expected = 1 if item == "netherite_upgrade_smithing_template" else items * output
        return Action("craft", {"item": item, "count": items * output},
                      LABELS.get(item, "合成物品"), "gain", item, expected, evidence=station or ())

    async def station(self, snap, inventory, bag, name, *, nearby_only=False):
        owned = []
        missing = set()
        for point in sorted(self.placed_stations, key=lambda point: eye_distance(snap, point)):
            if self.placed_stations[point] != name:
                continue
            present = (await self.probe.block(snap, point, renewed=True)).get("name")
            if present and present != name:
                self.forget_station(point)
                missing.add(point)
                continue
            if present == name and await self.work_block_reachable(snap, point):
                return point
            owned.append(point)

        external = sorted({point for _, point in await self.probe.visible(snap, {name})
                           if point not in missing and point not in owned
                           and not self.probe.deferred("approach", point)},
                          key=lambda point: (eye_distance(snap, point), point))
        for point in external:
            if await self.work_block_reachable(snap, point):
                return point
        nearby = [point for point in external
                  if math.dist(snap.pos, point) <= 8 and abs(snap.pos[1] - point[1]) < 3]
        label = WORKSTATIONS[name]
        if not nearby_only:
            if point := next((point for point in owned if not self.probe.deferred("approach", point)), None):
                return point
            if nearby:
                return nearby[0]
        distant = next((point for point in external if point not in nearby), None) if not nearby_only else None
        if self.station_reserved(name):
            self.blocked_reason = self.blocked_reason or f"现有{label}暂时无法使用或回收"
            return distant
        if not bag[name]:
            if distant and self.enclosed_mining and abs(snap.pos[1] - distant[1]) >= 3:
                materials = RECIPES[name][1]
                if all(stock(bag, item) + (4 * stock(bag, "@log") if item == "@planks" else 0) >= amount
                       for item, amount in materials.items()):
                    return await self.need(snap, inventory, bag, name, 1)
            return distant
        x, y, z = stand_cell(snap)
        station = WORKSTATIONS[name]
        sites = [(x + dx, y + dy, z + dz) for dy in (0, -1, 1) for dx, dz in PLACEMENT_OFFSETS]
        for point in sorted(sites, key=lambda point: math.dist(snap.pos, stand_position(point))):
            if eye_distance(snap, point) > 4.1 or self.probe.deferred("place", point):
                continue
            if await self.workstation_site_allowed(snap, point):
                return Action("place", {"item": name, "pos": list(point)}, f"放置{station}",
                              "place", name, evidence=point)
        if nearby_only:
            return None
        for dx, dz in CARDINAL:
            point = (x + dx, y, z + dz)
            if self.passage_cell_protected(point, excavated=False) or not self.probe.inside(snap, point, 1):
                continue
            block = (await self.probe.block(snap, point)).get("name")
            if block not in STAIR_ROCK:
                continue
            support = await self.probe.block(snap, (point[0], y - 1, point[2]))
            if not solid_ground(support.get("name")) or wet_block(support):
                continue
            action = await self.dry_cut(snap, inventory, bag, point, block, f"开凿干燥的{station}位",
                                        purpose="workstation_clearance")
            if action:
                return action
        self.blocked_reason = f"附近没有可用的{station}放置点"
        return None

    async def workstation_site_allowed(self, snap, point, *, renewed=False):
        home = stand_cell(snap)
        if self.passage_cell_protected(point, excavated=False):
            return False
        stair = MiningPassage(*self.stone_step) if self.stone_step else None
        if any(step and step.origin == home and step.contains_body(point) for step in (self.mining_passage, stair)):
            return False
        if not (await self.probe.place_check(snap, point, renewed=renewed)
                and await self.work_block_reachable(snap, point, renewed=renewed)):
            return False
        if point in self.passage_shell and not await self.dry_passage_recess(snap, point, renewed=renewed,
                                                                          stable=True):
            return False
        # A cleared tread can predate this run or still be waiting for its first walk.
        x, y, z = point
        terrain = Terrain(self.probe, snap, renewed=renewed)
        for dx, dz in CARDINAL:
            upper = (x + dx, y + 1, z + dz)
            if (await self.probe.floor_check(snap, upper, renewed=renewed)).safe and await terrain.dry_step(upper, point):
                return False
        return True

    def station_reserved(self, name):
        return (name in self.station_drops or name in self.placed_stations.values()
                or bool(self.mined_drop and self.mined_drop[0] == name))

    def forget_station(self, point):
        self.placed_stations.pop(point, None)
        self.station_stands.pop(point, None)
        self.used_stations.discard(point)
        self.furnaces.pop(point, None)
        self.food_batches.pop(point, None)

    def record_station_action(self, action, before_count=0, origin=None):
        point = tuple(action.evidence)
        if not point:
            return
        if action.name == "window/act":
            for operation in action.args.get("ops", ()):
                if (action.food_supply and operation.get("op") == "put"
                        and operation.get("to") == "input" and action.item in COOKED_MEAT):
                    self.food_batches[point] = COOKED_MEAT[action.item]
                    self.probe.defer(FOOD_SUPPLY, point, FURNACE_COOK_SECONDS)
                elif operation.get("op") == "take" and operation.get("from") in {"input", "output"}:
                    self.food_batches.pop(point, None)
        if action.name == "place" and action.item in WORKSTATIONS:
            self.placed_stations[point] = action.item
            if origin is not None:
                self.station_stands[point] = cell(origin)
            self.used_stations.discard(point)
            self.furnaces.pop(point, None)
            self.station_drops.pop(action.item, None)
        elif point in self.placed_stations:
            if action.name == "craft" or (action.name == "window/act" and action.verify == "gain"):
                self.used_stations.add(point)
            elif action.name == "dig":
                if action.verify in BLOCK_BREAKS:
                    self.station_drops[self.placed_stations[point]] = (
                        point, before_count, time.monotonic() + STATION_RECOVERY_SECONDS)
                self.forget_station(point)

    async def recover_stations(self, snap, inventory, bag):
        for name, (point, before, expires) in tuple(self.station_drops.items()):
            if bag[name] > before or time.monotonic() >= expires:
                self.station_drops.pop(name)
                continue
            if inventory.get("empty_slots") == 0:
                continue
            center = stand_position(point)
            if math.dist(snap.pos, center) > 3.5:
                action = await self.move_toward(snap, point, f"走近上次拆除{WORKSTATIONS[name]}的位置", detour=True)
            else:
                try:
                    drops = await self.probe.dropped_items(snap)
                except GameError:
                    continue
                nearby = next((drop for drop in collectible_drops(drops)
                               if drop.name == name and math.dist(drop.pos, center) <= 2.5), None)
                if nearby is None:
                    self.station_drops.pop(name)
                    continue
                action = await self.pickup_route(snap, nearby.pos, f"拾回拆下的{WORKSTATIONS[name]}",
                                                 item=name, drop_entity=nearby.entity)
            if action:
                return replace(action, purpose="recover_station")
        return None

    async def reclaim_station(self, snap, inventory, destination=(), *, mining=False, crafting=False,
                              finishing=False, departing=False):
        if (not destination and not finishing) or inventory.get("empty_slots") == 0:
            return None
        x, y, z = stand_position(destination) if destination else snap.pos
        next_eye = x, y + 1.62, z
        stations = self.placed_stations if finishing else self.used_stations

        def remembered(action):
            self.reclaiming = destination, mining, crafting, finishing, departing
            return action
        for point in sorted(stations, key=lambda point: eye_distance(snap, point)):
            name = self.placed_stations[point]
            if name in self.station_drops or (crafting and point == tuple(destination)):
                continue
            if not finishing and point in self.food_batches:
                continue
            center = tuple(axis + 0.5 for axis in point)
            current_distance = eye_distance(snap, point)
            next_distance = math.dist(next_eye, center)
            leaving = (finishing or mining or crafting or departing
                       or (next_distance >= 3 and next_distance >= current_distance + 0.4))
            if current_distance > 4 or not leaving or self.probe.deferred("dig", point):
                continue
            block = (await self.probe.block(snap, point, renewed=True)).get("name")
            if block != name:
                if block:
                    self.forget_station(point)
                continue
            if not await self.work_block_reachable(snap, point, renewed=True):
                for stand in reversed(self.probe.walked):
                    origin = stand_position(stand)
                    eye = origin[0], origin[1] + 1.62, origin[2]
                    if (math.dist(origin, snap.pos) > 3.5 or not self.probe.waypoint_available(snap, stand)
                            or math.dist(eye, center) > 4 or unsafe_destination(snap, stand, probe=self.probe)):
                        continue
                    if await self.work_block_reachable(snap, point, origin=origin, renewed=True):
                        if action := await self.resource_route(snap, point, (stand,), f"回到{WORKSTATIONS[name]}回收站位"):
                            return remembered(action)
                continue
            if name == "furnace":
                view = self.furnaces.get(point)
                if not view_is_current(view):
                    if not self.probe.deferred("window/view", point):
                        return remembered(view_action(point, "回收前查看熔炉原料和产物"))
                    continue
                sections = view_sections(view)
                for slot, label in (("output", "产物"), ("input", "原料"), ("fuel", "燃料")):
                    stacks = sections.get(slot) or ()
                    if not stacks:
                        continue
                    item = stacks[0].get("name")
                    if not item:
                        continue
                    return remembered(take_action(point, slot, item, f"回收熔炉前的{label}",
                                                  purpose="recover_station"))
                if not meets_pick_requirement(count_items(inventory), 1):
                    continue
            if not await self.passage_cut_allowed(snap, point, name, renewed=True):
                continue
            home = stand_cell(snap)
            collect = not (self.controlled_collection
                           and (home in self.passage_rooms or home in self.mine_exit.links))
            return remembered(Action("dig", {"pos": list(point), "collect": collect}, f"拆下自用{WORKSTATIONS[name]}",
                                     "break_block", name, block=name, evidence=point))
        return None

    def return_walk_action(self, action):
        if (not action.emergency and action.verify == "sprint" and action.route
                and (self.mine_exit.entrance or tuple(action.route["origin"]) in self.mine_exit.links)):
            walking = move(action.evidence, action.summary, purpose=action.purpose)
            return replace(action, name=walking.name, args=walking.args, verify=walking.verify)
        return action

    async def return_to_mine_entrance(self, snap, bag=None, *, direct=False):
        mine = self.mine_exit
        entrance = mine.entrance
        if (direct and entrance is not None and not mine.direct_return_blocked and not mine.floor_repair
                and snap.status.get("on_ground") and not snap.status.get("in_water")
                and not snap.status.get("submerged")):
            home = stand_cell(snap)
            if home != entrance and home not in mine.direct_return_origins:
                return pathfinder_move(home, entrance, "直达矿洞入口", purpose=MINE_EXIT_DIRECT,
                                       reason="向已记录的矿洞入口寻路")
            if home != entrance:
                mine.direct_return_blocked = True
        return await self.follow_mine_route(snap, entrance, repair_with=bag)

    def mine_retreat_blocked(self, stand):
        return stand in self.blocked_mining_stands or self.probe.deferred("blocked_mining_pocket", stand)

    async def retreat_in_mine(self, snap):
        home = stand_cell(snap)
        previous = [point for point in dict.fromkeys(reversed(self.probe.walked))
                    if abs(point[1] - home[1]) <= 1 and 0 < math.dist(home, point) <= MINE_RETREAT_REACH
                    and not self.mine_retreat_blocked(point)
                    and not self.probe.deferred("mine_retreat", point)
                    and not unsafe_destination(snap, point, probe=self.probe)]
        if not previous:
            return None
        connected = self.mine_exit.distances(home)
        recorded = [point for point in previous if point in connected]
        if recorded:
            for target in recorded:
                if action := await self.follow_mine_route(snap, target, retreat=True):
                    self.probe.defer("blocked_mining_pocket", home, 90)
                    return action
            return None
        legacy = [point for point in previous if self.passage_walk_allowed(home, point)]
        if stand := await self.probe.dry_destination(snap, legacy, returning=True):
            self.probe.defer("blocked_mining_pocket", home, 90)
            return move(stand, "沿走过的路退出不明洞穴边缘")
        return None

    async def follow_mine_route(self, snap, target, *, retreat=False, repair_with=None):
        home = stand_cell(snap)
        if (target is None or home == target or not snap.status.get("on_ground")
                or snap.status.get("in_water") or snap.status.get("submerged")):
            return None

        def edge_blocked(origin, landing):
            return (self.probe.edge_deferred(origin, landing)
                    or (retreat and self.mine_retreat_blocked(landing)))

        distances = self.mine_exit.distances(target, origin=home, edge_blocked=edge_blocked,
                                             max_steps=MINE_RETREAT_REACH - 1 if retreat else None)
        terrain = Terrain(self.probe, snap, renewed=True)
        neighbors = self.mine_exit.links.get(home, ())
        label = "沿已核对的矿道退回安全站位" if retreat else "沿走过的矿道返回地表"
        purpose = "mine_retreat" if retreat else "mine_exit"
        def ordered_neighbors(toward):
            return sorted(set(neighbors) & toward.keys(), key=lambda point: (toward[point], point))

        async def checked_walk(stands, *, reconnect=False):
            for stand in stands:
                if (not self.probe.waypoint_available(snap, stand) or not self.probe.inside(snap, stand, 1)
                        or edge_blocked(home, stand) or unsafe_destination(snap, stand, probe=self.probe)
                        or not await terrain.dry_step(home, stand)
                        or (reconnect and not await terrain.dry_step(stand, home))):
                    continue
                edge = Edge(SearchState(stand), "walk", WALK_COST)
                route = Route((edge,), WALK_COST, label, target, complete=stand == target)
                return self.routed_action(move(stand, label, purpose=purpose), home, edge, route, target)
            return None

        candidates = ordered_neighbors(distances)
        if action := await checked_walk(candidates):
            return action
        if retreat:
            return None
        if repair_with:
            material = next((name for name in BRIDGE_BLOCKS if repair_with.get(name)), None)
            if material:
                for x, y, z in candidates:
                    floor = x, y - 1, z
                    if (not self.probe.deferred("place", floor)
                            and await self.mine_floor_site(snap, floor, material, returning=True, renewed=True)):
                        return Action("place", {"item": material, "pos": list(floor)}, "补回受损的返程底板",
                                      "place", material, evidence=floor, purpose=MINE_EXIT_FLOOR_REPAIR)
        # After a retreat or a changed block, look for a checked connection to a still-linked stand.
        nearby = {point for point in distances if math.dist(home, point) <= 5}
        if nearby:
            action = await self.resource_route(snap, target, nearby, "绕过障碍返回地表",
                                               avoid=neighbors, uphill=True, dry_only=True)
            if action:
                return replace(action, purpose=purpose, route={**action.route, "goal": target,
                               "complete": action.evidence == target})
        if not candidates and target in self.mine_exit.links:
            for before_gap, after_gap in self.mine_exit.route_gaps(home, distances, edge_blocked):
                if home == before_gap:
                    if action := await checked_walk((after_gap,), reconnect=True):
                        return action
                    self.probe.defer_edge(home, after_gap, "walk", 30)
                else:
                    approach = self.mine_exit.distances(before_gap, origin=home, edge_blocked=edge_blocked)
                    if action := await checked_walk(ordered_neighbors(approach)):
                        return action
        return None

    async def work_block_reachable(self, snap, point, *, renewed=False, origin=None, terrain=None, edits=None):
        origin = snap.pos if origin is None else origin
        x, y, z = origin
        eye = x, y + 1.62, z
        center = tuple(axis + .5 for axis in point)
        if math.dist(origin, point) > 3.5 or math.dist(eye, center) > 4:
            return False
        terrain = terrain or Terrain(self.probe, snap, renewed=renewed)
        targets = [center]
        for index, (viewer, axis) in enumerate(zip(eye, point)):
            if viewer < axis or viewer > axis + 1:
                face = axis + (.01 if viewer < axis else .99)
                targets.append((*center[:index], face, *center[index + 1:]))
        for target in targets:
            if all(map(dry_air, await terrain.read(tuple(ray_cells(eye, target)), edits or {}))):
                return True
        return False

    async def direct_walk(self, snap, target, stands, label, *, terrain, avoid=(), check=None, pickup=None,
                          dry_only=False):
        status = snap.status
        home = stand_cell(snap)
        if (status.get("move_to_require_full_path") is not True or status.get("on_ground") is not True
                or status.get("in_water") or status.get("submerged") or status.get("in_lava")
                or snap.scope[2] in self.probe.bounds or home in self.passage_rooms or home in self.mine_exit.mine_stands
                or any(adjacent_stands(home, point) for point in avoid)):
            return None
        for stand in sorted(stands, key=lambda point: (math.dist(home, point), point)):
            goal = stand if target is None else target
            if (stand in avoid or not self.probe.waypoint_available(snap, stand)
                    or not self.probe.inside(snap, stand, 1) or self.probe.deferred("pathfinder_goal", goal[::2])
                    or unsafe_destination(snap, stand, probe=self.probe)
                    or not await terrain.dry_step(stand, stand)
                    or (check is not None and not await check(SearchState(stand), terrain))):
                continue
            action = pathfinder_move(home, stand, label, target=target)
            if pickup:
                pickup_action = self.approach_drop(stand, *pickup)
                action = replace(pickup_action, route=action.route)
            timeout = min(60_000, path_timeout(math.dist(home, stand)))
            args = {**action.args, "require_full_path": True, "timeout": timeout}
            if not dry_only and not pickup and status.get("move_to_allow_water") is True:
                args["allow_water"] = True
            return replace(action, args=args)
        return None

    async def resource_route(self, snap, target, stands, label, *, wood=False, pickup=None, avoid=(),
                             check=None, walk_span=1, partial=False, descent=None, uphill=False, known_only=False,
                             sheltered=False, dry_only=False):
        status = getattr(snap, "status", {})
        home = stand_cell(snap)
        avoid = set(avoid)
        stands = set(stands) - {home} - avoid
        confined = home in self.passage_rooms
        if status.get("on_ground") is False or status.get("in_water") or status.get("submerged"):
            return None
        known_stands = self.passage_rooms | self.mine_exit.links.keys() | set(self.probe.walked) if known_only else None
        terrain = Terrain(self.probe, snap)
        if not (known_only or sheltered or descent):
            if action := await self.direct_walk(snap, target, stands, label, terrain=terrain, avoid=avoid,
                                                check=check, pickup=pickup, dry_only=dry_only):
                return action
        radius = WOOD_SEARCH_RADIUS if wood else HORIZONTAL_RANGE
        pickup_entry = None
        new_pickup_entry = confined and pickup and target in stands and target not in self.passage_links.get(home, ())
        if new_pickup_entry:
            if await self.passage_entry_allowed(snap, home, target, terrain=terrain):
                pickup_entry = target

        def destinations_for(origin):
            x, y, z = origin
            adjacent = ((x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, -1, 1))
            destinations = tuple(landing for landing in adjacent if self.passage_walk_allowed(origin, landing))
            if origin == home and new_pickup_entry:
                destinations = tuple(landing for landing in destinations if landing != target)
            if origin == home and descent and descent not in destinations:
                destinations += (descent,)
            pickup_landing = pickup_entry if origin == home else None
            if pickup_landing is not None:
                destinations = (*destinations, pickup_landing)
            if known_stands is not None:
                destinations = tuple(landing for landing in destinations if landing in known_stands)
            return destinations, pickup_landing

        def can_clear_leaves(origin, blockers):
            return origin not in self.passage_rooms and (
                origin != home or bool(self.clear_leaf(snap, *max(blockers, key=lambda row: row[0][1]))))

        progress_avoid = set(self.probe.walked) if partial else ()
        route = await find_walk_route(
            terrain, home, stands, destinations_for, radius=radius, avoid=avoid, check=check,
            clear_leaves=can_clear_leaves if wood else None, partial=partial, progress_avoid=progress_avoid,
            uphill=uphill, sheltered=sheltered)
        if route is None:
            return None
        first = route.steps[0]
        if first.kind == "leaves":
            action = self.clear_leaf(snap, *max(first.work, key=lambda row: row[0][1]))
        else:
            span = 1 if confined else walk_span
            landings = tuple(walk_prefix(
                home, route.steps, span,
                lambda point: point not in avoid and self.probe.waypoint_available(snap, point),
            ))
            if not landings:
                return None
            waypoint = landings[-1]
            action = (self.approach_drop(waypoint, *pickup, arriving=route.complete and waypoint == route.goal)
                      if pickup else move(waypoint, label))
            if first.kind == "pickup":
                action = replace(action, purpose="passage_entry")
            if wood and span > RESOURCE_WALK_SPAN:
                timeout = path_timeout(len(landings))
                action = replace(action, args={**action.args, "timeout": timeout})
        return self.routed_action(action, home, first, route, route.goal if target is None else target)

    async def move_toward(self, snap, point, label, *, avoid=(), detour=False, work_block=False, local_steps=False,
                          wood_scout=False):
        if self.probe.deferred("approach", point):
            return None
        home = stand_cell(snap)
        stand = self.station_stands.get(point) if work_block else None
        if stand is not None and home != stand and home in self.mine_exit.links:
            if action := await self.follow_mine_route(snap, stand):
                return replace(action, summary=label, purpose="workstation_approach")
        if local_steps and not wood_scout and math.dist(home, point) > WOOD_SEARCH_RADIUS:
            return None
        x, y, z = point
        surface_trip = (not (work_block or local_steps) and self.continuous_approach and detour
                        and 4 < eye_distance(snap, point) <= HORIZONTAL_RANGE
                        and dry_air(await self.probe.block(snap, (home[0], home[1] + 3, home[2]))))
        if surface_trip:
            y = home[1]
        if work_block:
            stands = interaction_stands(point, heights=(0, -1, 1))
        else:
            heights = (0, -1, -2, -3, 1) if local_steps else (0, -1, 1)
            stands = [(x + dx, y + dy, z + dz) for dy in heights for dx, dz in ((0, 0), *PLACEMENT_OFFSETS)]

        def dry_leaves(block):
            return (block.get("name") or "").endswith("_leaves") and not wet_block(block)

        async def interaction(state, terrain):
            sx, sy, sz = stand_position(state.point)
            eye = sx, sy + 1.62, sz
            target = tuple(n + .5 for n in point)
            if math.dist(eye, target) > 4.1:
                return False
            if local_steps and not log_in_reach((sx, sy, sz), point):
                return False
            crossings = tuple(ray_cells(eye, target))
            blocks = await terrain.read(crossings, dict(state.edits))
            return all(dry_air(block) or (local_steps and crossing[1] >= sy and dry_leaves(block))
                       for crossing, block in zip(crossings, blocks))

        if local_steps:
            # A partial route is useful only if it leads to a stand that can actually reach the log.
            terrain = Terrain(self.probe, snap)
            candidates = [stand for stand in stands if stand not in avoid
                          and self.probe.waypoint_available(snap, stand) and self.probe.inside(snap, stand, 1)
                          and log_in_reach(stand_position(stand), point)
                          and not unsafe_destination(snap, stand, probe=self.probe)]
            body = tuple((sx, sy + dy, sz) for sx, sy, sz in candidates for dy in (-1, 0, 1))
            blocks = await terrain.read(body, {})
            supported = []
            for index, stand in enumerate(candidates):
                floor, feet, head = blocks[3 * index:3 * index + 3]
                name = floor.get("name")
                if (solid_ground(name) and not name.endswith(("_log", "_wood")) and not wet_block(floor)
                        and all(walk_clearance(block) or dry_leaves(block) for block in (feet, head))):
                    supported.append(stand)
            visible = await asyncio.gather(*(interaction(SearchState(stand), terrain) for stand in supported))
            stands = [stand for stand, clear in zip(supported, visible) if clear]
            if not stands:
                self.probe.defer("approach", point)
                return None

        if work_block:
            terrain = Terrain(self.probe, snap)
            visible = await asyncio.gather(*(self.work_block_reachable(snap, point, origin=stand_position(stand),
                                                                       terrain=terrain) for stand in stands))
            stands = [stand for stand, clear in zip(stands, visible) if clear]

        span = 1
        if work_block or surface_trip or (local_steps and self.continuous_approach):
            span = HORIZONTAL_RANGE
        elif local_steps:
            span = RESOURCE_WALK_SPAN
        elif self.continuous_approach:
            span = min(RESOURCE_WALK_SPAN + 1, SPRINT_MAX_STEPS)
        descent = None
        if (not (local_steps or work_block) and point[1] <= home[1] - 2 and home not in self.passage_rooms):
            descent = await self.probe.canopy_descent(snap)

        partial = (wood_scout and not any(math.dist(home, stand) <= WOOD_SEARCH_RADIUS for stand in stands)
                   if local_steps else detour or not work_block)
        action = await self.resource_route(
            snap, point, stands, label, wood=local_steps, avoid=avoid, check=interaction if local_steps else None,
            walk_span=span, partial=partial, descent=descent,
            uphill=detour and not surface_trip and point[1] >= home[1] + 3)
        if action is None:
            self.probe.defer("approach", point)
            return None
        if (self.continuous_approach and not (work_block or local_steps or surface_trip)
                and action.name == "move_to" and not action.args.get("require_full_path")
                and not self.probe.deferred("control", action.evidence)):
            if args := await self.probe.sprint_args(snap, action.evidence):
                return replace(action, name="control", args=args, verify="sprint")
        return action

    async def approach_over_water(self, snap, point, *, accepts=None, retreat=False):
        if self.surface_landing and not retreat:
            if math.dist(snap.pos[::2], self.surface_landing[::2]) < 3:
                return None
            self.surface_landing = None
        home = stand_cell(snap)
        status = snap.status
        swimming = status.get("in_water")
        start = snap.pos
        tx, _, tz = stand_position(point)
        dx, dz = tx - start[0], tz - start[2]
        horizontal = math.hypot(dx, dz)
        key = home, point[::2], retreat
        if (home in self.passage_rooms or horizontal < 2
                or self.probe.deferred("surface_crossing", key)
                or not (swimming or status.get("on_ground"))
                or (not (swimming or retreat or self.food_search_failed)
                    and (status.get("health", 20) < 14 or status.get("food", 20) < 8))):
            return None
        terrain = Terrain(self.probe, snap)
        # Only look for a crossing if the route toward the goal reaches a water edge.
        nx, nz = dx / horizontal, dz / horizontal
        ahead = {cell((start[0] + step * nx, home[1], start[2] + step * nz))
                 for step in range(1, min(7, math.ceil(horizontal)) + 1)}
        levels = (home[1], home[1] - 1) if swimming else (home[1] - 1, home[1] - 2)
        for water_y in levels:
            edge = tuple((x, water_y, z) for x, _, z in ahead)
            if not any(block.get("name") in WATER - {"bubble_column"} for block in await terrain.read(edge, {})):
                continue
            shore = {(point[0] + ox, point[2] + oz) for ox, oz in ((0, 0), *PLACEMENT_OFFSETS)
                     if math.hypot(point[0] + ox + .5 - start[0], point[2] + oz + .5 - start[2]) <= SURFACE_RANGE}
            # Reach the first dry bank along the crossing, then keep walking to the target.
            for angle in (0, -.16, .16, -.32, .32):
                vx = nx * math.cos(angle) - nz * math.sin(angle)
                vz = nz * math.cos(angle) + nx * math.sin(angle)
                end = (start[0] + vx * min(horizontal, SURFACE_RANGE), water_y,
                       start[2] + vz * min(horizontal, SURFACE_RANGE))
                line = (*ray_cells((start[0], water_y, start[2]), end), cell(end))
                wet = False
                for (lx, _, lz), floor in zip(line, await terrain.read(line, {})):
                    if floor.get("name") in WATER - {"bubble_column"}:
                        wet = True
                    elif wet and standing_support(floor) and not wet_block(floor):
                        shore.add((lx, lz))
                        break
            landings = sorted(
                ((lx, water_y + rise, lz) for lx, lz in shore for rise in (1, 2)),
                key=lambda landing: (math.dist(start[::2], stand_position(landing)[::2]), landing),
            )
            if action := await self.plan_surface_crossing(snap, terrain, water_y, landings,
                                                         accepts=accepts, retreat=retreat):
                return action
        self.probe.defer("surface_crossing", key)
        return None

    async def find_nearby_shore(self, snap, *, radius=4, accepts=None, retreat=False):
        home = stand_cell(snap)
        key = home, retreat
        if home in self.passage_rooms or snap.status.get("in_lava") or self.probe.deferred("surface_shore", key):
            return None
        x, y, z = home
        recent = [stand for stand in reversed(self.probe.walked)
                  if math.dist(snap.pos[::2], stand_position(stand)[::2]) <= radius]
        nearby = sorted(
            ((x + dx, z + dz) for dx in range(-radius, radius + 1) for dz in range(-radius, radius + 1)
             if dx * dx + dz * dz <= radius * radius),
            key=lambda point: (math.dist(snap.pos[::2], (point[0] + .5, point[1] + .5)), point),
        )
        terrain = Terrain(self.probe, snap)
        for water_y in (y, y - 1):
            heights = water_y + 1, water_y + 2
            landings = dict.fromkeys(stand for stand in recent if stand[1] in heights)
            landings.update(dict.fromkeys((lx, ly, lz) for lx, lz in nearby for ly in heights))
            if action := await self.plan_surface_crossing(snap, terrain, water_y, landings,
                                                         accepts=accepts, retreat=retreat):
                return action
        self.probe.defer("surface_shore", key, 2)
        return None

    async def plan_surface_crossing(self, snap, terrain, water_y, landings, *, accepts=None, retreat=False):
        if not self.can_require_full_surface_path(snap):
            return None
        for landing in landings:
            if (not self.probe.waypoint_available(snap, landing) or not self.probe.inside(snap, landing, 1)
                    or self.probe.deferred("surface_move", landing)
                    or (accepts is not None and not accepts(landing))
                    or unsafe_destination(snap, landing, probe=self.probe)
                    or not await terrain.surface_stand(landing)):
                continue
            end = stand_position(landing)
            for drift in (SURFACE_WIDE_DRIFT, SURFACE_SWIM_DRIFT, SURFACE_NARROW_DRIFT):
                if await terrain.surface_lane(snap.pos, end, water_y, drift=drift) is True:
                    break
            else:
                continue
            swimming = snap.status.get("in_water") or snap.status.get("submerged")
            self.surface_crossing = SurfaceCrossing(None if swimming else stand_cell(snap), landing, water_y,
                                                   snap.pos, drift)
            action = await self.continue_surface_crossing(snap, retreat=retreat, terrain=terrain)
            if action or self.surface_crossing:
                return action
        return None

    async def continue_surface_crossing(self, snap, *, retreat=False, terrain=None):
        crossing = self.surface_crossing
        landing = crossing.landing
        if on_dry_shore(snap.status, landing):
            self.surface_crossing = None
            self.surface_landing = stand_position(landing)
            return None
        wet = snap.status.get("in_water") or snap.status.get("submerged")
        if not wet and stand_cell(snap)[::2] == landing[::2] and snap.status.get("on_ground") is False:
            return None
        if needs_air(snap.status, 12):
            return await self.recover_air(snap, emergency=retreat or bool(snap.status.get("submerged")))
        action = self.surface_action(snap, landing, retreat=retreat)
        if (not self.probe.deferred("surface_move", landing)
                and await self.surface_precheck(snap, action, terrain=terrain)):
            return action
        if not retreat and wet and crossing.source is not None and not self.probe.deferred("surface_move", crossing.source):
            self.surface_crossing = SurfaceCrossing(None, crossing.source, crossing.water_y, snap.pos, crossing.drift)
            action = self.surface_action(snap, crossing.source)
            if await self.surface_precheck(snap, action):
                return action
        self.surface_crossing = None
        return None

    async def recover_air(self, snap, *, emergency=False):
        if emergency and self.surface_crossing and not snap.status.get("submerged"):
            landing = self.surface_crossing.landing
            if (math.dist(snap.pos[::2], stand_position(landing)[::2]) <= 2
                    and not self.probe.deferred("surface_move", landing)):
                climb = self.surface_action(snap, landing, emergency=True)
                if await self.surface_precheck(snap, climb):
                    return climb
        args = {"stop_on": []} if emergency else {}
        return Action("control", {**args, "jump": True, "ms": 700}, "上浮换气", "surface_air", emergency=emergency)

    def note_navigation_failure(self, action, origin, reason):
        if (not action.route or action.route.get("kind") != "pathfinder"
                or action.args.get("require_full_path")
                or reason not in {"path_not_found", "stalled", "timeout"}):
            return
        target = tuple(action.route.get("target") or ())
        if target and target[1] > cell(origin)[1] + 1:
            self.climb_target = target
            self.climb_visited.clear()
            self.climb_retry_until = time.monotonic() + SURFACE_CLIMB_RETRY_SECONDS

    async def climb_surface(self, snap, inventory, bag, toward, *, stand_goal=False):
        if (not snap.status.get("on_ground") or snap.status.get("in_water")
                or snap.status.get("submerged") or snap.status.get("in_lava")):
            return None
        home = stand_cell(snap)
        x, y, z = home
        target_in_reach = toward[1] <= y if stand_goal else (
            toward[1] <= y + 1 or (math.dist(snap.pos, toward) < MINERAL_DIG_FOOT_RANGE
                                  and eye_distance(snap, toward) <= 4.1))
        if target_in_reach:
            self.climb_target = None
            self.climb_visited.clear()
            return None
        self.climb_visited.add(home)
        building = self.mining_passage is not None and self.mining_passage.origin == home
        known_stands = set()
        if home in self.passage_rooms:
            known_stands = (self.passage_rooms | set(self.probe.walked)) - self.climb_visited
            higher = [point for point in known_stands if point[1] > y]
            if higher and (action := await self.resource_route(snap, toward, higher, "沿已核对矿道上行", uphill=True)):
                return action

        terrain = Terrain(self.probe, snap, renewed=True)
        current_ceiling = (x, y + 2, z)
        ceiling = await terrain.block(current_ceiling, {})
        if ceiling.get("name") in STAIR_BLOCKS:
            action = await self.climb_cut(
                snap, inventory, bag, current_ceiling, ceiling["name"], "凿开上行所需的上方净空")
            if action:
                return action
        directions = sorted(
            CARDINAL,
            key=lambda direction: (
                direction != self.climb_heading,
                math.dist((x + direction[0], y + 1, z + direction[1]), toward),
                direction,
            ),
        )
        material = next((name for name in BRIDGE_BLOCKS if bag[name]), None)
        digs = []
        places = []
        for dx, dz in directions:
            landing = (x + dx, y + 1, z + dz)
            below = (x + dx, y, z + dz)
            head = (x + dx, y + 2, z + dz)
            if not self.probe.inside(snap, landing, 1):
                continue
            support, feet, top = await terrain.read((below, landing, head), {})
            support_name, feet_name, top_name = (
                support.get("name"), feet.get("name"), top.get("name"))
            if (wet_block(support) or wet_block(feet) or wet_block(top)
                    or support_name in HAZARDS or feet_name in HAZARDS or top_name in HAZARDS):
                continue
            feet_clear, top_clear = map(walk_clearance, (feet, top))
            if solid_ground(support_name) and support_name not in FALLING_BLOCKS and feet_clear and top_clear:
                if action := await self.climb_walk(snap, terrain, home, landing, "沿已核对台阶上行", building=building):
                    self.climb_heading = dx, dz
                    return action
                continue
            if feet_name in STAIR_BLOCKS and top_clear:
                digs.append((dx, dz, landing, feet_name, "挖开上行台阶"))
            if feet_clear and top_name in STAIR_BLOCKS:
                digs.append((dx, dz, head, top_name, "凿开台阶上方空间"))
            if feet_name in STAIR_BLOCKS and top_name in STAIR_BLOCKS:
                digs.append((dx, dz, head, top_name, "凿开两层陡壁的上层"))
            if (feet_clear and top_clear and support_name in AIR
                    and material and not self.probe.deferred("place", below)
                    and await self.probe.place_check(snap, below, any_support=True)):
                places.append((dx, dz, below))
        for dx, dz, point, block, description in digs:
            self.climb_heading = dx, dz
            if action := await self.climb_cut(snap, inventory, bag, point, block, description):
                return action
        for dx, dz in directions:
            landing = (x + dx, y, z + dz)
            if action := await self.climb_walk(snap, terrain, home, landing, "沿山沟寻找可上行岩壁", building=building):
                self.climb_heading = dx, dz
                return action
        if known_stands and (action := await self.resource_route(snap, toward, known_stands, "沿矿道另找上行出口")):
            return action
        if places:
            dx, dz, below = places[0]
            self.climb_heading = dx, dz
            return Action("place", {"item": material, "pos": list(below)},
                          "垫高上行落脚点", "scaffold", material, evidence=below)
        if material and not self.probe.deferred("place", home):
            floor = await self.probe.block(snap, (x, y - 1, z))
            feet = await self.probe.block(snap, home)
            head = await self.probe.block(snap, (x, y + 1, z))
            if pillar_site_safe(floor, feet, head):
                return Action("place", {"item": material, "pos": list(home)},
                              "原地起跳向上垫高", "pillar", material,
                              evidence=home, purpose="stair_clearance")
        if point := await self.probe.explore(snap, avoid=self.climb_visited):
            if action := await self.explore_action(snap, point, avoid=self.climb_visited):
                return replace(action, summary="沿山沟寻找可上行岩壁")
        self.blocked_reason = "附近没有可安全开凿或搭高的上行面"
        return None

    async def climb_walk(self, snap, terrain, home, landing, summary, *, building):
        if (landing in self.climb_visited or not self.probe.waypoint_available(snap, landing)
                or self.probe.edge_deferred(home, landing) or not self.probe.inside(snap, landing, 1)
                or unsafe_destination(snap, landing, probe=self.probe)
                or not self.passage_walk_allowed(home, landing, building=building, climbing=True)
                or not await terrain.dry_step(home, landing)):
            return None
        cost = STEP_COST if landing[1] > home[1] else WALK_COST
        edge = Edge(SearchState(landing), "walk", cost)
        route = Route((edge,), cost, "找到可交互站位", landing)
        return self.routed_action(move(landing, summary, purpose="climb_step"), home, edge, route, landing)

    async def climb_cut(self, snap, inventory, bag, point, block, description):
        if block in SOIL_DROPS:
            if self.probe.deferred("dig", point) or eye_distance(snap, point) > 4.1:
                return None
            return Action("dig", {"pos": list(point), "collect": True}, description, "dig",
                          SOIL_DROPS[block], block=block, evidence=point, purpose="stair_clearance")
        return await self.dry_cut(
            snap, inventory, bag, point, block, description, collect_stone=block in STONE,
            purpose="stair_clearance")

    def surface_action(self, snap, landing, *, emergency=False, retreat=False):
        distance = math.dist(snap.pos[::2], stand_position(landing)[::2])
        label = "沿已核对的水道移向干岸"
        if retreat:
            label = "沿已核对的水道撤向干岸"
        elif emergency:
            label = "缺氧时移向近岸"
        action = move(landing, label, emergency=emergency or retreat, purpose="retreat_surface" if retreat else "")
        crossing = self.surface_crossing
        args = {**action.args, "range": 0, "timeout": path_timeout(distance), "require_full_path": True,
                "path_corridor": {"start": list(crossing.start[::2]), "width": crossing.drift, "min_y": crossing.water_y}}
        if emergency:
            args.update(timeout=1200, stop_on=[])
        return replace(action, args=args, verify="surface_move")

    def can_require_full_surface_path(self, snap):
        if snap.status.get("move_to_require_full_path") is True and snap.status.get("move_to_path_corridor") is True:
            return True
        self.blocked_reason = "当前 API 不支持在已核验水道内确认完整的渡水路径"
        return False

    async def surface_precheck(self, snap, action, *, renewed=False, terrain=None):
        crossing = self.surface_crossing
        if (not crossing or tuple(action.evidence) != crossing.landing
                or not self.can_require_full_surface_path(snap)
                or stand_cell(snap) in self.passage_rooms or snap.status.get("in_lava")
                or (not action.emergency and low_oxygen(snap.status, 12))
                or unsafe_destination(snap, crossing.landing, probe=self.probe)):
            return False
        end = stand_position(crossing.landing)
        if not follows_surface(crossing.start, end, snap.pos, crossing.drift):
            return False
        if terrain is None or renewed:
            terrain = Terrain(self.probe, snap, renewed=renewed)
        return (await terrain.surface_stand(crossing.landing)
                and await terrain.surface_lane(snap.pos, end, crossing.water_y, drift=crossing.drift) is not None)

    async def explore_action(self, snap, point, *, avoid=(), dry_only=False):
        home = stand_cell(snap)
        label = "沿已确认路点探路"
        dx, dy, dz = (b - a for a, b in zip(home, point))
        distance = abs(dx) + abs(dz)
        if not distance:
            return None
        if home in self.passage_rooms or dy or (dx and dz):
            descent = point if dy < -1 and distance == 1 else None
            return await self.resource_route(snap, point, (point,), label, descent=descent, avoid=avoid,
                                             dry_only=dry_only)

        terrain = Terrain(self.probe, snap)
        if action := await self.direct_walk(snap, point, (point,), label, terrain=terrain, avoid=avoid,
                                            dry_only=dry_only):
            return action
        direction = dx // distance, dz // distance
        edges = []
        origin = home
        span = RESOURCE_WALK_SPAN if self.continuous_approach else distance
        for step in range(1, span + 1):
            landing = home[0] + direction[0] * step, home[1], home[2] + direction[1] * step
            if (landing in avoid or not self.probe.waypoint_available(snap, landing)
                    or self.probe.deferred("explore", landing)
                    or self.probe.edge_deferred(origin, landing)
                    or not self.probe.inside(snap, landing, 1)
                    or unsafe_destination(snap, landing, probe=self.probe)
                    or not await terrain.dry_step(origin, landing)):
                break
            edges.append(Edge(SearchState(landing), "walk", WALK_COST))
            origin = landing
        if not edges:
            return None
        route = Route(tuple(edges), len(edges), "沿已核对的方向探路", origin)
        return self.routed_action(move(origin, label), home, edges[0], route, origin)

    async def gather(self, snap, inventory, bag, item, *, pick_up=True, local_only=False, remaining=1):
        types, tier = GATHER[item]
        if types <= LOGS:
            return await self.gather_wood(snap, inventory, bag, item, types, pick_up=pick_up,
                                          local_only=local_only, remaining=remaining)
        home = stand_cell(snap)
        stone_stairs = item == "@stone" and self.enclosed_mining and self.probe.cube_batch
        finishing_stair = stone_stairs and self.stone_step and self.stone_step[0] == home
        if self.allow_pickup and pick_up and not local_only and not finishing_stair:
            if pickup := await self.pickup(snap, item):
                return pickup
        if not meets_pick_requirement(bag, tier):
            if local_only:
                return None
            return await self.need(snap, inventory, bag, PICK_GROUPS[tier - 1][0], 1, (item,))
        if item in MINERAL_TARGETS:
            return await self.gather_mineral(snap, inventory, bag, item, local_only=local_only)
        if stone_stairs and not local_only and snap.status.get("on_ground") and (
                await self.probe.floor_check(snap, home)).safe:
            if step := await self.descend(snap, inventory, bag, item=item):
                return step

        indexed_stone = item == "@stone" and self.probe.cube_batch
        if indexed_stone and (local_only or stone_stairs):
            hits = self.probe.mineral_hits(snap, types)
        elif indexed_stone:
            hits, _ = await self.probe.ore_candidates(snap, types)
        else:
            hits = await self.probe.visible(snap, types, extra={"mature": True} if item in {"wheat", "carrot"} else None,
                                            radius=16 if item == "@planks" else None)

        approaches = []
        for name, point in hits:
            if (self.probe.deferred("dig", point) or self.probe.deferred("approach", point)
                    or point == (home[0], home[1] - 1, home[2])):
                continue
            if eye_distance(snap, point) > 4.1:
                approaches.append(point)
                continue
            if not await self.passage_cut_allowed(snap, point, name):
                continue
            if (item == "@planks" or indexed_stone) and not await self.safe_ore_face(snap, point):
                if indexed_stone:
                    approaches.append(point)
                continue
            if self.controlled_collection and item == "@planks" and math.dist(snap.pos, point) > 4:
                continue
            expected = name if item == "@planks" else item
            return self.dig_action(point, name, expected, LABELS.get(item, "采集材料"),
                                   stationary=home in self.passage_rooms)
        if local_only:
            return None
        if (indexed_stone and (not stone_stairs
                              or (home not in self.passage_rooms and await self.probe.surface_step_open(snap)))
                and (shallow := await self.expose_stone(snap, inventory, bag))):
            return shallow
        if stone_stairs:
            avoid = self.blocked_mining_stands | set(tuple(self.probe.walked)[-4:])
            for point in approaches:
                if action := await self.direct_ore_approach(snap, point, avoid=avoid, partial=False):
                    return action
            self.mining_route_blocked = True
            self.blocked_reason = "附近没有通过检查的下行台阶或可就地开采的石料"
            return None
        if item != "@planks":
            for point in approaches:
                detour = item == "@stone"
                avoid = tuple(self.probe.walked)[-4:] if detour else ()
                if action := await self.move_toward(snap, point, "走近已观察到的资源", avoid=avoid,
                                                    detour=detour):
                    return action
        if item == "@planks" and hits:
            toward = next((point for _, point in hits if point != (home[0], home[1] - 1, home[2])
                           and not any(self.probe.deferred(kind, point)
                                       for kind in ("dig", "approach", "mining_target"))), None)
            return await self.tunnel(snap, inventory, bag, item, toward=toward)
        return None

    async def gather_mineral(self, snap, inventory, bag, item, *, local_only, preferred=(), explore=True, exclude=()):
        types, _ = MINERAL_TARGETS[item]
        preferred = set(preferred)
        lock = self.mining_targets.get(item) if not local_only else None
        if lock and lock[1] not in exclude and (not preferred or lock[1] in preferred):
            name, point = lock
            if (await self.probe.block(snap, point)).get("name") == name:
                exposed = () if self.mining_route and self.mining_route[3] == point else (point,)
                action, _ = await self.mine_candidates(snap, inventory, bag, item, [lock], exposed)
                if action:
                    return action
                self.probe.defer("mining_target", point, 5)
            self.mining_targets.pop(item)

        supplies = MINERAL_TARGETS["coal"][0] if (self.enclosed_mining and item in MINERAL_FUEL_RESERVE
                                                  and bag["coal"] < MINING_COAL_RESERVE) else set()
        scan_types = types | supplies
        if local_only and self.probe.cube_batch and item != "obsidian":
            hits = [hit for name in scan_types for hit in self.probe.recent_visible(snap, name)]
            exposed = ()
        elif self.probe.cube_batch:
            hits, exposed = await self.probe.ore_candidates(
                snap, scan_types, scout_types=types if self.enclosed_mining and explore and not local_only else ())
        else:
            hits = await self.probe.visible(snap, scan_types)
            exposed = {point for _, point in hits}
        names = {}
        companions = MINERAL_COMPANION_ITEMS.get(item, ())
        if companions and self.probe.cube_batch and not local_only:
            nearby = set().union(*(MINERAL_TARGETS[name][0] for name in companions))
            names.update((point, name) for name, point in self.probe.mineral_hits(snap, nearby))
        names.update((point, name) for name, point in hits)
        names = {point: name for point, name in names.items()
                 if point not in exclude and ore_target_allowed(name, point)}
        hits = sorted(((name, point) for point, name in names.items()),
                      key=lambda hit: (hit[0] not in types, bool(preferred) and hit[1] not in preferred,
                                       math.dist(snap.pos, hit[1]), hit[1]))
        if preferred and any(point in preferred for _, point in hits):
            hits = [(name, point) for name, point in hits if point in preferred]
        action, selected = await self.mine_candidates(snap, inventory, bag, item, hits, exposed, local_only=local_only)
        if action:
            if (not local_only and names.get(selected) in types
                    and (self.mining_supply or action.route or action.name in {"move_to", "place"})):
                self.mining_targets[item] = names[selected], selected
            return action
        if local_only:
            return None
        home = stand_cell(snap)
        if (explore and home not in self.passage_rooms and not any(name in types for name in names.values())
                and (snap.scope[2] == "nether" or item not in {"gold_nugget", "quartz", "ancient_debris"})):
            if action := await self.tunnel(snap, inventory, bag, item, toward=None):
                return action
        self.mining_route_blocked = True
        self.blocked_reason = self.blocked_reason or "没有可安全开采的矿面或可执行的接近路线"
        return None

    async def mine_candidates(self, snap, inventory, bag, item, hits, exposed, *, local_only=False, purpose=""):
        home = stand_cell(snap)
        confined = home in self.passage_rooms
        targets = []
        vein = []
        floors = []
        for block, point in hits:
            drop, tier = MINE_ORES[block]
            if (not ore_target_allowed(block, point)
                    or any(self.probe.deferred(kind, point) for kind in ("dig", "approach", "mining_target"))
                    or (self.enclosed_mining and self.mining_crowded(snap, point))):
                continue
            if return_cell_protected(self, point):
                if self.enclosed_mining and drop == item and self.mine_exit.is_floor(point):
                    floors.append((block, point, tier))
                continue
            if purpose == "vein_collection" and self.is_high_passage_roof(home, point):
                if action := await self.dry_cut(snap, inventory, bag, point, block,
                                                LABELS.get(drop, "采集矿物"), purpose=purpose):
                    return action, point
                continue
            if purpose == "vein_collection" and drop == item:
                vein.append((block, point, tier))
            if point == (home[0], home[1] - 1, home[2]):
                continue
            if drop == item:
                targets.append(point)
            elif (not follows_vein(drop, bag[drop])
                  or eye_distance(snap, point) > MINERAL_FACE_REACH[item]):
                continue
            if (eye_distance(snap, point) > 4.1
                    or (confined and not wood_dig_in_reach(snap.pos, point))
                    or math.dist(snap.pos, point) > MINERAL_DIG_FOOT_RANGE):
                continue
            mining_purpose = purpose if drop == item else "opportunistic_mining"
            if self.enclosed_mining:
                step = MiningPassage.for_ore(home, point, block=block)
                if step is None:
                    if action := await self.dry_cut(snap, inventory, bag, point, block,
                                                    LABELS.get(drop, "采集矿物"), purpose=mining_purpose):
                        return action, point
                    continue
                action = await self.continue_mining_passage(snap, inventory, bag, step=step, supply_target=point,
                                                            local_only=local_only or drop != item)
                if action:
                    if action.name == "dig" and action.item == drop:
                        return replace(action, purpose=mining_purpose), action.evidence
                    return action, point
                continue
            if (not await self.passage_cut_allowed(snap, point, block)
                    or not await self.safe_ore_face(snap, point)):
                continue
            if not meets_pick_requirement(bag, tier):
                continue
            action = self.dig_action(point, block, drop, LABELS.get(drop, "采集矿物"), stationary=confined,
                                      purpose=mining_purpose)
            return action, point

        if local_only:
            return None, None
        if vein:
            stands = self.passage_rooms | self.probe.visited_stands | set(self.probe.walked)
            for block, point, tier in vein:
                if meets_pick_requirement(bag, tier):
                    if action := await self.revisit_ore_face(snap, point, block, stands):
                        return action, point
        if not targets:
            return await self.plan_mine_floor(snap, inventory, bag, floors)
        if not confined:
            avoid = tuple(self.probe.walked)[-4:]
            materials = sum(bag[block] for block in BRIDGE_BLOCKS) if self.enclosed_mining else None
            for point in targets:
                if (point in exposed
                        and (action := await self.direct_ore_approach(
                            snap, point, avoid=avoid, materials=materials))):
                    return action, point
            for point in targets:
                if point in exposed and wood_dig_in_reach(snap.pos, point):
                    if (await self.safe_ore_face(snap, point, exposed=False)
                            and (obstacle := await self.mining_obstruction(snap, point))):
                        blocked, block = obstacle
                        name = block.get("name")
                        if name in STAIR_ROCK and blocked[1] >= home[1] and wood_dig_in_reach(snap.pos, blocked):
                            if action := await self.dry_cut(snap, inventory, bag, blocked, name, "清理矿面前的石块"):
                                return action, point
                if self.enclosed_mining and (action := await self.seal_ore_liquid(snap, bag, point)):
                    return action, point
        if not self.enclosed_mining or (not self.probe.cube_batch and not confined):
            return None, None
        if not self.food_search_failed and self.low_mining_vitals(snap.status):
            self.blocked_reason = "体力不足，无法开矿道"
            return None, None
        if not confined and not purpose and (preparation := await self.prepare_mining_wood(snap, inventory, bag)):
            return preparation, None
        if action := await self.plan_mining_approach(snap, inventory, bag, targets):
            if self.mining_supply:
                return action, self.mining_supply.target
            return action, tuple(action.route["target"]) if action.route else None
        return await self.plan_mine_floor(snap, inventory, bag, floors)

    async def gather_wood(self, snap, inventory, bag, item, types, *, pick_up, local_only, remaining):
        home = stand_cell(snap)
        controlled = self.controlled_collection
        if self.allow_pickup and pick_up and not local_only:
            if action := await self.pickup(snap, item):
                return action
        if controlled and not local_only:
            if action := await self.wood_descent(snap, home):
                return action

        radius = WOOD_SEARCH_RADIUS if controlled else LONG_WOOD_WALK_RANGE
        hits = await self.probe.visible(snap, types, radius=radius)
        if not hits and not controlled and not local_only:
            hits = await self.probe.scout(snap, types)
        grounded = (snap.status.get("on_ground") is not False and not snap.status.get("in_water")
                    and not snap.status.get("submerged"))
        stationary = home in self.passage_rooms
        approaches = []
        for name, point in hits:
            if (point == (home[0], home[1] - 1, home[2]) or self.probe.deferred("dig", point)
                    or self.probe.deferred("approach", point)):
                continue
            if not grounded or not log_in_reach(snap.pos, point):
                approaches.append(point)
                continue
            if not await self.passage_cut_allowed(snap, point, name):
                continue
            if controlled and (obstacle := await self.mining_obstruction(snap, point)):
                if action := self.clear_leaf(snap, *obstacle):
                    return action
                approaches.append(point)
                continue
            if controlled and not local_only and remaining >= BULK_WOOD_MINIMUM and snap.status.get("on_ground"):
                if action := await self.prepare_wood_axe(snap, inventory, bag):
                    return action
            return self.dig_action(point, name, name, LABELS["@log"], stationary=stationary)

        if local_only:
            return None
        avoid = tuple(self.probe.walked)[-4:]
        for point in approaches:
            if action := await self.move_toward(snap, point, "走近已观察到的资源", avoid=avoid,
                                               detour=True, local_steps=controlled):
                return action
        if controlled and not stationary:
            if action := await self.approach_scouted_wood(snap, types, hits):
                return action
        higher = [point for _, point in hits if point[1] >= home[1] + 3]
        if higher:
            self.climb_target = min(higher, key=lambda point: (math.dist(snap.pos, point), point))
            self.climb_visited.clear()
            self.climb_retry_until = time.monotonic() + SURFACE_CLIMB_RETRY_SECONDS
        return None

    async def approach_scouted_wood(self, snap, types, nearby):
        seen = {point[::2] for _, point in nearby}
        avoid = tuple(self.probe.walked)[-4:]

        async def approach(point):
            seen.add(point[::2])
            return await self.move_toward(snap, point, "向已观察到的原木探路", avoid=avoid,
                                          detour=True, local_steps=True, wood_scout=True)

        if self.wood_scout_target:
            name, point = self.wood_scout_target
            if (name in types and point[::2] not in seen and not self.probe.deferred("approach", point)
                    and (await self.probe.block(snap, point)).get("name") == name):
                if action := await approach(point):
                    return action
            self.wood_scout_target = None

        for name, point in await self.probe.scout(snap, types, limit=48):
            if point[::2] in seen or self.probe.deferred("approach", point):
                continue
            if action := await approach(point):
                self.wood_scout_target = name, point
                return action
        return None

    async def change_mining_stand(self, snap):
        if not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        home = stand_cell(snap)
        self.blocked_mining_stands.add(home)
        if home in self.passage_rooms:
            stands = self.passage_rooms | set(self.probe.walked)
            avoid = {stand for stand in stands if self.mine_retreat_blocked(stand)}
            return await self.resource_route(snap, None, stands, "沿已核对通道换位置找矿", avoid=avoid)
        if point := await self.probe.explore(snap, avoid=self.blocked_mining_stands):
            return await self.explore_action(snap, point, avoid=self.blocked_mining_stands)
        return None

    async def explore_from_known_stand(self, snap, *, avoid):
        recent = [point for point in reversed(self.probe.walked)
                  if point not in avoid and self.probe.waypoint_available(snap, point)]
        for point in recent[:2]:
            if action := await self.resource_route(
                    snap, point, (point,), "返回已走过的安全站位重新探路", avoid=avoid, dry_only=True):
                return action
        return None

    async def expose_stone(self, snap, inventory, bag):
        if (not snap.status.get("on_ground") or snap.status.get("in_water")
                or (not self.food_search_failed and snap.status.get("health", 20) < MIN_TUNNEL_HEALTH)):
            return None
        home = stand_cell(snap)
        if not (await self.probe.floor_check(snap, home)).safe:
            return None
        for _, (x, y, z) in self.probe.mineral_hits(snap, STONE)[:8]:
            if not home[1] - 4 <= y <= home[1]:
                continue
            faces = [(x, h, z) for h in range(max(home[1], y + 1), y, -1)]
            faces.extend((x + dx, y, z + dz) for dx, dz in CARDINAL)
            for point in sorted(faces, key=lambda face: eye_distance(snap, face)):
                if (point == (home[0], home[1] - 1, home[2]) or eye_distance(snap, point) > 4.1
                        or unsafe_destination(snap, point, probe=self.probe)):
                    continue
                block = (await self.probe.block(snap, point)).get("name")
                if block in STAIR_EARTH and await self.probe.clear_mining_face(snap, point):
                    if action := await self.dry_cut(snap, inventory, bag, point, block, "清开覆盖浅层石料的泥土"):
                        return action
        return None

    async def direct_ore_approach(self, snap, point, *, avoid=(), partial=True, materials=None):
        if (stand_cell(snap) in self.passage_rooms
                or math.dist(snap.pos, stand_position(point)) > ORE_APPROACH_RADIUS):
            return None
        x, y, z = point
        stands = [(x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, -1, 1)]
        stands.sort(key=lambda stand: math.dist(snap.pos, stand_position(stand)))
        eligible = [stand for stand in stands
                    if stand not in avoid and self.probe.waypoint_available(snap, stand)
                    and not unsafe_destination(snap, stand, probe=self.probe)]
        terrain = Terrain(self.probe, snap)

        async def can_mine_from(stand):
            if not await self.safe_ore_face(snap, point, origin=stand_position(stand)):
                return False
            if materials is None:
                return True
            step = MiningPassage.for_ore(stand, point)
            work = await self.passage_work(snap, step, terrain=terrain)
            return work is not None and len(work[0]) <= materials

        safe_faces = await asyncio.gather(*(can_mine_from(stand) for stand in eligible))
        goals = [stand for stand, safe in zip(eligible, safe_faces) if safe]
        action = await self.resource_route(snap, point, goals, "直接前往可采矿面", avoid=avoid,
                                           partial=partial, walk_span=HORIZONTAL_RANGE)
        return replace(action, purpose="mine_approach") if action else None

    def mining_crowded(self, snap, point):
        return crowded_mining_area(snap, point, screened=self.probe.isolated_mobs(snap, point, work=True))

    async def revisit_ore_face(self, snap, point, block, stands):
        goals = []
        for stand in stands:
            origin = stand_position(stand)
            if (math.dist(origin, point) > MINERAL_DIG_FOOT_RANGE
                    or not self.probe.waypoint_available(snap, stand)
                    or unsafe_destination(snap, stand, probe=self.probe)):
                continue
            projected = replace(snap, status={**snap.status, "pos": origin})
            if (eye_distance(projected, point) <= 4.1
                    and await self.passage_cut_allowed(projected, point, block)
                    and await self.safe_ore_face(projected, point)):
                goals.append(stand)
        return await self.resource_route(snap, point, goals, "沿已走过的矿道换站继续采矿")

    async def mine_floor_site(self, snap, point, material, *, ore=None, returning=False, renewed=False):
        home = stand_cell(snap)
        stands = self.mine_exit.repair_stands(point) if not returning else self.mine_exit.links.get(
            self.mine_exit.supported_stand(point), ())
        if (home not in stands or not self.mine_exit.is_floor(point) or material not in BRIDGE_BLOCKS
                or not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged")
                or not self.probe.inside(snap, point, 1) or unsafe_destination(snap, home, probe=self.probe)
                or math.dist(snap.pos, point) > 3.5 or eye_distance(snap, point) > 4.1):
            return False
        terrain = Terrain(self.probe, snap, renewed=renewed)
        block = await terrain.block(point, {})
        if ore:
            if (ore not in MINE_ORES or block.get("name") != ore or block.get("diggable") is False
                    or not await self.safe_ore_face(snap, point, exposed=False, renewed=renewed)):
                return False
        elif not dry_air(block) or block.get("name") not in AIR:
            return False
        x, y, z = snap.pos
        eye = x, y + 1.62, z
        center = tuple(axis + 0.5 for axis in point)
        return (all(map(dry_air, await terrain.read(tuple(ray_cells(eye, center)), {})))
                and await terrain.anchor(point, {}, solid_wall)
                and await self.mine_exit.floor_walkable(terrain, point, home, material=material))

    async def plan_mine_floor(self, snap, inventory, bag, floors):
        home = stand_cell(snap)
        material = next((name for name in BRIDGE_BLOCKS if bag[name]), None)
        for block, point, tier in floors:
            if not meets_pick_requirement(bag, tier):
                continue
            if self.probe.deferred("place", point):
                continue
            stands = self.mine_exit.repair_stands(point)
            for stand in sorted(stands, key=lambda p: (p != home, math.dist(home, p), p)):
                projected = snap if stand == home else replace(snap, status={**snap.status, "pos": stand_position(stand)})
                if not await self.mine_floor_site(projected, point, material or BRIDGE_BLOCKS[0], ore=block):
                    continue
                if stand != home:
                    if action := await self.follow_mine_route(snap, stand):
                        return replace(action, summary="沿已核对的矿道前往更换底板的站位"), point
                    continue
                if not material:
                    if action := await self.replenish_passage_materials(snap, inventory, bag, 1, target=point):
                        return action, point
                    break
                return self.dig_action(point, block, MINE_ORES[block][0], "采矿并更换退路底板",
                                       stationary=True, purpose=MINE_FLOOR_REPLACEMENT), point
        return None, None

    async def restore_mine_floor(self, snap, bag):
        point, stand = self.mine_exit.floor_repair
        terrain = Terrain(self.probe, snap, renewed=True)
        if await self.mine_exit.floor_walkable(terrain, point, stand):
            self.mine_exit.floor_repair = None
            self.excavated_cells.pop(point, None)
            return None
        home = stand_cell(snap)
        material = next((name for name in BRIDGE_BLOCKS if bag[name]), None)
        if material and not self.probe.deferred("place", point) and await self.mine_floor_site(
                snap, point, material, renewed=True):
            return Action("place", {"item": material, "pos": list(point)}, "回填刚开采的退路底板", "place",
                          material, evidence=point, purpose=MINE_FLOOR_REPLACEMENT)
        if home != stand:
            return await self.follow_mine_route(snap, stand)
        return None

    async def safe_ore_face(self, snap, point, *, exposed=True, renewed=False, origin=None):
        x, y, z = point
        home = cell(snap.pos if origin is None else origin)
        if (point == (home[0], home[1] - 1, home[2]) or not snap.status.get("on_ground")
                or snap.status.get("in_water") or snap.status.get("submerged")
                or (self.enclosed_mining and self.mining_crowded(snap, point))
                or not self.probe.inside(snap, point, 1)
                or not (await self.probe.floor_check(snap, home, renewed=renewed)).safe):
            return False
        neighbors = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y - 1, z), (x, y + 1, z)]
        faces = await asyncio.gather(*(self.probe.block(snap, neighbor, renewed=renewed) for neighbor in neighbors))
        names = [block.get("name") for block in faces]
        if (any(not name or name in HAZARDS or wet_block(block) for name, block in zip(names, faces))
                or names[-1] in {"sand", "red_sand", "gravel"}):
            return False
        if not exposed:
            return True
        return any(name in PASSABLE for name in names) and (
            not self.probe.cube_batch or await self.probe.clear_mining_face(snap, point, origin=origin))

    def has_vein_work(self, snap):
        return bool(self.mine_exit.floor_repair or self.vein_frontier or self.pending_veins
                    or (self.passage_ore_sites and self.passage_ore_sites.get(stand_cell(snap))))

    def queue_vein(self, item, points):
        if not self.vein_frontier:
            self.vein_item = item
            self.vein_frontier.update(self.pending_veins.pop(item, ()))
        if self.vein_item == item:
            self.vein_frontier.update(points)
        else:
            self.pending_veins.setdefault(item, set()).update(points)

    async def queue_passage_ores(self, snap, bag):
        if not self.passage_ore_sites:
            return
        x, y, z = home = stand_cell(snap)
        points = sorted(self.passage_ore_sites.pop(home, ()),
                        key=lambda point: (eye_distance(snap, point), point))
        if not points:
            return
        blocks = await asyncio.gather(*(self.probe.block(snap, point) for point in points))
        for point, block in zip(points, blocks):
            mineral = MINE_ORES.get(block.get("name"))
            if (not mineral or (mineral[0], point) in self.abandoned_vein_points
                    or not follows_vein(mineral[0], bag[mineral[0]])):
                continue
            if point == (x, y - 1, z) and (not stock(bag, "@bridge_blocks") or not self.mine_exit.repair_stands(point)):
                continue
            self.queue_vein(mineral[0], (point,))

    def record_mined_drop(self, action, before_count):
        point = tuple(action.evidence)
        if action.item:
            entry = action.item, point, before_count, time.monotonic()
            if action.block in MINE_ORES:
                self.mined_drops.append(entry)
            else:
                self.mined_drop = entry
        mineral = MINE_ORES.get(action.block)
        if not mineral:
            return
        item, _ = mineral
        self.blocked_mining_stands.clear()
        if self.mining_targets.get(item) == (action.block, point):
            self.mining_targets.pop(item)
        self.vein_frontier.discard(point)
        if self.controlled_collection and follows_vein(item, before_count + action.amount):
            self.queue_vein(item, vein_neighbors(point))

    async def recover_mined_drops(self, snap, bag):
        now = time.monotonic()
        singular = self.mined_drop
        entries = [*self.mined_drops, *([singular] if singular and singular not in self.mined_drops else [])]
        groups = {}
        for entry in entries:
            groups.setdefault(entry[0], []).append(entry)
        for item, entries in groups.items():
            entries.sort(key=lambda entry: entry[3])
            collected = max(0, stock(bag, item) - entries[0][2])
            while collected and entries:
                entries.pop(0)
                collected -= 1
        pending = [
            entry for entries in groups.values() for entry in entries
            if now - entry[3] < MINED_DROP_RECOVERY_SECONDS
        ]
        self.mined_drops = [entry for entry in pending if entry in self.mined_drops]
        self.mined_drop = singular if singular in pending else None
        self.mined_drops.sort(key=lambda entry: entry[3])
        pending.sort(key=lambda entry: entry[3])
        for item, point, before, _ in pending:
            if action := await self.pickup(snap, item, near=point):
                return action, False
        return None, any(now - entry[3] < MINED_DROP_SETTLE_SECONDS for entry in pending)

    async def finish_vein(self, snap, inventory, bag):
        points = sorted(self.vein_frontier, key=lambda point: (eye_distance(snap, point), point))
        blocks = await asyncio.gather(*(self.probe.block(snap, point) for point in points))
        names = MINERAL_TARGETS[self.vein_item][0]
        hits = [(block["name"], point) for point, block in zip(points, blocks) if block.get("name") in names]
        self.vein_frontier.difference_update(point for point, block in zip(points, blocks)
                                             if block.get("name") and block["name"] not in names)
        action, _ = await self.mine_candidates(snap, inventory, bag, self.vein_item, hits,
                                               {point for _, point in hits}, purpose="vein_collection")
        return action

    async def wood_descent(self, snap, home):
        if not snap.status.get("on_ground") or snap.status.get("in_water"):
            return None
        x, y, z = home
        support = await self.probe.block(snap, (x, y - 1, z))
        if not (support.get("name") or "").endswith(("_log", "_leaves")):
            return None
        if (lower := await self.probe.canopy_descent(snap, max_drop=4)) and not unsafe_destination(snap, lower):
            return move(lower, "沿核对过的落脚格离开树冠")
        if blocked := await self.probe.canopy_descent(snap, obstruction=True, max_drop=4):
            point, _ = blocked
            if clear := self.clear_leaf(snap, point, await self.probe.block(snap, point)):
                return clear
        if self.probe.deferred("wood_ground", home):
            return None
        try:
            hits = await self.probe.visible(snap, STAIR_EARTH, radius=8, extra={"limit": 24})
        except GameError:
            hits = ()
        ground = ((gx, gy + 1, gz) for _, (gx, gy, gz) in hits if gy + 1 < y)
        safe = (point for point in ground if not unsafe_destination(snap, point))
        if stand := await self.probe.dry_destination(snap, safe):
            return move(stand, "寻路到树冠下方的干燥地面")
        self.probe.defer("wood_ground", home, 8)
        return None

    async def mining_obstruction(self, snap, target):
        x, y, z = snap.pos
        crossed = list(ray_cells((x, y + 1.62, z), tuple(axis + 0.5 for axis in target)))
        blocks = await asyncio.gather(*(self.probe.block(snap, point) for point in crossed))
        return next(((point, block) for point, block in zip(crossed, blocks)
                     if block.get("name") not in PASSABLE or wet_block(block)), None)

    def clear_leaf(self, snap, point, block):
        name = block.get("name") or ""
        if (name.endswith("_leaves") and point[1] >= stand_cell(snap)[1]
                and snap.status.get("on_ground") and not snap.status.get("in_water")
                and not wet_block(block) and self.probe.inside(snap, point, 1)
                and eye_distance(snap, point) <= 4.1 and wood_dig_in_reach(snap.pos, point)
                and not self.probe.deferred("dig", point)):
            return Action("dig", {"pos": list(point), "collect": False},
                          "清理挡路的树叶", "dig", block=name, evidence=point)
        return None

    @staticmethod
    def approach_drop(stand, dropped, name, drop_entity, *, arriving=True):
        action = move(stand, f"从确认安全的站位拾取 {name}")
        if not arriving:
            return action
        if stand[::2] != cell(dropped)[::2]:
            return replace(action, item=name, verify="gain", drop_entity=drop_entity)
        x, y, z = stand
        # 在已核对的格子内部对准物品，避免把 Bot 引到方块边缘。
        args = {**action.args, "x": x + min(0.75, max(0.25, dropped[0] - x)),
                "z": z + min(0.75, max(0.25, dropped[2] - z)), "range": 0.15}
        return replace(action, args=args, item=name, verify="gain", drop_entity=drop_entity)

    async def pickup(self, snap, item, *, near=None):
        try:
            drops = await self.probe.dropped_items(snap)
        except GameError:
            return None
        observation = self.probe.drop_observation
        if self.drop_search[0] is not observation:
            self.drop_search = observation, set()
        missed = self.drop_search[1]
        for drop in collectible_drops(drops):
            name, pos = drop.name, drop.pos
            if drop.key in missed:
                continue
            wanted = bool(stock({name: 1}, item))
            wood = name in LOGS and (near is not None or self.controlled_collection)
            if near is not None:
                origin = stand_position(near)
                offset = math.dist(pos[::2], origin[::2]) if wood else math.dist(pos, origin)
                if not wanted or offset > 2.5:
                    continue
            companions = MINERAL_COMPANION_ITEMS.get(item, ())
            along_route = (self.controlled_collection and name in companions
                           and math.dist(pos, snap.pos) <= 2.5)
            if not wanted and not along_route:
                continue
            action = await self.pickup_route(snap, pos, f"从确认安全的站位拾取 {name}",
                                             item=name, wood=wood, drop_entity=drop.entity)
            if action:
                return action
            if wood:
                missed.add(drop.key)
        return None

    async def safe_pickup_stand(self, snap, dropped):
        action = await self.pickup_route(snap, dropped, "靠近掉落物")
        return tuple(action.evidence) if action else None

    async def pickup_route(self, snap, dropped, label, *, item="", wood=False, drop_entity=None):
        if not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        home = stand_cell(snap)
        x, y, z = point = cell(dropped)
        distance = math.dist(home, point) if wood else math.dist(snap.pos, dropped)
        if distance > (WOOD_SEARCH_RADIUS if wood else 3.5):
            return None
        key = drop_entity if drop_entity is not None else (item, point)
        if item and (self.probe.deferred("pickup", key)
                     or (drop_entity is not None and self.probe.deferred("move_to", drop_entity))):
            return None
        if (item and home[::2] == point[::2] and 0 <= dropped[1] - home[1] <= 1.5
                and not unsafe_destination(snap, home, probe=self.probe)
                and (await self.probe.floor_check(snap, home)).safe):
            return self.approach_drop(home, dropped, item, drop_entity)
        choices = [(x + dx, y, z + dz) for dx, dz in ((0, 0), *CARDINAL)
                   if math.dist((x + dx + .5, z + dz + .5), dropped[::2]) <= 1.15]
        pickup = (dropped, item, drop_entity) if item else None
        # A fresh local plan must not take the immediately reversed edge from
        # the last partial route; otherwise two adjacent stands can ping-pong.
        recent = tuple(self.probe.walked)[-4:]
        action = await self.resource_route(
            snap, point, choices, label, wood=wood, walk_span=2, pickup=pickup, avoid=recent)
        if action or not item or dropped[1] - y > 0.5:
            return action
        below = [(a, b - 1, c) for a, b, c in choices]
        return await self.resource_route(
            snap, point, below, label, wood=wood, walk_span=2, pickup=pickup, avoid=recent)

    async def prepare_wood_axe(self, snap, inventory, bag):
        if any(bag[name] for name in WOOD_AXES) or snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        axe = "stone_axe" if stock(bag, "@stone") >= RECIPES["stone_axe"][1]["@stone"] else "wooden_axe"
        bench = "crafting_table"
        station = await self.station(snap, inventory, bag, bench, nearby_only=True)
        if station is None and (bag[bench] or self.station_reserved(bench)):
            return None
        materials = Counter(RECIPES[axe][1])
        if bag["stick"] < materials.pop("stick"):
            materials.update(RECIPES["stick"][1])
        if station is None:
            materials.update(RECIPES[bench][1])
        if stock(bag, "@planks") + 4 * stock(bag, "@log") < materials["@planks"]:
            return None
        action = station
        if not isinstance(station, Action):
            action = await self.need(snap, inventory, bag, axe if station else bench, 1, workbench=station)
        if action and not self.probe.deferred(action.name, action_key(action)):
            return action
        return None

    async def prepare_mining_wood(self, snap, inventory, bag):
        if self.mining_wood_checked or not self.enclosed_mining or not snap.status.get("on_ground"):
            return None
        logs = stock(bag, "@log")
        if logs < MINING_LOG_RESERVE:
            x, y, z = stand_cell(snap)
            overhead = (await self.probe.block(snap, (x, y + 2, z))).get("name") or ""
            if overhead in PASSABLE or overhead.endswith(("_leaves", "_log")):
                action = await self.need(snap, inventory, bag, "@log", MINING_LOG_RESERVE)
                if action:
                    return replace(action, summary=f"下矿前备木料（{logs}/{MINING_LOG_RESERVE} 个原木），{action.summary}")
        self.mining_wood_checked = True
        return None

    async def tunnel(self, snap, inventory, bag, item, *, toward=None):
        status = snap.status
        if status.get("in_water") or (not self.food_search_failed and self.low_mining_vitals(status, default=0)):
            if self.enclosed_mining:
                self.mining_route_blocked = True
                self.blocked_reason = "体力不足或脚下有水，无法开矿道"
            return None
        home = stand_cell(snap)
        if item != "@planks":
            if preparation := await self.prepare_mining_wood(snap, inventory, bag):
                return preparation
        if toward and self.enclosed_mining and (await self.probe.block(snap, toward)).get("name") in MINE_ORES:
            if action := await self.plan_mining_approach(snap, inventory, bag, (toward,)):
                return action
            self.mining_route_blocked = True
            self.blocked_reason = self.blocked_reason or "已找到矿石，暂时没有可确认的施工路线"
            self.probe.defer("mining_target", toward, 5)
            return None
        # 只在已到达的相应高度扩展短巷。安全的地表探索负责寻找下行入口。
        level = MINERAL_SEARCH_LEVEL.get(item, 14)
        if ((toward is None and home[1] > level + 8)
                or (toward and home[1] - toward[1] > 2)):
            action = await self.descend(snap, inventory, bag, item=item, toward=toward)
            if not action and toward:
                self.probe.defer("mining_target", toward)
            return action
        if toward is None and home[1] < level - 8:
            self.mining_route_blocked = self.enclosed_mining
            return None
        if not bag["torch"] and item != "@planks":
            material = "torch" if stock(bag, "@coal") else "charcoal"
            keep_log = (self.enclosed_mining and material == "charcoal" and not bag["crafting_table"]
                        and stock(bag, "@log") <= 1 and stock(bag, "@planks") < 4)
            light = None if keep_log else await self.need(snap, inventory, bag, material, 1, (item,))
            if light or not self.enclosed_mining:
                return light
            if home[1] > level and (toward is None or home[1] - toward[1] > 2):
                return await self.descend(snap, inventory, bag, item=item, toward=toward)
        base = self.tunnel_anchor or home
        self.tunnel_anchor = base
        distance = math.dist(home, base)
        if distance >= 14:
            if not self.enclosed_mining:
                return await self.move_toward(snap, base, "返回已知矿道入口")
            self.tunnel_anchor = home
            distance = 0
        if bag["torch"] and not self.probe.has_mining_light(snap):
            nearby = [(home[0] + dx, home[1], home[2] + dz)
                      for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))]
            ground = [await self.probe.floor_check(snap, point) for point in nearby]
            if not self.probe.has_mining_light(snap):
                for node in ground:
                    if node.safe and node.cells[1] in AIR and not self.probe.deferred("place", node.target):
                        return Action("place", {"item": "torch", "pos": list(node.target)},
                                      "照亮短巷退路", "place", "torch", evidence=node.target)
        if int(distance) % 5 == 0 and distance >= 5:
            directions = ((0, 1), (0, -1), (1, 0))
        else:
            directions = ((1, 0), (0, 1), (0, -1))
        if toward:
            closer = [(math.dist((home[0] + dx, home[1], home[2] + dz), toward), (dx, dz))
                      for dx, dz in CARDINAL]
            distance_to_ore = math.dist(home, toward)
            directions = [offset for distance, offset in sorted(closer) if distance < distance_to_ore]
        recent = tuple(self.probe.walked)[-4:]
        for dx, dz in directions:
            support = (home[0] + dx, home[1] - 1, home[2] + dz)
            here = (support[0], home[1], support[2])
            if self.enclosed_mining and (here in recent or self.mining_crowded(snap, here)
                                         or not await self.probe.enclosed_mining_step(snap, here)):
                continue
            floor = await self.probe.block(snap, support)
            if floor.get("name") not in FLOORS or not self.probe.inside(snap, support, 3):
                continue
            for dy in (1, 0):
                point = (support[0], home[1] + dy, support[2])
                block = await self.probe.block(snap, point)
                name = block.get("name")
                if (name in FLOORS - {"bedrock", "sand", "gravel", "red_sand"}
                        and not self.probe.deferred("dig", point)):
                    if name in MINE_ORES:
                        action = await self.dry_cut(snap, inventory, bag, point, name, "开凿短支巷")
                        if action:
                            return action
                        break
                    above = await self.probe.block(snap, (point[0], point[1] + 1, point[2]))
                    if above.get("name") in {"sand", "gravel", "red_sand"}:
                        break
                    if not meets_pick_requirement(bag, 1):
                        return None
                    return self.dig_action(point, name, "", "开凿短支巷")
            if (await self.probe.floor_check(snap, here)).safe and not self.probe.deferred("move_to", here):
                return move(here, "沿已验明的巷道前进", purpose="mine_approach")
        if toward and (bridge := await self.build_mining_passage(snap, inventory, bag, toward, cut_supported=False)):
            return bridge
        if self.enclosed_mining:
            self.mining_route_blocked = True
            self.blocked_reason = self.blocked_reason or "短支巷前方有洞穴开口或支撑不明"
            if toward:
                self.probe.defer("mining_target", toward)
        return None

    def passage_cell_protected(self, point, *, excavated=True):
        x, y, z = point
        below = (x, y - 1, z)
        return (return_cell_protected(self, point) or point in self.passage_air
                or (excavated and point in self.excavated_cells)
                or self.excavated_cells.get(point) in {"passage_clearance", "stair_clearance"}
                or point in self.probe.visited_stands or below in self.probe.visited_stands
                or point in self.probe.walked or below in self.probe.walked)

    async def mining_seal_allowed(self, snap, point, *, renewed=False):
        home = stand_cell(snap)
        x, _, z = point
        if (not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged")
                or snap.status.get("in_lava")
                or (x, z) == (home[0], home[2]) or self.passage_cell_protected(point)
                or not self.probe.inside(snap, point, 1)
                or not wood_dig_in_reach(snap.pos, point) or eye_distance(snap, point) > 4.1
                or not (await self.probe.floor_check(snap, home, renewed=renewed)).safe):
            return False
        target = await self.probe.block(snap, point, renewed=renewed)
        return (target.get("name") in ORE_SEAL_LIQUIDS
                and await self.probe.placement_anchor(snap, point, renewed=renewed))

    async def passage_work(self, snap, step, *, renewed=False, terrain=None, state=None, allow_placements=True):
        """Read the complete next slice before changing or entering it."""
        home, stand = step.origin, step.landing
        x, y, z = stand
        dx, dz = x - home[0], z - home[2]
        if (abs(dx) + abs(dz) != 1 or abs(y - home[1]) > 1 or unsafe_destination(snap, stand, probe=self.probe)
                or not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged")
                or snap.status.get("in_lava")):
            return None
        edits = dict(state.edits) if state else {}
        if terrain is None and (home != stand_cell(snap)
                                or not (await self.probe.floor_check(snap, home, renewed=renewed)).safe):
            return None
        tunnel = terrain or Terrain(self.probe, snap, renewed=renewed)
        if step.build_shell:
            if not await tunnel.sheltered_work_stand(home, edits):
                return None
            # A dry, sheltered section may already have a low work opening.
            # Keep it open when returning through the same section to collect drops.
            if (await tunnel.dry_step(home, stand, edits)
                    and await tunnel.sheltered_work_stand(stand, edits)):
                if terrain is not None:
                    return (), (), frozenset()
                return step, "move_to", stand, "", 0

        async def read(point):
            if terrain is not None:
                return await terrain.block(point, edits)
            return await self.probe.block(snap, point, renewed=renewed)

        body, floor, sides, roofs, cap = step.layout()
        shell = [floor, *sides, *roofs, *cap]
        points = [*shell, *body]
        if not all(self.probe.inside(snap, point, 1) for point in points):
            return None
        blocks = await asyncio.gather(*(read(point) for point in points))
        data = dict(zip(points, blocks))
        names = {point: block.get("name") for point, block in data.items()}
        liquid_cells = {point for point, name in names.items() if name in PASSAGE_LIQUIDS}
        advancing_obsidian = step.ore == stand
        if any(not name or (point not in liquid_cells and (name in HAZARDS or wet_block(data[point])))
               for point, name in names.items()):
            return None
        if advancing_obsidian and (not standing_support(data[floor]) or wet_block(data[floor])
                                  or names[stand] not in AIR | {"obsidian"}
                                  or data[stand].get("diggable") is False and names[stand] == "obsidian"):
            return None
        if advancing_obsidian and names[(x + dx, y, z + dz)] == "obsidian":
            # The next intact block already closes the lower half of the front wall.
            head_opening = x + dx, y + 1, z + dz
            if dry_air(data[head_opening]):
                shell.remove(head_opening)
        if step.connect_dry:
            body_clear = {**edits, **dict.fromkeys(body, "air")}
            if not step.build_shell and not await tunnel.tunnel_stand(stand, body_clear):
                return None
            if (step.liquid == "lava" and step.liquid_source
                    and not await tunnel.lava_compartment(stand, step.liquid_source, body_clear)):
                return None
            if not step.build_shell and standing_support(data[floor]) and not wet_block(data[floor]) and all(
                    dry_air(data[point]) for point in body):
                if terrain is not None:
                    return (), (), frozenset(body)
                return step, "move_to", stand, "", 0
            # A bucket stand may end at an open lip one block above its verified source.
            # Keep checking the landing floor and swept body as for any other passage.
            opening = step.liquid_opening()
            if opening in shell and standing_support(data[floor]) and dry_air(data[opening]):
                source = await read(step.liquid_source)
                if step.build_shell:
                    source_ok = (dry_air(source) if step.liquid in {None, "obsidian_drop", "water_pour"}
                                 else source.get("name") == step.liquid)
                    if source_ok:
                        shell.remove(opening)
                elif source.get("name") == step.liquid and str((source.get("properties") or {}).get("level")) == "0":
                    shell = [point for point in shell if point[::2] != opening[::2] or not dry_air(data[point])]
            # Keep existing dry connections open. A new cut still needs a supported floor and roof.
            for sx, sz in ((dx, dz), (dz, -dx), (-dz, dx)):
                opening = tuple((x + sx, level, z + sz) for level in range(y, max(home[1], y) + 2))
                if all(dry_air(data[point]) for point in opening):
                    support = await read((x + sx, y - 1, z + sz))
                    if (standing_support(support) and not wet_block(support)
                            and (not step.build_shell or await tunnel.tunnel_stand((x + sx, y, z + sz), body_clear))):
                        shell = [point for point in shell if point not in opening]
        cuttable = STAIR_OBSTRUCTIONS | PASSAGE_ORES | FALLING_BLOCKS
        if any(names[point] not in PASSABLE
               and (return_cell_protected(self, point) or (point not in liquid_cells
                    and (data[point].get("diggable") is False or (names[point] not in cuttable
                         and not (advancing_obsidian and point == stand and names[point] == "obsidian")))))
               for point in body):
            return None
        opened = self.passage_air | self.mine_exit.openings | (state.opened if state else frozenset())

        def protected(point):
            return point in opened or self.passage_cell_protected(point, excavated=point != floor)

        # A past cut can become a floor unless it is part of a passage or stand.
        if ((protected(floor) and not (step.build_shell and standing_support(data[floor]) and not wet_block(data[floor])))
                or any(protected(point) and point not in opened
                       and not (step.build_shell and dry_wall(data[point])) for point in roofs)):
            return None
        for point in shell:
            if names[point] not in FALLING_BLOCKS:
                continue
            x0, y0, z0 = point
            below = (x0, y0 - 1, z0)
            base = await read(below)
            if (point in roofs or below in body or not solid_ground(base.get("name"))
                    or base.get("name") in FALLING_BLOCKS or wet_block(base)):
                return None
        required = [point for point in shell if not solid_ground(names[point])]
        required = [point for point in required if not (
            point in opened and names[point] in PASSABLE and not wet_block(data[point]))]
        required.extend(point for point in body if point in liquid_cells)
        if required and not allow_placements:
            return None
        if step.connect_dry and required and (not step.build_shell or not liquid_cells.isdisjoint(required)):
            return None
        clear_shell = {point for point in required if names[point] in PASSAGE_SHELL_OBSTRUCTIONS
                       and data[point].get("diggable") is not False}
        replaceable = AIR | REPLACEABLE_CAVE_COVER
        if any(protected(point) or (point not in liquid_cells and point not in clear_shell
                                   and names[point] not in replaceable) for point in required):
            return None
        order = []
        if required:
            # If the lower floor is suspended, a temporary block against the old floor
            # can also anchor the walls. It is opened only after the shell is complete.
            # Extend the brace from the bottom up only if the existing shell has no usable anchor.
            braces = [point for point in reversed(body) if not protected(point) and names[point] in AIR]
            possible = [*required, *braces]
            if terrain is None:
                anchors = (self.probe.placement_anchor(snap, p, renewed=renewed) for p in possible)
            else:
                anchors = (terrain.anchor(p, edits, solid_ground) for p in possible)
            anchored = await asyncio.gather(*anchors)
            reachable = {point for point, exists in zip(possible, anchored) if exists}
            while required:
                point = None
                for candidate in (*required, *braces):
                    if candidate not in reachable or candidate in order:
                        continue
                    if step.build_shell and not await self.work_block_reachable(
                            snap, candidate, origin=snap.pos if terrain is None else stand_position(home),
                            terrain=tunnel, edits={**edits, **dict.fromkeys(order, "cobblestone")}):
                        continue
                    point = candidate
                    break
                if point is None:
                    return None
                if point in required:
                    required.remove(point)
                order.append(point)
                reachable.update(p for p in possible if math.dist(p, point) == 1)
        if step.build_shell and not await tunnel.sheltered_work_stand(
                stand, {**edits, **dict.fromkeys(order, "cobblestone"), **dict.fromkeys(body, "air")}):
            return None
        if advancing_obsidian:
            # Finish the enclosure before removing the ore that closes off the next cell.
            after = {**edits, **dict.fromkeys(order, "cobblestone")}
            for point in body:
                after[point] = "air"
                if not await tunnel.sheltered_work_stand(home, after):
                    return None
            if names[stand] == "obsidian" and not await self.work_block_reachable(
                    snap, stand, origin=snap.pos if terrain is None else stand_position(home),
                    terrain=tunnel, edits={**after, stand: "obsidian"}):
                return None
        if order:
            point = order[0]
            if terrain is None and point in clear_shell:
                return step, "dig", point, names[point], len(order)
            part = ("底板" if point == floor else "顶板" if point in roofs else
                    "前端封墙" if point in cap else "侧壁" if point in sides else
                    "填堵液体" if point in liquid_cells else "临时支撑")
            if terrain is None:
                return step, "place", point, part, len(order)
        if terrain is not None:
            cuts = tuple((point, names[point]) for point in order if point in clear_shell)
            cuts += tuple((point, names[point]) for point in body if names[point] not in PASSABLE or point in order)
            return tuple(order), cuts, frozenset(body)
        for point in body:
            if names[point] not in PASSABLE:
                return step, "dig", point, names[point], 0
        return step, "move_to", stand, "", 0

    async def replenish_passage_materials(self, snap, inventory, bag, required, *, target=None, step=None,
                                          local_only=False):
        supply = None
        if not local_only:
            supply = self.mining_supply or PassageSupply(stand_cell(snap), required, target, step)
        stock_target = supply.stock_target if supply else required
        available = stock(bag, "@bridge_blocks")
        missing = stock_target - available
        action = await self.pickup(snap, "@bridge_blocks") if self.allow_pickup and not local_only else None
        if action is None:
            action = await self.cut_passage_material(snap, inventory, bag, target, step)
        if action is None and not local_only and (self.passage_links or self.mine_exit.links):
            self.mining_supply_stands.add(stand_cell(snap))
            stands = (self.passage_rooms | self.mine_exit.links.keys() | set(self.probe.walked)) - self.mining_supply_stands
            if stands:
                action = await self.resource_route(snap, None, stands, "沿已核对的矿道返回补料", known_only=True)
        if action is None:
            self.blocked_reason = f"搭路材料还缺 {missing} 块（补料目标 {stock_target} 块，已有 {available} 块）"
            return None
        if supply:
            self.mining_supply = supply
        return replace(action, summary=f"补充搭路材料（{available}/{stock_target} 块，缺 {missing} 块），{action.summary}")

    async def cut_passage_material(self, snap, inventory, bag, target, pending):
        x, y, z = home = stand_cell(snap)
        if (not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged")
                or not (await self.probe.floor_check(snap, home)).safe):
            return None
        points = [(x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, 1, -1)]
        points.append((x, y + 2, z))
        for point in sorted(points, key=lambda point: eye_distance(snap, point)):
            if (self.passage_material_protected(point, target, pending) or self.probe.deferred("dig", point)
                    or not self.probe.inside(snap, point, 1)):
                continue
            block = (await self.probe.block(snap, point)).get("name")
            if block not in BRIDGE_ROCK_DROPS:
                continue
            action = await self.dry_cut(snap, inventory, bag, point, block, "开挖干燥岩面补料",
                                        purpose="passage_material", material_drop=BRIDGE_ROCK_DROPS[block])
            if action and action.item and not self.probe.deferred(action.name, action_key(action)):
                return action
        return None

    def passage_material_protected(self, point, target, pending):
        x, y, z = point
        above = (x, y + 1, z)
        if (point == target or point in self.passage_built or self.passage_cell_protected(point)
                or above in self.probe.visited_stands or above in self.passage_rooms):
            return True
        if pending is None:
            return False
        body, floor, sides, roofs, cap = pending.layout()
        return point in (floor, *body, *sides, *roofs, *cap)

    async def continue_mining_passage(self, snap, inventory, bag, *, step=None, work=None, collect_stone=False,
                                       dig_summary="开出封闭矿道的通行空间", supply_target=None, local_only=False):
        previous = self.mining_passage
        if work is None:
            step = step or previous
            if step is None:
                return None
            work = await self.passage_work(snap, step)
            if work is None:
                if step == previous:
                    self.mining_passage = None
                return None
        step, name, point, detail, needed = work
        clearing_shell = name == "dig" and not step.contains_body(point)
        if self.probe.deferred(name, point) or (clearing_shell and self.probe.deferred("place", point)):
            self.probe.defer("mining_passage", step.landing)
            if previous and previous.landing == step.landing:
                self.mining_passage = None
            return None
        if needed > stock(bag, "@bridge_blocks"):
            return await self.replenish_passage_materials(snap, inventory, bag, needed,
                                                         target=supply_target, step=step, local_only=local_only)
        if name == "place":
            material = next(block for block in BRIDGE_BLOCKS if bag[block])
            if (not wood_dig_in_reach(snap.pos, point) or eye_distance(snap, point) > 4.1
                    or (step.build_shell and not await self.work_block_reachable(snap, point))):
                return None
            action = Action("place", {"item": material, "pos": list(point)}, f"搭建贯通矿道：{detail}",
                            "mining_passage", material, evidence=point)
        elif name == "dig":
            action = await self.dry_cut(snap, inventory, bag, point, detail, dig_summary,
                                        step=step, collect_stone=collect_stone)
            if action and clearing_shell:
                action = replace(action, purpose=PASSAGE_SHELL_CLEARANCE)
        else:
            action = move(point, "进入已核对的矿道", purpose="passage_entry")
        if action:
            self.mining_passage = step
            if self.mining_route:
                _, _, route, target = self.mining_route
                edge = route.steps[0]
                if edge.kind == "passage" and edge.state.point == step.landing:
                    action = self.routed_action(action, step.origin, edge, route, target)
        return action

    def record_passage_action(self, action, start):
        point = tuple(action.evidence)
        if action.name == "place" and action.verify in {"mining_passage", "mining_seal"}:
            self.passage_shell.add(point)
            self.passage_built.add(point)
        if action.purpose == MINE_FLOOR_REPLACEMENT:
            if action.name == "dig":
                self.mine_exit.floor_repair = point, cell(start)
            elif action.name == "place":
                self.mine_exit.floor_repair = None
                self.excavated_cells.pop(point, None)
        if action.name == "dig" and point:
            self.passage_built.discard(point)
            # A cleared wall site must remain available for the replacement block.
            if action.purpose != PASSAGE_SHELL_CLEARANCE:
                self.excavated_cells[point] = action.purpose
            if (action.block in MINE_ORES and action.purpose != "passage_clearance"
                    and self.mining_passage and self.mining_passage.contains_body(point)):
                self.mining_passage = None
        if point and (action.name in {"move_to", "control"} and action.verify == "move"
                      or action.name == "move_to" and action.verify == "gain" and action.route):
            retreat_goal = tuple(action.route["goal"]) if action.purpose == "mine_retreat" and action.route else None
            self.mining_retreat_target = retreat_goal if point != retreat_goal else None
            self.probe.visited_stands.add(point)
            if action.route and action.route.get("kind") != "pathfinder":
                self.probe.visited_stands.update(map(tuple, action.route.get("waypoints", ())))
        if action.name == "move_to" and action.verify == "gain" and action.route and start:
            origin = cell(start)
            if (origin in self.passage_rooms and point in self.excavated_cells
                    and point in self.mine_exit.links.get(origin, ())):
                self.passage_rooms.add(point)
        if action.name == "move_to" and action.purpose == "passage_entry" and start and point:
            home = cell(start)
            if adjacent_stands(home, point):
                _, floor, sides, roofs, cap = MiningPassage(home, point).layout()
                self.passage_shell.update((floor, *sides, *roofs, *cap))
                if self.controlled_collection and point not in self.passage_links.get(home, ()):
                    ore_sites = self.passage_ore_sites.setdefault(point, set())
                    ore_sites.update(sides)
                    if point[1] < home[1]:
                        ore_sites.update((floor, *roofs))
            self.passage_rooms.update((home, point))
            self.passage_links.setdefault(home, set()).add(point)
            self.passage_links.setdefault(point, set()).add(home)
            top = max(home[1], point[1]) + 1
            old_top = top if point[1] > home[1] else home[1] + 1
            for (x, y, z), clearance in ((home, old_top), (point, top)):
                self.passage_air.update((x, level, z) for level in range(y, clearance + 1))
            if self.mining_passage and self.mining_passage.landing == point:
                self.mining_passage = None

    async def passage_entry_allowed(self, snap, origin, landing, *, terrain=None, renewed=False):
        if not adjacent_stands(origin, landing):
            return False
        step = MiningPassage(origin, landing)
        work = await self.passage_work(snap, step, renewed=renewed, terrain=terrain, allow_placements=False)
        return work is not None and (not work[1] if terrain is not None else work[1] == "move_to")

    def passage_walk_allowed(self, home, point, *, building=False, climbing=False):
        return ((not building and home not in self.passage_rooms) or home == point
                or point in self.passage_links.get(home, ())
                or point in self.mine_exit.links.get(home, ())
                or (abs(point[0] - home[0]) + abs(point[2] - home[2]) == 1
                    and ((point in self.probe.walked and abs(point[1] - home[1]) <= 1)
                         or (climbing and not building and point[1] == home[1] + 1))))

    async def passage_cut_allowed(self, snap, point, block, *, renewed=False, step=None, purpose=""):
        if return_cell_protected(self, point):
            return False
        home = stand_cell(snap)
        if self.enclosed_mining and block in MINE_ORES:
            if step is None or step.origin != home or not step.contains_body(point):
                step = MiningPassage.for_ore(home, point, block=block)
            if step is None:
                return await self.safe_overhead_ore(snap, point, renewed=renewed)
            work = await self.passage_work(snap, step, renewed=renewed)
            return bool(work and work[1:3] == ("dig", point))
        owned_station = block in WORKSTATIONS and self.placed_stations.get(point) == block
        if purpose in PASSAGE_RECESS_CUTS:
            if purpose == "passage_material":
                target = self.mining_supply.target if self.mining_supply else None
                pending = self.mining_supply.step if self.mining_supply else None
                if (block not in BRIDGE_ROCK_DROPS or self.passage_material_protected(point, target, pending)
                        or not await self.work_block_reachable(snap, point, renewed=renewed)):
                    return False
            return (point != (home[0], home[1] - 1, home[2])
                    and not self.passage_cell_protected(point, excavated=False)
                    and wood_dig_in_reach(snap.pos, point)
                    and await self.dry_passage_recess(snap, point, renewed=renewed, stable=True))
        if point in self.passage_shell:
            return owned_station and await self.dry_passage_recess(snap, point, renewed=renewed, stable=True)
        if home not in self.passage_rooms and step is None:
            return True
        return (wood_dig_in_reach(snap.pos, point)
                and (owned_station
                     or await self.passage_ore_face(snap, point, renewed=renewed, step=step)))

    def is_high_passage_roof(self, home, point):
        x, feet, z = home
        return (point == (x, feet + 3, z) and point in self.passage_shell
                and (x, feet + 2, z) in self.passage_air)

    async def safe_overhead_ore(self, snap, point, *, renewed=False):
        x, feet, z = home = stand_cell(snap)
        if point != (x, feet + 2, z):
            if (not self.is_high_passage_roof(home, point)
                    or not dry_air(await self.probe.block(snap, (x, feet + 2, z), renewed=renewed))
                    or (not self.probe.cube_batch and not await self.probe.clear_mining_face(snap, point))):
                return False
        height = point[1]
        above = x, height + 1, z
        if (above in self.passage_rooms or above in self.probe.visited_stands or above in self.probe.walked
                or not await self.safe_ore_face(snap, point, renewed=renewed)):
            return False

        def enclosed(position, block):
            name = block.get("name")
            return not wet_block(block) and (solid_wall(name) or (name in PASSABLE
                       and (position in self.passage_air or position in self.mine_exit.openings)))

        sides = [(x + dx, height, z + dz) for dx, dz in CARDINAL] + [above]
        blocks = await asyncio.gather(*(self.probe.block(snap, p, renewed=renewed) for p in sides))
        pocket = {p: block for p, block in zip(sides, blocks) if not enclosed(p, block)}
        if any(block.get("name") not in AIR or wet_block(block) for block in pocket.values()):
            return False
        # An unverified opening may be one block deep, with a known boundary.
        offsets = [(dx, 0, dz) for dx, dz in CARDINAL] + [(0, 1, 0), (0, -1, 0)]
        boundary = {(a + dx, b + dy, c + dz) for a, b, c in pocket for dx, dy, dz in offsets}
        boundary.difference_update(pocket, (point,))
        blocks = await asyncio.gather(*(self.probe.block(snap, p, renewed=renewed) for p in boundary))
        return all(enclosed(p, block) for p, block in zip(boundary, blocks))

    async def passage_ore_face(self, snap, point, *, renewed=False, step=None):
        home = stand_cell(snap)
        if home not in self.passage_rooms and step is None:
            return True
        x, y, z = point
        above = (x, y + 1, z)
        if above == home:
            return False
        if above in self.passage_rooms:
            support = (x, y - 1, z)
            ore, base = await asyncio.gather(self.probe.block(snap, point, renewed=renewed),
                                             self.probe.block(snap, support, renewed=renewed))
            if (ore.get("name") not in MINE_ORES or not standing_support(base) or wet_block(base)):
                return False
            if base.get("name") in FALLING_BLOCKS:
                anchor = await self.probe.block(snap, (x, y - 2, z), renewed=renewed)
                if (not solid_ground(anchor.get("name")) or anchor.get("name") in FALLING_BLOCKS
                        or wet_block(anchor)):
                    return False
        step = step or self.mining_passage
        if step and step.origin == home and step.contains_body(point):
            work = await self.passage_work(snap, step, renewed=renewed)
            return bool(work and work[1:3] == ("dig", point))
        return await self.dry_passage_recess(snap, point, renewed=renewed)

    async def dry_passage_recess(self, snap, point, *, renewed=False, stable=False):
        x, y, z = point
        faces = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y - 1, z), (x, y + 1, z)]
        blocks = await asyncio.gather(*(self.probe.block(snap, p, renewed=renewed) for p in faces))
        home = stand_cell(snap)
        solid = solid_wall if stable else solid_ground
        return all(not wet_block(block) and (solid(block.get("name"))
                   or (block.get("name") in PASSABLE and (p in self.passage_air or p in self.mine_exit.openings
                       or self.excavated_cells.get(p) == "passage_material"
                       or p in (home, (home[0], home[1] + 1, home[2])))))
                   for p, block in zip(faces, blocks))

    def routed_action(self, action, origin, edge, route, target):
        if action is None:
            return None
        waypoints = []
        if action.name == "move_to":
            for step in route.steps:
                waypoints.append(step.state.point)
                if step.state.point == tuple(action.evidence):
                    break
        return replace(action, route={"origin": origin, "landing": edge.state.point, "kind": edge.kind,
                                      "target": target, "goal": route.goal, "cost": route.cost, "complete": route.complete,
                                      "reason": route.reason, "waypoints": waypoints})

    async def passage_precheck(self, snap, name, point):
        if not self.mining_passage:
            return False
        work = await self.passage_work(
            snap, self.mining_passage, renewed=name != "place" or self.mining_passage.connect_dry)
        return bool(work and (name, point) == work[1:3]
                    and (name != "place" or not self.mining_passage.build_shell
                         or await self.work_block_reachable(snap, point, renewed=True)))

    async def build_mining_passage(self, snap, inventory, bag, toward, *, cut_supported=True):
        return await self.plan_mining_approach(snap, inventory, bag, (toward,), cut_supported=cut_supported)

    async def plan_mining_approach(self, snap, inventory, bag, targets, *, cut_supported=True, can_interact=None,
                                   liquid="lava", build_shell=False):
        home = stand_cell(snap)
        if not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        targets = tuple(sorted(set(targets)))
        if not targets:
            return None
        connect_dry = can_interact is not None
        if (self.mining_route and self.mining_route[0][-2:] == (build_shell, can_interact)
                and self.mining_route[3] in targets
                and self.mining_passage and self.mining_passage.origin == home):
            if action := await self.continue_mining_passage(snap, inventory, bag, supply_target=self.mining_route[3]):
                return action
        terrain = Terrain(self.probe, snap)
        materials = stock(bag, "@bridge_blocks")
        can_cut = {tier for tier in set(PICK_TIERS.values()) if meets_pick_requirement(bag, tier)}
        if connect_dry:
            interaction_goals = {}
            for target in targets:
                if liquid == "lava":
                    stands = await terrain.lava_compartment_stands(target, {})
                elif liquid == "water":
                    x, y, z = target
                    stands = ((x + dx, y + 1, z + dz) for dx, dz in CARDINAL)
                elif liquid == "obsidian_drop":
                    x, y, z = target
                    stands = ((x + dx, y, z + dz) for dx, dz in ((0, 0), *CARDINAL))
                elif liquid == "water_pour":
                    stands = (stand for stand in interaction_stands(target) if stand[1] > target[1])
                else:
                    stands = interaction_stands(target)
                for stand in stands:
                    if stand != home:
                        interaction_goals.setdefault(stand, []).append(target)
            goals = interaction_goals.keys()
        else:
            goals = {point for x, y, z in targets for dx, dz in CARDINAL for dy in (0, -1, 1)
                     if (point := (x + dx, y + dy, z + dz)) != home}
            goals.update(targets)
        shortage = None
        reached = {}
        lookahead = 2
        refill = {(x, y - 1, z) for x, y, z in targets
                  if (x, y - 1, z) in self.excavated_cells and (x, y - 1, z) not in self.passage_air}

        async def accepts(state):
            nonlocal shortage
            edits = dict(state.edits)
            if connect_dry:
                for target in interaction_goals[state.point]:
                    if await can_interact(snap, target, origin=stand_position(state.point),
                                          terrain=terrain, edits=edits):
                        reached[state.point] = target
                        return True
                return False
            for ore in targets:
                if ore in state.opened and edits.get(ore) == "air":
                    reached[state.point] = ore
                    return True
                if not MiningPassage.for_ore(state.point, ore):
                    continue
                block = (await terrain.block(ore, edits)).get("name")
                step = MiningPassage.for_ore(state.point, ore, block=block)
                if not step or block not in MINE_ORES or MINE_ORES[block][1] not in can_cut:
                    continue
                x, y, z = state.point
                eye = (x + 0.5, y + 1.62, z + 0.5)
                center = tuple(n + .5 for n in ore)
                if math.dist(eye, center) > 4.1:
                    continue
                if not build_shell and not all(dry_air(b) for b in await terrain.read(tuple(ray_cells(eye, center)), edits)):
                    continue
                preview = await self.passage_work(snap, step, terrain=terrain, state=state)
                if not preview or not preview[1] or self.probe.deferred("dig", ore):
                    continue
                cuts = tuple(cut for cut in preview[1] if step.contains_body(cut[0]))
                if not build_shell:
                    cuts = cuts[:1]
                if not any(point == ore for point, _ in cuts):
                    continue
                places = preview[0]
                if places and self.probe.deferred("place", places[0]):
                    continue
                required = state.materials + len(places)
                if required > materials:
                    if shortage is None or required < shortage[0]:
                        shortage = required, ore, step
                    continue
                reached[state.point] = ore
                return True
            return False

        async def preview_passage(step, state):
            work = await self.passage_work(snap, step, terrain=terrain, state=state)
            if not connect_dry or (not build_shell and (work is not None or liquid is None)):
                return step, work
            for target in interaction_goals.get(step.landing, ()):
                terminal = replace(step, liquid_source=target)
                if not terminal.liquid_opening():
                    continue
                terminal_work = await self.passage_work(snap, terminal, terrain=terrain, state=state)
                if terminal_work is None:
                    continue
                places, _, opened = terminal_work
                edits = {**dict(state.edits), **dict.fromkeys(places, "cobblestone"), **dict.fromkeys(opened, "air")}
                if await can_interact(snap, target, origin=stand_position(step.landing), terrain=terrain, edits=edits):
                    return terminal, terminal_work
            return step, work

        async def neighbors(state, only=None, *, advancing=False, build=True):
            nonlocal shortage
            origin = state.point
            edits = dict(state.edits)
            x, y, z = origin
            linked = self.passage_links.get(origin, ())
            possible = set(linked)
            if connect_dry or (build and state.sections < lookahead):
                possible.update((x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, -1, 1))
            if only is not None:
                possible = (point for point in possible if point == only)
            if advancing:
                distance = min(math.dist(origin, goal) for goal in targets)
                possible = (point for point in possible
                            if min(math.dist(point, goal) for goal in targets) < distance)
            for landing in sorted(possible, key=lambda p: (min(math.dist(p, goal) for goal in targets), p)):
                if (max(abs(landing[0] - home[0]), abs(landing[2] - home[2])) > HORIZONTAL_RANGE
                        or abs(landing[1] - home[1]) > 8 or unsafe_destination(snap, landing, probe=self.probe)
                        or self.probe.deferred("blocked_mining_pocket", landing)
                        or not self.probe.inside(snap, landing, 1)):
                    continue
                cost = WALK_COST if landing[1] == y else STEP_COST
                if landing in linked and not connect_dry:
                    if (self.probe.edge_deferred(origin, landing)
                            or (origin == home and not self.probe.waypoint_available(snap, landing))):
                        continue
                    body = await terrain.step(origin, landing, edits)
                    if (body is not None and all(map(dry_air, body))
                            and (not build_shell or await terrain.sheltered_work_stand(landing, edits))):
                        yield Edge(replace(state, point=landing), "walk", cost)
                    continue
                if landing in self.passage_rooms and landing not in linked:
                    continue
                if (self.probe.edge_deferred(origin, landing, "passage")
                        or self.probe.deferred("mining_passage", landing)):
                    continue
                if not cut_supported and origin == home and y == landing[1]:
                    site = await self.probe.floor_check(snap, landing)
                    if solid_ground(site.cells[0]) and all(name in STAIR_BLOCKS | MINE_ORES.keys()
                                                           for name in site.cells[1:]):
                        continue
                if connect_dry and (not build or state.sections >= lookahead):
                    if not await terrain.dry_step(origin, landing, edits):
                        continue
                step = MiningPassage(origin, landing, connect_dry=connect_dry, liquid=liquid, build_shell=build_shell)
                step, preview = await preview_passage(step, state)
                if preview is None:
                    continue
                places, cuts, opened = preview
                changes = len(places) + len(cuts)
                if connect_dry and not changes:
                    if origin != home or not self.probe.deferred("move_to", landing):
                        interaction = (step.liquid_source,) if step.liquid_source is not None else ()
                        yield Edge(replace(state, point=landing), "passage", cost, work=interaction)
                    continue
                if connect_dry and (not build or state.sections >= lookahead):
                    continue
                if origin == home:
                    first = ("place", places[0]) if places else ("dig", cuts[0][0]) if cuts else ("move_to", landing)
                    if self.probe.deferred(*first):
                        continue
                    if (places and cuts and cuts[0][0] == places[0] and cuts[0][1] in PASSAGE_SHELL_OBSTRUCTIONS
                            and self.probe.deferred("dig", places[0])):
                        continue
                if any((tier := MINE_ORES.get(name, (None, int(name in STAIR_ROCK)))[1])
                       and tier not in can_cut for _, name in cuts):
                    continue
                required = state.materials + len(places)
                if required > materials:
                    if shortage is None or required < shortage[0]:
                        shortage = required, min(targets, key=lambda ore: lower_bound(landing, ore)), step
                    continue
                next_edits = {**edits, **dict.fromkeys(places, "cobblestone"), **dict.fromkeys(opened, "air")}
                next_state = SearchState(landing, frozenset(next_edits.items()), state.opened | opened,
                                         state.sections + 1, state.materials + len(places))
                interaction = (step.liquid_source,) if step.liquid_source is not None else ()
                yield Edge(next_state, "passage", cost + len(places) * PLACE_COST + len(cuts) * DIG_COST,
                           changes, interaction)

        # Every reused first edge is checked against current blocks and block changes from our own digs are expected.
        signature = snap.scope, targets, cut_supported, liquid, build_shell, can_interact
        route = None
        selected = None
        if self.mining_route and self.mining_route[0] == signature:
            _, start, previous, prior_target = self.mining_route
            points = [start, *(edge.state.point for edge in previous.steps)]
            if home in points[:-1]:
                index = points.index(home)
                completed, remaining = previous.steps[:index], previous.steps[index:]
                next_edge = remaining[0]
                async for edge in neighbors(SearchState(home), only=next_edge.state.point):
                    if edge.kind == next_edge.kind and edge.work == next_edge.work:
                        route = replace(previous, steps=remaining, cost=previous.cost - sum(e.cost for e in completed))
                        selected = prior_target
                        break
        if route is None and (connect_dry or self.passage_links.get(home)):
            route = await search(home, goals, lambda state: neighbors(state, build=False), accepts)
        if route is None and connect_dry and (liquid is not None or build_shell):
            # Check the short opening behind the current wall before exploring new branches.
            nearby_stands = (point for point, candidates in interaction_goals.items()
                             if adjacent_stands(home, point)
                             and any(MiningPassage(home, point, liquid_source=target).liquid_opening()
                                     for target in candidates))
            for stand in sorted(nearby_stands, key=lambda point: (abs(point[1] - home[1]), point)):
                async for edge in neighbors(SearchState(home), only=stand):
                    if await accepts(edge.state):
                        route = Route((edge,), edge.cost, "找到可交互站位", stand)
                        break
                if route is not None:
                    break
        can_reach_goal = any(max(abs(x - home[0]) + abs(z - home[2]), abs(y - home[1])) <= lookahead
                             for x, y, z in goals)
        if route is None and not connect_dry and not can_reach_goal and len(targets) == 1 and not self.passage_links:
            async for edge in neighbors(SearchState(home), advancing=True):
                route = Route((edge,), edge.cost, "已核对下一段矿道", edge.state.point, complete=False)
                break
        if route is None:
            route = await search(home, goals, neighbors, accepts, allow_progress=True,
                                 progress_goals=goals if connect_dry else targets,
                                 allow_passage_plateau=True, progress_avoid=self.passage_rooms,
                                 protected_progress_cells=refill)
        if route is None:
            self.mining_route = None
            if shortage:
                required, target, step = shortage
                return await self.replenish_passage_materials(snap, inventory, bag, required, target=target, step=step)
            return None
        selected = selected or reached.get(route.goal) or min(targets, key=lambda ore: lower_bound(route.goal, ore))
        self.mining_route = signature, home, route, selected
        edge = route.steps[0]
        landing = edge.state.point
        if edge.kind == "walk":
            label = "沿已核对的矿道接近交互站位" if connect_dry else "沿已核对的矿道接近矿面"
            action = move(landing, label, purpose="mine_approach")
            return self.routed_action(action, home, edge, route, selected)
        step = MiningPassage(home, landing, connect_dry=connect_dry,
                             liquid_source=edge.work[0] if edge.work else None, liquid=liquid, build_shell=build_shell)
        return await self.continue_mining_passage(snap, inventory, bag, step=step, supply_target=selected)

    async def seal_ore_liquid(self, snap, bag, ore):
        material = next((name for name in BRIDGE_BLOCKS if bag[name]), None)
        if material is None or math.dist(snap.pos, ore) > 3.75:
            return None
        x, y, z = ore
        neighbors = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y + 1, z), (x, y - 1, z)]
        blocks = await asyncio.gather(*(self.probe.block(snap, p) for p in neighbors))
        if not any(block.get("name") in PASSABLE for block in blocks):
            return None
        if any(not block.get("name") or block["name"] in HAZARDS - ORE_SEAL_LIQUIDS for block in blocks):
            return None
        for p, block in zip(neighbors, blocks):
            if (block.get("name") in ORE_SEAL_LIQUIDS and not self.probe.deferred("place", p)
                    and await self.mining_seal_allowed(snap, p)):
                return Action("place", {"item": material, "pos": list(p)}, "封堵矿面旁的液体",
                              "mining_seal", material, evidence=p)
        return None

    async def descend(self, snap, inventory, bag, *, item="raw_iron", toward=None, passage_only=False):
        x, y, z = stand_cell(snap)
        if not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        if item == "@stone" and (preparation := await self.prepare_mining_wood(snap, inventory, bag)):
            return preparation
        if self.detour_heading and self.detour_heading[0] != y:
            self.detour_heading = None
        dig_route_ores = self.buried_routes or item == "diamond"
        ores = GATHER[item][0] if dig_route_ores else set()
        if self.buried_routes and self.enclosed_mining and bag["coal"] < MINING_COAL_RESERVE:
            ores = ores | GATHER["coal"][0]
        excavatable = STAIR_BLOCKS | PASSAGE_ORES if dig_route_ores else STAIR_BLOCKS
        clearable = excavatable | STAIR_OBSTRUCTIONS
        collect_stone = item == "@stone"
        home = (x, y, z)
        passage = self.mining_passage
        if passage and (passage.origin != home or passage.landing[1] != y - 1):
            passage = None
        # The swept entry can leave Y+2 open even inside a verified passage.
        use_passage = passage_only or self.enclosed_mining and (
            passage is not None or home in self.passage_rooms or not await self.probe.surface_step_open(snap))
        preferred = passage.landing if passage else None
        if preferred is None and collect_stone and self.stone_step:
            start, landing = self.stone_step
            if home == start:
                preferred = landing
            elif home == landing:
                preferred = (x + landing[0] - start[0], y - 1, z + landing[2] - start[2])
        stairs = []
        recent = tuple(self.probe.walked)[-4:]
        for dx, dz in CARDINAL:
            point = (x + dx, y - 1, z + dz)
            if toward and (point in recent or math.dist(point, toward) >= math.dist(home, toward)):
                continue
            if (point in self.blocked_mining_stands or not self.probe.inside(snap, point, 1)
                    or not self.probe.waypoint_available(snap, point)
                    or self.probe.deferred("blocked_mining_pocket", point)):
                continue
            if self.enclosed_mining and unsafe_destination(snap, point, probe=self.probe):
                continue
            below_support = await self.probe.block(snap, (point[0], point[1] - 2, point[2]))
            if wet_block(below_support):
                continue
            if use_passage:
                step = MiningPassage(home, point, connect_dry=passage_only)
                if work := await self.passage_work(snap, step):
                    _, name, tile, detail, _ = work
                    if name == "dig":
                        priority = await self.excavation_priority(snap, ((tile, detail),), ores)
                    else:
                        priority = 1 if name == "move_to" else 3
                    stairs.append((priority, point, tile, detail, work))
                continue

            site = await self.probe.floor_check(snap, point)
            entry = (point[0], y + 1, point[2])
            overhang = await self.probe.block(snap, entry)
            if wet_block(overhang):
                continue
            ceiling = overhang.get("name")
            if (site.safe and self.passage_walk_allowed(home, point) and ceiling in PASSABLE and (not self.enclosed_mining
                    or toward
                    or await self.probe.covered_mining_stand(snap, point)
                    or await self.probe.surface_mining_step(snap, point))):
                stairs.append((1, point, point, None, None))
                continue
            if self.enclosed_mining and not (await self.probe.enclosed_mining_step(snap, point)
                                             or await self.probe.surface_mining_step(snap, point)):
                continue
            support, feet, head = site.cells
            if support not in excavatable or any(block not in PASSABLE | clearable for block in (ceiling, head, feet)):
                continue
            # 迈出当前这一步时头仍在原高度，入口上方也要清出来。
            column = ((entry, ceiling), ((point[0], y, point[2]), head), (point, feet))
            for tile, block in column:
                if block in clearable:
                    priority = await self.excavation_priority(snap, column, ores)
                    stairs.append((priority, point, tile, block, None))
                    break
        for _, landing, point, block, work in sorted(stairs, key=lambda option: (
                option[1] != preferred, option[0], math.dist(option[2], toward) if toward else 0)):
            if work:
                action = await self.continue_mining_passage(
                    snap, inventory, bag, work=work, collect_stone=collect_stone,
                    dig_summary="开凿有支撑的下行台阶")
            elif block is None:
                action = move(landing, "循有支撑的低处入口探路", purpose="mine_descent")
            else:
                action = await self.dry_cut(snap, inventory, bag, point, block, "开凿有支撑的下行台阶",
                                            collect_stone=collect_stone, purpose="stair_clearance")
            if action:
                if collect_stone:
                    self.stone_step = (home, landing)
                return action
        if passage and self.mining_passage == passage:
            self.mining_passage = None
        if collect_stone:
            self.stone_step = None
            return None
        if passage_only:
            return None

        if toward:
            if bridge := await self.build_mining_passage(snap, inventory, bag, toward):
                return bridge
            self.blocked_reason = self.blocked_reason or "这处矿点没有可安全继续的直进路线"
            return None

        # 没有已知矿点时，沿干燥通道寻找下行入口。
        self.probe.defer("mining_detour", (x, y, z), 90)
        for rise in (0, 1):
            if rise:
                self.probe.defer("blocked_mining_pocket", (x, y, z), 90)
                ceiling = await self.probe.block(snap, (x, y + 2, z))
                if ceiling.get("name") not in PASSABLE:
                    break
            detours = []
            for dx, dz in CARDINAL:
                point = (x + dx, y + rise, z + dz)
                if (point in self.blocked_mining_stands or not self.probe.inside(snap, point, 1)
                        or not self.probe.waypoint_available(snap, point)
                        or self.probe.deferred("mining_detour", point)):
                    continue
                if self.enclosed_mining and self.mining_crowded(snap, point):
                    continue
                site = await self.probe.floor_check(snap, point)
                support, feet, head = site.cells
                if support not in excavatable or any(block not in PASSABLE | excavatable for block in (head, feet)):
                    continue
                heading = (y, dx, dz)
                turn = self.detour_heading is not None and heading != self.detour_heading
                if (site.safe and self.passage_walk_allowed(home, point)
                        and (not self.enclosed_mining or await self.probe.covered_mining_stand(snap, point))):
                    detours.append((turn, 1, point, None, heading))
                    continue
                if self.enclosed_mining and not await self.probe.enclosed_mining_step(snap, point):
                    continue
                column = (((point[0], point[1] + 1, point[2]), head), (point, feet))
                for tile, block in column:
                    if block in excavatable:
                        priority = await self.excavation_priority(snap, column, ores)
                        detours.append((turn, priority, tile, block, heading))
                        break
            for _, _, point, block, heading in sorted(detours, key=lambda option: (option[0], option[1])):
                action = (move(point, "沿干燥通道绕开下方空洞或水层", purpose="mine_approach") if block is None
                          else await self.dry_cut(snap, inventory, bag, point, block, "开凿干燥的绕行通道"))
                if action:
                    self.detour_heading = heading
                    return action
        self.blocked_reason = "没有可确认的干燥下行或绕行路线"
        if self.enclosed_mining:
            if action := await self.retreat_in_mine(snap):
                return action
            ground, overhead = await asyncio.gather(
                self.probe.block(snap, (x, y - 1, z)), self.probe.block(snap, (x, y + 3, z)),
            )
            floor_name = ground.get("name") or ""
            top_name = overhead.get("name") or ""
            if ((floor_name in STAIR_EARTH or floor_name.endswith(("_log", "_leaves")))
                    and (top_name in PASSABLE or top_name.endswith(("_log", "_leaves")))):
                self.blocked_reason = "沿地表找有侧壁和顶板的矿道入口"
                return None
            self.mining_route_blocked = True
            self.blocked_reason = "附近没有通过侧壁、顶板和支撑检查的矿道，也没有已确认的返回站位"
            return None
        escape_stands = [(x + dx, y + rise, z + dz)
                         for rise in (1, 2, 3, 4) for dx, dz in PLACEMENT_OFFSETS]
        if stand := await self.probe.dry_destination(snap, escape_stands):
            return move(stand, "从湿岩层附近移到更高的干燥站位")
        return None

    async def excavation_priority(self, snap, column, ores):
        for tile, block in column:
            if block in ores and await self.safe_ore_face(snap, tile, exposed=False):
                return 0
        return 2

    async def dry_cut(self, snap, inventory, bag, point, block, description, *, collect_stone=False, step=None,
                      purpose="route_clearance", material_drop=""):
        if step is None and self.enclosed_mining and block in MINE_ORES:
            if ore_step := MiningPassage.for_ore(stand_cell(snap), point, block=block):
                return await self.continue_mining_passage(snap, inventory, bag, step=ore_step)
        if (self.probe.deferred("dig", point) or eye_distance(snap, point) > 4.1
                or (step is None and not await self.passage_cut_allowed(snap, point, block, purpose=purpose))):
            return None
        x, y, z = point
        adjacent = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y + 1, z)]
        blocks = await asyncio.gather(*(self.probe.block(snap, neighbor) for neighbor in adjacent))
        if any(not b.get("name") or b["name"] in HAZARDS or wet_block(b) for b in blocks):
            return None
        if blocks[-1]["name"] in {"sand", "red_sand", "gravel"}:
            return None
        drop, tier = MINE_ORES.get(block, ("", int(block in STAIR_ROCK)))
        if collect_stone and block in STONE:
            drop = "@stone"
        drop = material_drop or drop
        if drop and not await self.safe_ore_face(snap, point):
            return None
        if drop in MINERAL_DROPS and math.dist(snap.pos, point) > MINERAL_DIG_FOOT_RANGE:
            return None
        if not meets_pick_requirement(bag, tier):
            if drop in MINERAL_DROPS or material_drop:
                return None
            return Action("dig", {"pos": list(point), "collect": False},
                          f"{description}（缺少采收工具，仅开路）", "dig", "",
                          block=block, evidence=point, purpose="tool_fallback")
        summary = description
        if drop == "@stone":
            summary = f"{description}并收集石料"
        elif drop and not material_drop:
            summary = LABELS.get(drop, "采集矿物")
        if step is not None:
            purpose = "passage_clearance"
        return self.dig_action(point, block, drop, summary, purpose=purpose,
                               stationary=step is not None or stand_cell(snap) in self.passage_rooms)

    def dig_action(self, point, block, item, summary, *, stationary=False, purpose=""):
        # 分阶段采集用方块观测确认拆除，再按背包变化确认拾取。
        staged = bool(item) and (self.controlled_collection or stationary)
        verify = "break_block" if staged else "dig"
        return Action("dig", {"pos": list(point), "collect": bool(item) and verify == "dig" and not stationary},
                      summary, verify, item, block=block, evidence=point, purpose=purpose)

    async def smelt(self, snap, inventory, bag, item, need, chain, *, local_only=False, furnace=None):
        material = SMELTS[item]
        wanted = max(sorted(LOGS), key=lambda name: bag[name]) if material == "@log" else material
        batch = min(need, 8) if item == "iron_ingot" else 1
        fuel = next((name for name in FUELS if bag[name] and name != wanted), None)
        if furnace is None:
            furnace = await self.station(snap, inventory, bag, "furnace", nearby_only=local_only)
        if local_only and (furnace is None or isinstance(furnace, Action)):
            return furnace if fuel and bag[wanted] >= batch else None
        if local_only and furnace in self.food_batches and self.probe.deferred(FOOD_SUPPLY, furnace):
            return None
        if isinstance(furnace, Action) or furnace is None:
            if bag[wanted] < batch:
                return await self.need(snap, inventory, bag, material, batch, chain)
            if not fuel:
                return await self.smelting_fuel(snap, inventory, bag, chain)
        if isinstance(furnace, Action):
            return furnace
        if furnace is None:
            if bag["furnace"]:
                return None
            return await self.need(snap, inventory, bag, "furnace", 1, chain)
        view = self.furnaces.get(furnace)
        sections = view_sections(view)
        far = not await self.work_block_reachable(snap, furnace)
        if far and local_only:
            return None
        if far and furnace in self.station_stands:
            if action := await self.move_toward(snap, furnace, "沿已核对的矿道返回熔炉", detour=True, work_block=True):
                return action
        if (not local_only and (view or far) and bag[wanted] < batch
                and not (sections.get("input") or sections.get("output"))):
            return await self.need(snap, inventory, bag, material, batch, chain)
        if (not local_only and view and not fuel and not any(sections.get(slot) for slot in ("input", "fuel", "output"))
                and (view[1].get("info") or {}).get("burning") is not True):
            return await self.smelting_fuel(snap, inventory, bag, chain)
        if far:
            return await self.move_toward(snap, furnace, "走近熔炉", detour=True, work_block=True)
        target = {"pos": list(furnace)}
        if not view_is_current(view):
            return view_action(furnace, "查看熔炉")
        data = view[1]
        output = sections.get("output") or []
        if output:
            product = output[0].get("name")
            if product and (product == item or self.food_batches.get(furnace) == product
                            or (item == "iron_ingot" and product == "charcoal")):
                return take_action(furnace, "output", product, "取出熔炼产物")
            return None
        inputs = sections.get("input") or ()
        if inputs and all(entry.get("name") in LOGS for entry in inputs):
            if item == "iron_ingot":
                return await self.smelt(snap, inventory, bag, "charcoal", 1, chain)
            if item == "charcoal":
                wanted = inputs[0]["name"]
        if any(entry.get("name") != wanted for entry in inputs):
            return None
        amount = sum(entry.get("count", 0) for entry in inputs)
        if not amount and not bag[wanted]:
            return None if local_only else await self.need(snap, inventory, bag, material, need, chain)
        burning = (data.get("info") or {}).get("burning") is True
        if not burning and not sections.get("fuel"):
            if not local_only and fuel and fuel not in {"coal", "charcoal"}:
                if coal := await self.gather(snap, inventory, bag, "coal", local_only=True):
                    return coal
            if not fuel:
                return None if local_only else await self.smelting_fuel(snap, inventory, bag, chain)
            fuel_count = min(bag[fuel], max(1, math.ceil(min(need, 8) / FUELS[fuel])))
            return Action("window/act", {"target": target, "ops": [
                {"op": "put", "item": fuel, "count": fuel_count, "to": "fuel"}]},
                "补充熔炉燃料", "spend", fuel, fuel_count, evidence=furnace)
        if amount < need and bag[wanted]:
            count = min(need - amount, bag[wanted], 8)
            return Action("window/act", {"target": target, "ops": [
                {"op": "put", "item": wanted, "count": count, "to": "input"}]},
                "投入熔炼原料", "spend", wanted, count, evidence=furnace)
        if amount:
            if not local_only:
                self.waiting_for_furnace = True
                self.blocked_reason = "等待熔炉完成熔炼"
            return None
        return None if local_only else await self.need(snap, inventory, bag, material, need, chain)

    async def smelting_fuel(self, snap, inventory, bag, chain):
        if supply := await self.gather(snap, inventory, bag, "coal", local_only=True):
            return supply
        if supply := await self.need(snap, inventory, bag, "@planks", 1, chain):
            return supply
        if supply := await self.gather(snap, inventory, bag, "coal"):
            return supply
        self.blocked_reason = "缺少熔炉燃料，附近没有可安全采集的木料或煤"
        return None

    async def hunt(self, snap):
        checked = set()
        chase = not self.allow_pickup
        for radius in HUNT_SEARCH_RADII:
            result = await self.api.observe("get_entities", {"types": list(ANIMALS), "radius": radius})
            for animal in result.get("entities", ()):
                name, ident = animal.get("name"), animal.get("id")
                pos = position(animal.get("pos"))
                if (name not in ANIMALS or type(ident) is not int or ident in checked or not pos
                        or not self.probe.inside(snap, pos, 2) or self.probe.deferred("attack", ident)):
                    continue
                checked.add(ident)
                if math.dist(snap.pos, pos) > 3:
                    action = await self.move_toward(snap, cell(pos), "沿安全路点靠近食物来源")
                    if action and not self.probe.deferred(action.name, action_key(action)):
                        return action
                    continue
                return Action("attack", {"entity_id": ident, "max_hits": 4, "timeout": 3500,
                                         "stop_on": ["hurt", "death"], "chase": chase, "feedback": True},
                              "补充食物", "gain" if chase else "combat", ANIMALS[name],
                              evidence=cell(pos), target_entity=ident)
        return None


def action_key(action):
    if action.name == "attack" and action.target_entity is not None:
        return action.target_entity
    if action.name == "move_to" and action.drop_entity is not None:
        return action.drop_entity
    if action.name in {"interact", "shoot", "window/view", "window/act"}:
        target = action.args.get("target") or action.args
        if (ident := target.get("entity_id")) is not None:
            return ident
    return tuple(action.evidence) if action.evidence else action.item or action.name
