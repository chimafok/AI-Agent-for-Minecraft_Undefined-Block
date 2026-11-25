import asyncio
import math
import time
from dataclasses import asdict, dataclass, field, replace

from .api import GameError
from .minerals import MINERAL_DROPS, MINERAL_TARGETS, MINE_ORES
from .navigation import (
    DIG_COST, HORIZONTAL_RANGE, LEAF_COST, PLACE_COST, STEP_COST, WALK_COST,
    Edge, SearchState, Terrain, dry_air, edge_key, lower_bound, opening_cells, search,
)
from .probe import (
    AIR, CARDINAL, COVER_REACH, EVADE_MAX_STEPS, FLOORS, HAZARDS, PASSABLE, PLACEMENT_OFFSETS, SPRINT_MAX_STEPS, SPRINT_MIN_STEPS,
    STONE, WATER, WAYPOINT_RANGE,
    ray_cells, solid_ground, standing_support, wet_block,
)
from .safety import (
    ARCHER_RANGE, HOSTILE_REASONS, RANGED_REASONS, approaching_hostile, crowded_mining_area,
    nearby_archers, nearby_threats, threat_reach, unsafe_destination,
)
from .world import cell, count_items, position, stand_position

WOODS = ("oak", "birch", "spruce", "jungle", "acacia", "dark_oak", "mangrove", "cherry", "pale_oak")
LOGS = {wood + "_log" for wood in WOODS}
PLANKS = {wood + "_planks" for wood in WOODS}
STAIR_EARTH = {"grass_block", "dirt", "coarse_dirt", "rooted_dirt", "podzol"}
STAIR_ROCK = STONE | {"andesite", "diorite", "granite", "tuff", "calcite", "sandstone",
                     "netherrack", "basalt", "smooth_basalt"}
STAIR_BLOCKS = STAIR_EARTH | STAIR_ROCK
FALLING_BLOCKS = {"sand", "red_sand", "gravel"}
WOOD_SEARCH_RADIUS = 12
WOOD_DIG_FOOT_RANGE = 3.75
WOOD_DROP_WAIT = 0.6
BULK_WOOD_MINIMUM = 6
WOOD_AXES = {f"{material}_axe" for material in
             ("wooden", "stone", "copper", "iron", "golden", "diamond", "netherite")}
WOOD_AXE_RECIPES = {"wooden_axe", "stone_axe"}
MINING_LOG_RESERVE = 16
MINING_COAL_RESERVE = 2
ORE_APPROACH_RADIUS = 24
BRIDGE_BLOCKS = ("cobblestone", "cobbled_deepslate", "andesite", "diorite", "granite", "tuff",
                 "stone", "deepslate", "blackstone", "netherrack")
PASSAGE_ENTRY = "进入已确认干燥的贯通矿道"
DIAMOND_GOALS = {"diamond", "diamond_boots", "diamond_chestplate"}
FUELS = {"coal": 8, "charcoal": 8, **{wood + "_planks": 1.5 for wood in WOODS}}
FOOD = ("cooked_beef", "cooked_porkchop", "cooked_mutton", "cooked_chicken",
        "baked_potato", "bread", "cooked_cod", "cooked_salmon", "apple", "carrot",
        "potato", "beef", "porkchop", "mutton", "cod", "salmon", "sweet_berries")
ANIMALS = {"cow": "beef", "pig": "porkchop", "sheep": "mutton"}
DEFENSE_WEAPONS = tuple(f"{material}_{tool}" for tool in ("sword", "axe")
                        for material in ("netherite", "diamond", "iron", "stone", "copper", "wooden", "golden"))
NO_DEFENSIVE_HIT = {"creeper", "warden", "ender_dragon", "wither"}
HIT_AIM_HEIGHT = {"spider": 0.45, "cave_spider": 0.25, "silverfish": 0.15, "endermite": 0.15}
URGENT_HIT_INTERVAL_MS = 500
SMELTS = {"iron_ingot": "raw_iron", "charcoal": "@log", "cooked_beef": "beef",
          "cooked_porkchop": "porkchop", "cooked_mutton": "mutton"}
PICK_GROUPS = (("wooden_pickaxe", "golden_pickaxe"), ("stone_pickaxe", "copper_pickaxe"),
               ("iron_pickaxe",), ("diamond_pickaxe", "netherite_pickaxe"))
PICK_TIERS = {name: tier for tier, group in enumerate(PICK_GROUPS, 1) for name in group}
PICKS = tuple(PICK_TIERS)
PICK_DURABILITY = dict(zip(PICKS, (59, 32, 131, 190, 250, 1561, 2031)))
PICK_SWAP_MATERIALS = ("cobblestone", "cobbled_deepslate", "dirt", "stick")
RECIPES = {
    **{wood + "_planks": (4, {wood + "_log": 1}, False) for wood in WOODS},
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
    "diamond_boots": (1, {"diamond": 4}, True),
    "diamond_chestplate": (1, {"diamond": 8}, True),
    "torch": (4, {"@coal": 1, "stick": 1}, False),
    "shield": (1, {"@planks": 6, "iron_ingot": 1}, True),
    "bread": (1, {"wheat": 3}, True),
}
GATHER = {
    **{log: ({log}, 0) for log in LOGS},
    "@log": (LOGS, 0),
    "@planks": (PLANKS, 0),
    "@stone": (STONE, 1),
    **MINERAL_TARGETS,
    "wheat": ({"wheat"}, 0),
}
ROUTES = {
    "minecraft:story/mine_stone": ("@stone", 1, 4),
    "minecraft:story/upgrade_tools": ("stone_pickaxe", 1, 8),
    "minecraft:story/smelt_iron": ("iron_ingot", 1, 12),
    "minecraft:story/iron_tools": ("iron_pickaxe", 1, 15),
    "minecraft:story/obtain_armor": ("iron_boots", 1, 17),
    "minecraft:story/mine_diamond": ("diamond", 1, 28),
    "minecraft:story/shiny_gear": ("diamond_boots", 1, 65),
}
LABELS = {"@log": "采木", "@planks": "采集木板", "@stone": "采石", "raw_iron": "采铁", "coal": "采煤",
          "diamond": "采钻石", "stick": "制作木棍", "crafting_table": "制作工作台",
          "furnace": "制作熔炉", "wooden_pickaxe": "制作木镐", "wooden_sword": "制作木剑", "stone_pickaxe": "制作石镐",
          "wooden_axe": "制作木斧", "stone_axe": "制作石斧",
          "iron_pickaxe": "制作铁镐", "iron_ingot": "熔炼铁锭", "iron_boots": "制作铁靴",
          "diamond_boots": "制作钻石靴", "diamond_chestplate": "制作钻石胸甲", "diamond_pickaxe": "制作钻石镐",
          "raw_copper": "采铜", "raw_gold": "采金", "lapis_lazuli": "采青金石", "redstone": "采红石",
          "emerald": "采绿宝石", "gold_nugget": "采下界金矿", "quartz": "采下界石英", "ancient_debris": "采远古残骸"}


@dataclass(frozen=True)
class Action:
    name: str
    args: dict
    summary: str
    verify: str
    item: str = ""
    amount: int = 1
    block: str = ""
    emergency: bool = False
    evidence: tuple = field(default_factory=tuple)
    target_entity: int | None = None
    route: dict | None = None
    projectile: int | None = None

    def serialize(self):
        return asdict(self)


@dataclass(frozen=True)
class MiningPassage:
    origin: tuple
    landing: tuple

    def contains_body(self, point):
        x, y, z = self.origin
        a, b, c = self.landing
        return (bool(point) and ((point[0] == a and point[2] == c and b <= point[1] <= max(y, b) + 1)
                                 or (b > y and tuple(point) == (x, y + 2, z))))


@dataclass(frozen=True)
class Candidate:
    objective: str
    action: Action
    rank: float


def stock(bag, item):
    if item == "@planks":
        return sum(bag.get(wood + "_planks", 0) for wood in WOODS)
    if item == "@log":
        return sum(bag.get(log, 0) for log in LOGS)
    if item == "@stone":
        return sum(bag.get(name, 0) for name in ("cobblestone", "cobbled_deepslate", "blackstone"))
    if item == "@coal":
        return bag.get("coal", 0) + bag.get("charcoal", 0)
    if item == "@meat":
        return sum(bag.get(name, 0) for name in ANIMALS.values())
    return bag.get(item, 0)


def eye_distance(snap, point):
    x, y, z = snap.pos
    return math.dist((x, y + 1.62, z), tuple(n + 0.5 for n in point))


def wood_dig_in_reach(pos, point):
    # API /dig 在脚到方块坐标超过 4 格时会启动寻路。
    return math.dist(pos, point) <= WOOD_DIG_FOOT_RANGE


def pick_choices(tier):
    return tuple(pick for pick, rank in PICK_TIERS.items() if rank >= tier)


def worn_pick(item):
    limit = PICK_DURABILITY.get(item.get("name"))
    used = item.get("durability_used", 0)
    return limit is not None and type(used) is int and limit - used <= max(8, limit // 5)


def move(point, description, *, emergency=False):
    x, y, z = stand_position(point)
    args = {"x": x, "y": y, "z": z, "range": WAYPOINT_RANGE, "allow_partial": False,
            "timeout": 2000 if emergency else 5000}
    if emergency:
        args["stop_on"] = []
    return Action("move_to", args, description, "move", emergency=emergency, evidence=tuple(point))


def retreat_edge(pos, point):
    origin = cell(pos)
    return origin, tuple((end > start) - (end < start) for start, end in zip(origin, point))


def shield_action(inventory, hostile, *, ms=1600):
    if (not count_items(inventory)["shield"]
            and not any((inventory.get(slot) or {}).get("name") == "shield" for slot in ("held", "offhand"))):
        return None
    return Action("posture", {"shield": True, "ms": ms},
                  "无安全退路，举盾防御", "shield", "shield", emergency=True, target_entity=hostile["id"])


class Strategy:
    def __init__(self, api, probe, *, allow_pickup=True, buried_routes=False, enclosed_mining=False,
                 continuous_approach=False):
        self.api = api
        self.probe = probe
        self.allow_pickup = allow_pickup
        self.buried_routes = buried_routes
        self.enclosed_mining = enclosed_mining
        self.continuous_approach = continuous_approach
        self.controlled_collection = allow_pickup and enclosed_mining and continuous_approach
        self.furnaces = {}
        self.placed_stations = {}
        self.used_stations = set()
        self.scope = None
        self.tunnel_anchor = None
        self.detour_heading = None
        self.stone_step = None
        self.mining_wood_ready = False
        self.mined_drop = None
        self.vein_item = None
        self.vein_frontier = set()
        self.mining_route = None
        self.passage_material_shortage = False
        self.stored_spare_pick = None
        self.mining_passage = None
        self.passage_rooms = set()
        self.passage_air = set()
        self.passage_links = {}
        self.passage_fills = {}
        self.blocked_reason = None
        self.waiting_for_furnace = False
        self.mining_route_blocked = False

    def enter(self, snap):
        if self.scope != snap.scope:
            self.scope = snap.scope
            self.furnaces.clear()
            self.placed_stations.clear()
            self.used_stations.clear()
            self.tunnel_anchor = None
            self.detour_heading = None
            self.stone_step = None
            self.mining_wood_ready = False
            self.mined_drop = None
            self.vein_item = None
            self.vein_frontier.clear()
            self.mining_route = None
            self.stored_spare_pick = None
            self.mining_passage = None
            self.passage_rooms.clear()
            self.passage_air.clear()
            self.passage_links.clear()
            self.passage_fills.clear()

    async def candidates(self, snap, inventory, completed, scores, *, goal=None, advancement=None,
                         elapsed=0, remaining=28800, compare_mining_targets=False):
        self.enter(snap)
        self.blocked_reason = None
        self.waiting_for_furnace = False
        self.mining_route_blocked = False
        self.passage_material_shortage = False
        bag = count_items(inventory)
        if supply := await self.supplies(snap, inventory, bag):
            return [Candidate("补给", supply, 1000)]
        if self.mined_drop:
            item, point, before, mined_at = self.mined_drop
            age = time.monotonic() - mined_at
            is_log = item in LOGS
            if bag[item] > before or age >= 5 or (not is_log and math.dist(snap.pos, stand_position(point)) > 4):
                self.mined_drop = None
            elif pickup := await self.pickup(snap, item, near=point):
                return [Candidate("回收刚砍下的原木" if is_log else "回收刚挖出的矿物", pickup, 1000)]
            elif age < (WOOD_DROP_WAIT if is_log else 0.6):
                self.blocked_reason = "等待原木掉落" if is_log else "等待刚挖出的矿物进入拾取范围"
                return []
        if self.vein_frontier and (action := await self.finish_vein(snap, inventory, bag)):
            return [Candidate("采完相连矿物", action, 1000)]
        spare = await self.prepare_spare_pickaxe(snap, inventory, bag, goal)
        if spare and not self.probe.deferred(spare.name, action_key(spare)):
            return [Candidate("预备替换镐", self.keep_highest_pick_in_offhand(spare, inventory, bag), 1000)]
        if self.vein_frontier and cell(snap.pos) in self.passage_rooms:
            if self.passage_material_shortage:
                if action := await self.pickup(snap, "@stone"):
                    return [Candidate("回收通道石料", action, 1000)]
                for name, site in self.probe.mineral_hits(snap, STONE):
                    if (await self.passage_ore_face(snap, site)
                            and (action := await self.dry_cut(snap, inventory, bag, site, name, "补充通道石料"))):
                        return [Candidate("补充通道石料", action, 1000)]
            self.blocked_reason = self.blocked_reason or "当前矿脉仍有待采矿石，正在核对安全站位"
            return []
        if goal:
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
        for rank, objective, item, quantity in sorted(available, reverse=True):
            action = await self.need(snap, inventory, bag, item, quantity)
            action = self.keep_highest_pick_in_offhand(action, inventory, bag)
            if action and all((c.action.name, c.action.args) != (action.name, action.args) for c in result):
                if self.probe.deferred(action.name, action_key(action)):
                    continue
                result.append(Candidate(objective, action, rank))
                if len(result) >= 3:
                    break
        if not result and available and not (self.waiting_for_furnace or self.mining_route_blocked):
            if snap.status.get("on_ground") is False and not snap.status.get("in_water"):
                self.blocked_reason = "等待落地后再选路"
            else:
                point = await self.probe.explore(snap)
                if point:
                    result.append(Candidate("探路", move(point, "沿已确认路点探路"), 0))
                elif trim := await self.probe.canopy_descent(snap, obstruction=True):
                    leaf, block = trim
                    action = Action("dig", {"pos": list(leaf), "collect": False},
                                    "清理挡住安全落脚点的树叶", "dig", block=block, evidence=leaf)
                    result.append(Candidate("探路", action, 0))
                elif (landing := await self.probe.canopy_descent(snap, max_drop=4)) and not unsafe_destination(snap, landing):
                    if cell(snap.pos)[1] - landing[1] == 4:
                        x, _, z = stand_position(landing)
                        yaw = math.atan2(snap.pos[0] - x, snap.pos[2] - z)
                        action = Action("control", {"forward": True, "yaw": yaw, "ms": 330},
                                        "落到已核对的干燥地面", "move", evidence=landing)
                        result.append(Candidate("探路", action, 0))
        if len(result) == 1:
            departure = result[0].action
            mining = departure.name == "dig" and departure.block in STAIR_BLOCKS
            crafting = departure.name == "craft"
            if (not departure.emergency and (mining or crafting or departure.verify in {"move", "sprint", "evade"})
                    and (reclaim := await self.reclaim_station(snap, inventory, departure.evidence,
                                                             mining=mining, crafting=crafting))):
                result[0] = replace(result[0], action=reclaim)
        if compare_mining_targets and len(result) == 1:
            return await self.mining_choices(snap, result[0])
        return result

    async def prepare_spare_pickaxe(self, snap, inventory, bag, goal):
        held = inventory.get("held") or {}
        offhand = inventory.get("offhand") or {}
        picks = [item for item in inventory.get("items") or () if item.get("name") in PICKS]
        if self.stored_spare_pick:
            name = self.stored_spare_pick
            if offhand.get("name") != name:
                self.stored_spare_pick = None
            elif not any(bag[pick] for pick in PICKS):
                if action := self.restore_mining_pick(inventory, bag, PICK_TIERS[name]):
                    return replace(action, summary="旧镐已用完，取出备用镐")

        name = held.get("name")
        diamond_goal = goal in DIAMOND_GOALS
        diamond_tools = [item for item in (*picks, offhand) if item.get("name") in pick_choices(3)]
        if worn_pick(held) and (name != "wooden_pickaxe" or self.preferred_mining_tier(inventory, bag, 1) == 1):
            same = [item for item in (*picks, offhand) if item.get("name") == name]
            if same and not worn_pick(same[0]) and not offhand:
                # 挖掘速度相同时，API 优先使用背包里排在前面的镐。
                return Action("equip", {"item": name, "slot": "off-hand"},
                              "备用镐暂存副手，继续使用旧镐", "stash_spare_pick", name)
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

    def keep_highest_pick_in_offhand(self, action, inventory, bag):
        if not action or action.name != "dig":
            return action
        _, tier = MINE_ORES.get(action.block, ("", int(action.block in STAIR_ROCK)))
        highest = next((pick for pick in reversed(PICKS) if bag[pick]), None)
        if not tier or highest is None:
            return action
        lower = PICKS[:PICKS.index(highest)]
        offhand = inventory.get("offhand") or {}
        stored = offhand.get("name")
        # 副手里已有同级或更高级的镐，或者正在使用盾牌等物品时，保留当前配置。
        if offhand and stored not in lower and stored not in PICK_SWAP_MATERIALS:
            return action
        # 只有非木镐能接手当前方块时，才把最高级的镐收进副手。
        if not any(bag[pick] or pick == stored for pick in lower if PICK_TIERS[pick] >= max(2, tier)):
            return action
        reserve = Action("equip", {"item": highest, "slot": "off-hand"},
                         f"将最高级的镐 {highest} 留在副手", "offhand", highest)
        return action if self.probe.deferred(reserve.name, action_key(reserve)) else reserve

    @staticmethod
    def preferred_mining_tier(inventory, bag, tier):
        offhand = (inventory.get("offhand") or {}).get("name")
        if tier == 1 and (offhand in pick_choices(2) or any(bag[pick] for pick in pick_choices(2))):
            return 2
        return tier

    @staticmethod
    def restore_mining_pick(inventory, bag, tier):
        stored = (inventory.get("offhand") or {}).get("name")
        if stored in pick_choices(tier):
            swap_items = ("stone_pickaxe", "wooden_pickaxe", "copper_pickaxe", "golden_pickaxe",
                          *pick_choices(3), *PICK_SWAP_MATERIALS)
            swap = next((name for name in swap_items
                         if name != stored and bag[name]), None)
            if swap:
                return Action("equip", {"item": swap, "slot": "off-hand"},
                              "取回副手保留的镐", "offhand", swap)
        return None

    async def mining_choices(self, snap, primary):
        action = primary.action
        if action.name != "dig" or not action.item or action.block in {"crafting_table", "furnace"}:
            return [primary]
        stone_stairs = action.item == "@stone" and self.enclosed_mining and self.probe.cube_batch
        if stone_stairs and self.stone_step and self.stone_step[0] == cell(snap.pos):
            return [primary]
        hits = self.probe.recent_visible(snap, action.block)

        x, y, z = cell(snap.pos)
        support = (x, y - 1, z)
        points = [action.evidence]
        for _, point in hits:
            if (point in (action.evidence, support) or eye_distance(snap, point) > 4.1
                    or (stone_stairs and point[1] < y)
                    or self.probe.deferred("dig", point) or self.probe.deferred("approach", point)):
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

    async def supplies(self, snap, inventory, bag):
        food = snap.status.get("food", 20)
        health = snap.status.get("health", 20)
        if food <= 16 or (food < 20 and health <= 12):
            for name in FOOD:
                if bag[name]:
                    return Action("use_item", {"item": name, "timeout": 2500}, "进食恢复", "food", name)
        if food <= 11 and not any(bag[item] for item in FOOD):
            if self.allow_pickup and (pickup := await self.pickup(snap, "@meat")):
                return pickup
            if bag["wheat"] >= 3:
                return await self.need(snap, inventory, bag, "bread", 1)
            action = await self.gather(snap, inventory, bag, "wheat")
            if action:
                return action
            return await self.hunt(snap)
        return None

    async def recover(self, snap, inventory, reason, *, combat=None):
        bag = count_items(inventory)
        status = snap.status
        if status.get("submerged"):
            return Action("control", {"jump": True, "ms": 450, "stop_on": []},
                          "尝试上浮", "control", emergency=True)
        if reason in HOSTILE_REASONS:
            ranked = (combat.ranked(snap) if combat else nearby_threats(
                snap, screened=self.probe.isolated_mobs(snap) |
                {ident for ident, _, exposed in self.probe.archer_lanes(snap) if exposed is False}))
            blocked = combat.blocked_edges if combat else ()
            close_creeper = next((mob for _, dist, _, mob in ranked if mob.get("name") == "creeper"
                                  and -dist <= 3.3 and (pos := position(mob.get("pos")))
                                  and self.probe.inside(snap, pos, 1)), None)
            shield = shield_action(inventory, close_creeper) if close_creeper else None
            if shield and combat and combat.stalled:
                return shield
            if not shield and not combat:
                if burst := self.urgent_escape(snap, ranked, blocked=blocked):
                    return burst
            threats = [(coord, threat_reach(snap, mob.get("name"), coord)) for _, _, _, mob in ranked
                       if (coord := position(mob.get("pos"))) is not None]
            escape = None
            if threats or reason in RANGED_REASONS:
                if combat:
                    try:
                        async with asyncio.timeout(0.35 if shield else 0.6):
                            escape = await self.retreat_from_hostiles(snap, threats, blocked=blocked,
                                                                     preferred=combat.direction, control_only=True)
                    except TimeoutError:
                        pass
                else:
                    escape = await self.retreat_from_hostiles(snap, threats)
            if (escape and reason == "附近有敌对生物" and len(ranked) == 1 and status.get("health", 0) >= 14
                    and (not combat or not combat.countered)):
                _, distance, _, hostile = ranked[0]
                if (hostile.get("name") in {"spider", "zombie"} and -distance <= 2.4
                        and status.get("on_ground") and not status.get("in_water")
                        and (inventory.get("held") or status.get("held") or {}).get("name") in DEFENSE_WEAPONS):
                    hit = self.defensive_hit(snap, hostile, "反击贴身敌人一次后重新判断退路")
                    if hit and self.can_defensively_hit(hit):
                        return hit
            if escape:
                return escape
            if shield:
                return shield
            if combat and not combat.tried_unchecked:
                if burst := self.urgent_escape(snap, ranked, blocked=blocked, keep_margin=True):
                    return burst
            if ranked and (action := self.trapped_defense(snap, inventory, bag, ranked)):
                return action
        if reason in RANGED_REASONS or reason == "附近有敌对生物":
            return None
        if reason != "受伤" or not ranked:
            border = self.probe.bounds.get(snap.scope[2])
            target = (border.x, snap.pos[1], border.z) if border else cell(snap.pos)
            point = await self.probe.approach(snap, target, retreat=True)
            if point:
                if reason == "受伤" and self.uses_control_for_escape(snap):
                    x, y, z = cell(snap.pos)
                    a, b, c = point
                    if abs(a - x) + abs(c - z) == 2 and b == y:
                        point = (x + (a - x) // 2, y, z + (c - z) // 2)
                    if action := await self.control_evade(snap, point):
                        return action
                else:
                    return move(point, "撤离危险地面", emergency=True)
            if reason == "受伤" and status.get("food", 20) < 20:
                for name in FOOD:
                    if bag[name]:
                        return Action("use_item", {"item": name, "timeout": 2500}, "受伤后进食",
                                      "food", name, emergency=True)
        return None

    def defensive_hit(self, snap, hostile, summary):
        name = hostile.get("name")
        foe = position(hostile.get("pos"))
        ident = hostile.get("id")
        if (name in NO_DEFENSIVE_HIT or not foe or type(ident) is not int
                or not self.probe.inside(snap, foe, 2)):
            return None
        x, y, z = snap.pos
        dx, dz = foe[0] - x, foe[2] - z
        horizontal = math.hypot(dx, dz)
        dy = foe[1] + HIT_AIM_HEIGHT.get(name, 0.75) - (y + 1.62)
        if math.hypot(horizontal, dy) > 3:
            return None
        args = {"hit": True, "yaw": math.atan2(-dx, -dz), "pitch": math.atan2(dy, horizontal), "wait": False}
        return Action("control", args, summary, "defensive_hit", emergency=True,
                      evidence=cell(foe), target_entity=ident)

    def can_defensively_hit(self, action):
        return not (self.probe.deferred("defensive_hit", ())
                    or self.probe.deferred("defensive_hit", action.target_entity)
                    or self.probe.deferred("control", action.target_entity))

    def trapped_defense(self, snap, inventory, bag, ranked):
        threats = sorted(ranked, key=lambda row: row[1], reverse=True)
        shield_target = next((mob for _, dist, _, mob in threats
                              if mob.get("name") == "creeper" and -dist <= 5), threats[0][-1])
        foe = position(shield_target.get("pos"))
        shield = shield_action(inventory, shield_target) if foe and self.probe.inside(snap, foe, 2) else None
        if shield and shield_target.get("name") == "creeper":
            return shield
        hits = [hit for _, _, _, hostile in threats
                if (hit := self.defensive_hit(snap, hostile, "无安全退路，原地反击最近敌人"))]
        hit = next((hit for hit in hits if self.can_defensively_hit(hit)), None)
        if not hit:
            return shield
        weapon = next((name for name in (*DEFENSE_WEAPONS, *reversed(PICKS)) if bag[name]), None)
        held = (inventory.get("held") or {}).get("name")
        if (weapon and held != weapon and not self.probe.deferred("equip", weapon)
                and not (snap.status.get("health", 20) <= 6 and held in (*DEFENSE_WEAPONS, *PICKS))):
            return Action("equip", {"item": weapon, "slot": "hand"}, "无安全退路，装备近身武器",
                          "held", weapon, emergency=True)
        return hit

    def uses_control_for_escape(self, snap):
        return (snap.scope[2] == "overworld"
                and (snap.status.get("is_day") is False or snap.arrow_hit is not None
                     or any(exposed is True for _, _, exposed in self.probe.archer_lanes(snap))))

    async def control_evade(self, snap, point):
        if not self.probe.deferred("control", point) and (args := await self.probe.evade_args(snap, point)):
            summary = "沿已核对的短路段躲避射击" if snap.arrow_hit else "转向沿已核对的短路段撤离"
            return Action("control", args, summary, "evade", emergency=True, evidence=point)
        return None

    def urgent_escape(self, snap, ranked, *, blocked=(), keep_margin=False):
        if not self.uses_control_for_escape(snap):
            return None
        if not any((-distance <= 3.5 and snap.status.get("health", 20) <= 6)
                   or (-distance <= 3.3 and mob.get("name") == "creeper")
                   for _, distance, _, mob in ranked):
            return None
        threats = [(coord, threat_reach(snap, mob.get("name"), coord)) for _, _, _, mob in ranked
                   if (coord := position(mob.get("pos"))) is not None]
        return self.immediate_escape(snap, threats, blocked=blocked, keep_margin=keep_margin) if threats else None

    def immediate_escape(self, snap, threats, *, blocked=(), keep_margin=False):
        def clearance(pos):
            return min(math.dist(pos, foe) - reach for foe, reach in threats)

        current = clearance(snap.pos)
        x, y, z = cell(snap.pos)
        candidates = []
        shooters = nearby_archers(snap) if snap.arrow_hit else ()
        for dx, dz in CARDINAL:
            for distance in range(1, EVADE_MAX_STEPS + 1):
                point = (x + dx * distance, y, z + dz * distance)
                gain = clearance(stand_position(point)) - current
                if gain <= 0.15 or retreat_edge(snap.pos, point) in blocked or self.probe.deferred("control", point):
                    continue
                if keep_margin and self.probe.escape_floor_hint(snap, (point[0] + dx, y, point[2] + dz)) is not True:
                    continue
                if args := self.probe.burst_args(snap, point):
                    target = stand_position(point)
                    away = not approaching_hostile(snap, target, screened=self.probe.isolated_mobs(snap, point))
                    known = self.probe.escape_floor_hint(snap, point) is True
                    screened = self.probe.archer_lanes(snap, target, shooters=shooters) if known else ()
                    covered = bool(screened) and all(exposed is False for _, _, exposed in screened)
                    candidates.append((away, covered, known, gain, point, args))
        if candidates:
            _, _, _, _, point, args = max(candidates, key=lambda candidate: candidate[:4])
            return Action("control", args, "危急短冲，使用已有观察", "burst", emergency=True, evidence=point)
        return None

    async def retreat_from_hostiles(self, snap, threats, *, blocked=(), preferred=None, control_only=None):
        home = cell(snap.pos)
        keep_margin = control_only is True
        if control_only is None:
            control_only = self.uses_control_for_escape(snap)
        walked = set(self.probe.walked)
        nearby = {(home[0] + dx, home[1] + dy, home[2] + dz)
                  for dx, dz in CARDINAL for dy in (0, 1, -1)}
        nearby.update(point for point in walked if math.dist(home, point) <= 4)
        straight = {}
        move_steps = 6 if snap.status.get("is_day") is False else 4
        allow_sprint = self.probe.can_sprint(snap)
        if ((keep_margin or snap.status.get("health", 20) <= 16 or snap.status.get("is_day") is False)
                and snap.status.get("on_ground")):
            max_steps = SPRINT_MAX_STEPS if allow_sprint else move_steps
            for dx, dz in CARDINAL:
                path = tuple((home[0] + step * dx, home[1], home[2] + step * dz) for step in range(1, max_steps + 1))
                for count in range(2, max_steps + 1):
                    straight[path[count - 1]] = path[:count]
            nearby.update(straight)

        lanes = self.probe.archer_lanes(snap)
        archer = next((point for _, point, exposed in lanes if exposed is True), None)
        if archer is None and (control_only or snap.arrow_hit):
            archer = next((point for _, point, exposed in lanes if exposed is None), None)
        shooters = tuple((ident, point) for ident, point, _ in lanes) if archer else ()
        if archer:
            threats = [(foe, reach) for foe, reach in threats if foe != archer] + [(archer, ARCHER_RANGE)]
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
            edge = retreat_edge(snap.pos, point)
            if edge in blocked:
                continue
            if (point[1] < home[1] and point not in walked
                    and not (snap.status.get("is_day") is False and snap.status.get("on_ground"))):
                continue
            if not control_only and not self.probe.waypoint_available(snap, point, retreat=True):
                continue
            target = stand_position(point)
            path = straight.get(point, (point,))
            screening = self.probe.archer_lanes(snap, target, shooters=shooters) if len(path) <= COVER_REACH else ()
            covered = bool(screening) and all(exposed is False for _, _, exposed in screening)
            gain = escape_gain(target)
            detour = bool(blocked) and len(path) == 1 and gain >= -0.15
            if covered or detour or (gain >= 0.15 and all(escape_gain(stand_position(step)) >= 0.15 for step in path)):
                fresh = not any(self.probe.deferred("avoid_return", step) for step in path)
                away = not any(approaching_hostile(snap, stand_position(step), ignore_archers=covered,
                                                   screened=self.probe.isolated_mobs(snap, step)) for step in path)
                if detour and not away:
                    continue
                if covered and (not away or math.dist(target, archer) < min(3.0, math.dist(snap.pos, archer))):
                    continue
                score = -math.dist(snap.pos, target) if covered else gain + (0.75 if point in walked else 0)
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
                candidates.append((away, covered, fresh, score, point))
        async def control_route(point, covered):
            path_size = len(straight.get(point, (point,)))
            sprint = allow_sprint and path_size >= SPRINT_MIN_STEPS
            evade = control_only and path_size <= EVADE_MAX_STEPS
            if not (sprint or evade) or self.probe.deferred("control", point):
                return None
            if keep_margin and not await self.probe.retreat_margin(snap, point):
                return None
            if sprint:
                if args := await self.probe.sprint_args(snap, point):
                    summary = "沿逐格核对的平地短时疾跑"
                    if covered:
                        summary = "向近处掩体疾跑"
                    elif archer or snap.arrow_hit:
                        summary = "沿已核对路段疾跑，避开射线"
                    return Action("control", args, summary, "sprint",
                                  emergency=True, evidence=point)
            if evade and (action := await self.control_evade(snap, point)):
                if covered:
                    return replace(action, summary="向近处掩体撤离")
                if archer and not snap.arrow_hit:
                    return replace(action, summary="沿短路段提前离开射线")
                return action
            return None

        ordered = sorted(candidates, reverse=True)
        if keep_margin:
            for offset in range(0, len(ordered), 6):
                routes = await asyncio.gather(*(control_route(point, covered)
                    for _, covered, _, _, point in ordered[offset:offset + 6]))
                if action := next((route for route in routes if route), None):
                    return action
            return None

        for _, covered, _, _, point in ordered:
            if action := await control_route(point, covered):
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
                if clearance.get("name") not in PASSABLE or wet_block(clearance):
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

    async def need(self, snap, inventory, bag, item, quantity, visited=()):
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
        output, materials, table = RECIPES[item]
        items = math.ceil((quantity - have) / output)
        for ingredient, amount in materials.items():
            if stock(bag, ingredient) < amount * items:
                return await self.need(snap, inventory, bag, ingredient, amount * items, chain)
        station = None
        if table:
            if item in WOOD_AXE_RECIPES:
                station = await self.station(snap, inventory, bag, "crafting_table", nearby_only=True)
            else:
                station = await self.station(snap, inventory, bag, "crafting_table")
            if isinstance(station, Action):
                return station
            if not station:
                return await self.need(snap, inventory, bag, "crafting_table", 1, chain)
            if not await self.work_block_reachable(snap, station):
                if item in WOOD_AXE_RECIPES:
                    return None
                return await self.move_toward(snap, station, "走近工作台",
                                              avoid=tuple(self.probe.walked)[-4:], detour=True, work_block=True)
        return Action("craft", {"item": item, "count": items * output},
                      LABELS.get(item, "合成物品"), "gain", item, items * output, evidence=station or ())

    async def station(self, snap, inventory, bag, name, *, nearby_only=False):
        hits = [point for _, point in await self.probe.visible(snap, {name})
                if not self.probe.deferred("approach", point)]
        distant = hits[0] if hits and not nearby_only else None
        if name != "crafting_table" and distant:
            return distant
        for point in hits:
            if (await self.work_block_reachable(snap, point) if nearby_only else eye_distance(snap, point) <= 4):
                return point
        if not bag[name]:
            if (distant and self.enclosed_mining and abs(snap.pos[1] - distant[1]) >= 3
                    and stock(bag, "@planks") + 4 * stock(bag, "@log") >= 4):
                return await self.need(snap, inventory, bag, "crafting_table", 1)
            return distant
        x, y, z = cell(snap.pos)
        station = "工作台" if name == "crafting_table" else "熔炉"
        walk_space = {(a, b + height, c) for a, b, c in self.probe.walked for height in (0, 1)}
        for dy in (0, -1, 1):
            for dx, dz in PLACEMENT_OFFSETS:
                point = (x + dx, y + dy, z + dz)
                if point in walk_space or eye_distance(snap, point) > 4.1 or self.probe.deferred("place", point):
                    continue
                if await self.probe.place_check(snap, point):
                    return Action("place", {"item": name, "pos": list(point)}, f"放置{station}",
                                  "place", name, evidence=point)
        if nearby_only:
            return None
        for dx, dz in CARDINAL:
            point = (x + dx, y, z + dz)
            if point in walk_space or not self.probe.inside(snap, point, 1):
                continue
            block = (await self.probe.block(snap, point)).get("name")
            if block not in STAIR_ROCK:
                continue
            support = await self.probe.block(snap, (point[0], y - 1, point[2]))
            if not solid_ground(support.get("name")) or wet_block(support):
                continue
            if self.enclosed_mining and not await self.probe.enclosed_mining_step(snap, point):
                continue
            action = await self.dry_cut(snap, inventory, bag, point, block, f"开凿干燥的{station}位")
            if action:
                return action
        self.blocked_reason = f"附近没有可用的{station}放置点"
        return None

    def record_station_action(self, action):
        point = tuple(action.evidence)
        if not point:
            return
        if action.name == "place" and action.item in {"crafting_table", "furnace"}:
            self.placed_stations[point] = action.item
            self.used_stations.discard(point)
            self.furnaces.pop(point, None)
        elif point in self.placed_stations:
            if action.name == "craft" or (action.name == "window/act" and action.verify == "gain"):
                self.used_stations.add(point)
            elif action.name == "dig":
                self.placed_stations.pop(point)
                self.used_stations.discard(point)
                self.furnaces.pop(point, None)

    async def reclaim_station(self, snap, inventory, destination, *, mining=False, crafting=False):
        if (not destination and not crafting) or inventory.get("empty_slots") == 0:
            return None
        x, y, z = stand_position(destination) if destination else snap.pos
        next_eye = x, y + 1.62, z
        for point in sorted(self.used_stations, key=lambda point: eye_distance(snap, point)):
            name = self.placed_stations[point]
            center = tuple(axis + 0.5 for axis in point)
            current_distance = eye_distance(snap, point)
            next_distance = math.dist(next_eye, center)
            if name == "crafting_table":
                leaving = not crafting and (mining or (next_distance >= 3 and next_distance >= current_distance + 0.4))
            else:
                leaving = mining or crafting or next_distance > 4
            if current_distance > 4 or not leaving or self.probe.deferred("dig", point):
                continue
            if name == "furnace":
                view = self.furnaces.get(point)
                if not view or time.monotonic() - view[0] > 3:
                    if self.probe.deferred("window/view", point):
                        continue
                    return Action("window/view", {"target": {"pos": list(point)}},
                                  "回收前查看熔炉原料和产物", "window", evidence=point)
                sections = view[1].get("sections") or {}
                if sections.get("input") != [] or sections.get("output") != []:
                    continue
            if not await self.safe_ore_face(snap, point):
                for stand in reversed(self.probe.walked):
                    origin = stand_position(stand)
                    eye = origin[0], origin[1] + 1.62, origin[2]
                    if (math.dist(origin, snap.pos) > 3.5 or not self.probe.waypoint_available(snap, stand)
                            or math.dist(eye, center) > 4 or unsafe_destination(snap, stand, probe=self.probe)):
                        continue
                    if await self.safe_ore_face(snap, point, origin=origin):
                        return move(stand, "回到已走过的工作方块回收站位")
                continue
            label = "工作台" if name == "crafting_table" else "熔炉"
            return Action("dig", {"pos": list(point), "collect": True}, f"离开前回收自用{label}",
                          "dig", name, block=name, evidence=point)
        return None

    async def work_block_reachable(self, snap, point, *, renewed=False):
        x, y, z = snap.pos
        if math.dist(snap.pos, point) > 3.5 or eye_distance(snap, point) > 4:
            return False
        center = tuple(n + .5 for n in point)
        crossing = ray_cells((x, y + 1.62, z), center)
        blocks = await asyncio.gather(*(self.probe.block(snap, cell, renewed=renewed) for cell in crossing))
        return all(map(dry_air, blocks))

    async def resource_route(self, snap, target, stands, label, *, wood=False, pickup=None, avoid=(),
                             check=None, walk_span=1, partial=False, whole_route=False):
        status = getattr(snap, "status", {})
        if status.get("on_ground") is False or status.get("in_water") or status.get("submerged"):
            return None
        home = cell(snap.pos)
        stands = set(stands) - {home} - set(avoid)
        terrain = Terrain(self.probe, snap)
        radius = WOOD_SEARCH_RADIUS if wood else HORIZONTAL_RANGE

        async def accepts(state):
            return check is None or await check(state, terrain)

        async def neighbors(state):
            origin = state.point
            x, y, z = origin
            edits = dict(state.edits)
            confined = origin in self.passage_rooms
            destinations = (self.passage_links.get(origin, ()) if confined else
                            ((x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, -1, 1)))
            for landing in sorted(destinations, key=lambda p: (min(lower_bound(p, goal) for goal in stands), p)):
                if (max(abs(landing[0] - home[0]), abs(landing[2] - home[2])) > radius
                        or abs(landing[1] - home[1]) > 8 or unsafe_destination(snap, landing, probe=self.probe)
                        or not self.probe.inside(snap, landing, 1)
                        or (origin == home and (landing in avoid or not self.probe.waypoint_available(snap, landing)
                                                or (pickup and self.probe.deferred("log_pickup_stand", landing))))):
                    continue
                body = await terrain.step(origin, landing, edits)
                if body is None:
                    continue
                blockers = [(p, b) for p, b in zip(opening_cells(origin, landing), body) if not dry_air(b)]
                if blockers and (not wood or confined or any(
                        wet_block(b) or not (b.get("name") or "").endswith("_leaves") for _, b in blockers)):
                    continue
                kind = "leaves" if blockers else "walk"
                if self.probe.deferred("route_edge", edge_key(origin, landing, kind)):
                    continue
                if blockers and origin == home and not self.clear_leaf(snap, *max(blockers, key=lambda row: row[0][1])):
                    continue
                cleared = {**edits, **dict.fromkeys((p for p, _ in blockers), "air")}
                next_state = replace(state, point=landing, edits=frozenset(cleared.items()))
                cost = (WALK_COST if landing[1] == y else STEP_COST) + len(blockers) * LEAF_COST
                yield Edge(next_state, kind, cost, len(blockers), tuple(blockers))

        route = await search(home, stands, neighbors, accepts, radius=radius,
                             extra_steps=4 if wood else None, allow_progress=partial)
        if route is None:
            return None
        first = route.steps[0]
        if first.kind == "leaves":
            action = self.clear_leaf(snap, *max(first.work, key=lambda row: row[0][1]))
        else:
            waypoint = first.state.point
            if home not in self.passage_rooms:
                if (whole_route and route.reason == "找到可交互站位" and len(route.steps) <= HORIZONTAL_RANGE
                        and all(edge.kind == "walk" for edge in route.steps)):
                    waypoint = route.goal
                else:
                    dx, dz = waypoint[0] - home[0], waypoint[2] - home[2]
                    if waypoint[1] == home[1]:
                        for distance, edge in enumerate(route.steps[1:walk_span], 2):
                            point = (home[0] + dx * distance, home[1], home[2] + dz * distance)
                            if edge.kind != "walk" or edge.state.point != point or self.probe.deferred("move_to", point):
                                break
                            waypoint = point
            action = self.approach_log_drop(waypoint, *pickup) if pickup else move(waypoint, label)
        return self.routed_action(action, home, first, route, target)

    async def move_toward(self, snap, point, label, *, avoid=(), detour=False, work_block=False, local_steps=False):
        if self.probe.deferred("approach", point):
            return None
        home = cell(snap.pos)
        if local_steps and math.dist(home, point) > WOOD_SEARCH_RADIUS:
            return None
        x, y, z = point
        surface_trip = (not (work_block or local_steps) and self.continuous_approach and detour
                        and 4 < eye_distance(snap, point) <= HORIZONTAL_RANGE
                        and dry_air(await self.probe.block(snap, (home[0], home[1] + 3, home[2]))))
        if surface_trip:
            y = home[1]
        if work_block:
            stands = [(x + dx, y + dy, z + dz) for dy in (0, -1, 1) for dx, dz in PLACEMENT_OFFSETS]
        else:
            stands = [(x + dx, y + dy, z + dz) for dy in (0, -1, 1)
                      for dx, dz in ((0, 0), *PLACEMENT_OFFSETS)]

        async def interaction(state, terrain):
            if not (work_block or local_steps):
                return True
            sx, sy, sz = stand_position(state.point)
            eye = sx, sy + 1.62, sz
            target = tuple(n + .5 for n in point)
            if (math.dist(eye, target) > (4 if work_block else 4.1)
                    or (work_block and math.dist((sx, sy, sz), point) > 3.5)):
                return False
            if local_steps and not wood_dig_in_reach((sx, sy, sz), point):
                return False
            return all(dry_air(b) for b in await terrain.read(tuple(ray_cells(eye, target)), dict(state.edits)))

        action = await self.resource_route(snap, point, stands, label, wood=local_steps, avoid=avoid,
                                           check=interaction, walk_span=2 if local_steps else 1,
                                           partial=detour or not work_block, whole_route=work_block or surface_trip)
        if action:
            if (self.continuous_approach and not (local_steps or work_block or surface_trip)
                    and home not in self.passage_rooms
                    and action.name == "move_to" and action.evidence[1] == home[1]):
                segment = await self.move_along_route(snap, tuple(action.evidence), point, label, avoid)
                dx = (segment.evidence[0] > home[0]) - (segment.evidence[0] < home[0])
                dz = (segment.evidence[2] > home[2]) - (segment.evidence[2] < home[2])
                span = abs(segment.evidence[0] - home[0]) + abs(segment.evidence[2] - home[2])
                waypoints = [(home[0] + dx * n, home[1], home[2] + dz * n) for n in range(1, span + 1)]
                return replace(segment, route={**action.route, "waypoints": waypoints})
            return action
        # Nearby verified landings with a larger drop still use the established approach.
        if not work_block and not local_steps and home not in self.passage_rooms:
            route = await self.probe.approach(snap, point, avoid=avoid, detour=detour)
            if route is not None and not self.probe.deferred("move_to", route):
                if self.continuous_approach:
                    return await self.move_along_route(snap, route, point, label, avoid)
                return move(route, label)
        self.probe.defer("approach", point)
        return None

    async def interaction_stand(self, snap, point, *, surface_level=None, clear_face=False, avoid=()):
        x, y, z = point
        height = y if surface_level is None else surface_level
        candidates = [(x + dx, height + dy, z + dz) for dy in (0, -1, 1) for dx, dz in PLACEMENT_OFFSETS]
        candidates.sort(key=lambda stand: math.dist(snap.pos, stand_position(stand)))
        safe_candidates = (stand for stand in candidates
                           if stand not in avoid and not unsafe_destination(snap, stand, probe=self.probe))
        while stand := await self.probe.dry_destination(snap, safe_candidates):
            if not clear_face or await self.probe.clear_mining_face(snap, point, origin=stand_position(stand)):
                return stand
        return None

    async def move_along_route(self, snap, route, target, label, avoid):
        x, y, z = cell(snap.pos)
        dx, dz = route[0] - x, route[2] - z
        steps = abs(dx) + abs(dz)
        if route[1] != y or not steps or (dx and dz):
            return move(route, label)
        direction_x, direction_z = dx // steps, dz // steps
        if any(unsafe_destination(snap, (x + step * direction_x, y, z + step * direction_z), probe=self.probe)
               for step in range(1, steps + 1)):
            return move(route, label)
        furthest = steps
        distance = math.dist(route, target)
        for step in range(steps + 1, 8):
            point = (x + step * direction_x, y, z + step * direction_z)
            closer = math.dist(point, target)
            if (closer >= distance or point in avoid or unsafe_destination(snap, point, probe=self.probe)
                    or not (await self.probe.floor_check(snap, point)).safe):
                break
            furthest, distance = step, closer
        destination = route
        for step in range(furthest, steps - 1, -1):
            point = (x + step * direction_x, y, z + step * direction_z)
            if destination == route and self.probe.waypoint_available(snap, point):
                destination = point
            if self.probe.deferred("control", point):
                continue
            if args := await self.probe.sprint_args(snap, point):
                return Action("control", args, f"{label}，沿已核对平地疾跑", "sprint", evidence=point)
            if args := await self.probe.evade_args(snap, point):
                return Action("control", args, f"{label}，沿已核对平地连续走", "evade", evidence=point)
        return move(destination, label)

    async def gather(self, snap, inventory, bag, item, *, pick_up=True, local_only=False, remaining=1):
        types, tier = GATHER[item]
        tier = self.preferred_mining_tier(inventory, bag, tier)
        home = cell(snap.pos)
        stone_stairs = item == "@stone" and self.enclosed_mining and self.probe.cube_batch
        finishing_stair = stone_stairs and self.stone_step and self.stone_step[0] == home
        if self.allow_pickup and pick_up and not local_only and not finishing_stair:
            pickup = await self.pickup(snap, item)
            if pickup:
                return pickup
        if item == "@log" and self.controlled_collection and not local_only:
            if descent := await self.wood_descent(snap, home):
                return descent
        restore_pick = self.restore_mining_pick(inventory, bag, tier) if tier else None
        if tier and not restore_pick and not any(bag[name] for name in pick_choices(tier)):
            if local_only:
                return None
            return await self.need(snap, inventory, bag, PICK_GROUPS[tier - 1][0], 1, (item,))
        if stone_stairs and not local_only and snap.status.get("on_ground") and (
                await self.probe.floor_check(snap, home)).safe:
            if step := await self.descend(snap, inventory, bag, item=item):
                return step
        seek_coal = (self.enclosed_mining and item in {"raw_iron", "diamond"}
                     and bag["coal"] < MINING_COAL_RESERVE)
        scan_types = types | GATHER["coal"][0] if seek_coal else types
        looking_for_logs = scan_types <= LOGS
        local_wood = looking_for_logs and self.controlled_collection
        if local_wood and not local_only and remaining >= BULK_WOOD_MINIMUM and snap.status.get("on_ground"):
            if axe := await self.prepare_wood_axe(snap, inventory, bag):
                return axe
        mineral = item in MINERAL_TARGETS
        inside_passage = mineral and home in self.passage_rooms
        if inside_passage and not local_only and self.mining_passage and self.mining_passage.origin == home:
            if action := await self.continue_mining_passage(snap, inventory, bag):
                return action
        exposed_ores = set()
        if mineral and self.probe.cube_batch:
            if local_only:
                hits = [hit for name in scan_types for hit in self.probe.recent_visible(snap, name)]
                hits.sort(key=lambda hit: eye_distance(snap, hit[1]))
            else:
                hits, exposed_ores = await self.probe.ore_candidates(
                    snap, scan_types, scout_types=types if self.enclosed_mining else ())
        elif item == "@stone" and self.probe.cube_batch:
            if local_only or stone_stairs:
                hits = self.probe.mineral_hits(snap, scan_types)
            else:
                hits, _ = await self.probe.ore_candidates(snap, scan_types)
        else:
            search_radius = WOOD_SEARCH_RADIUS if local_wood else 64 if looking_for_logs else 16 if item == "@planks" else None
            hits = await self.probe.visible(snap, scan_types, extra={"mature": True} if item == "wheat" else None,
                                            radius=search_radius)
            if mineral:
                exposed_ores = {point for _, point in hits}
            if looking_for_logs and not local_wood and not local_only and not hits:
                hits = await self.probe.scout(snap, scan_types)
        if item == "diamond" and self.probe.cube_batch and not local_only:
            nearby_ores = GATHER["raw_iron"][0] | GATHER["coal"][0]
            known = {point: name for name, point in self.probe.mineral_hits(snap, nearby_ores)}
            known.update((point, name) for name, point in hits)
            hits = [(name, point) for point, name in known.items()]
            hits.sort(key=lambda hit: (hit[0] not in types, eye_distance(snap, hit[1])))
        elif seek_coal:
            hits.sort(key=lambda hit: hit[0] not in types)
        if self.enclosed_mining and (mineral or item == "@stone"):
            hits = [(name, point) for name, point in hits if not self.mining_crowded(snap, point)]
        distant = []
        for name, point in hits:
            if self.probe.deferred("dig", point) or self.probe.deferred("approach", point):
                continue
            if point == (home[0], home[1] - 1, home[2]):
                continue
            distance = eye_distance(snap, point)
            if item == "diamond" and name not in types and distance > 3.3:
                continue
            if looking_for_logs and (point[1] < home[1] - 1 or not wood_dig_in_reach(snap.pos, point)):
                distant.append(point)
                continue
            if distance > 4.1:
                distant.append(point)
                continue
            if looking_for_logs and self.controlled_collection:
                if obstacle := await self.mining_obstruction(snap, point):
                    if action := self.clear_leaf(snap, *obstacle):
                        return action
                    distant.append(point)
                    continue
            if stone_stairs and point[1] < home[1]:
                continue
            if inside_passage and not await self.passage_ore_face(snap, point):
                continue
            if (name in MINE_ORES or item == "@planks" or (self.probe.cube_batch and name in STONE)) and not (
                    await self.safe_ore_face(snap, point)):
                if mineral and self.enclosed_mining:
                    distant.append(point)
                    if not local_only and (seal := await self.seal_ore_water(snap, bag, point)):
                        return seal
                continue
            collected, required_tier = (item, tier) if name in types else MINE_ORES[name]
            required_tier = self.preferred_mining_tier(inventory, bag, required_tier)
            if (self.controlled_collection and (collected in MINERAL_DROPS or item == "@planks")
                    and math.dist(snap.pos, point) > 4):
                continue
            if required_tier:
                held = (inventory.get("held") or {}).get("name")
                if held not in pick_choices(required_tier):
                    if pick := next((n for n in pick_choices(required_tier) if bag[n]), None):
                        return Action("equip", {"item": pick, "slot": "hand"}, "装备对应镐", "held", pick)
                    if pick := self.restore_mining_pick(inventory, bag, required_tier):
                        return pick
                    continue
            expected = name if item in {"@log", "@planks"} else collected
            return self.dig_action(point, name, expected, LABELS.get(collected, "采集材料"),
                                   stationary=inside_passage)
        if local_only:
            return None
        if stone_stairs:
            self.probe.defer("explore", home)
            self.blocked_reason = "附近没有通过检查的下行台阶或可就地开采的石料"
            return None
        if item == "@stone" and self.probe.cube_batch:
            if shallow := await self.expose_stone(snap, inventory, bag):
                return shallow
        for point in distant:
            if inside_passage or item == "@planks":
                continue
            if mineral:
                if self.enclosed_mining:
                    if (point in exposed_ores and not self.probe.deferred("mining_target", point)
                            and (action := await self.direct_ore_approach(
                                snap, point, avoid=tuple(self.probe.walked)[-4:]))):
                        return action
                    continue
                if not await self.safe_ore_face(snap, point):
                    continue
                x, y, z = point
                stands = [(x + dx, y + dy, z + dz) for dy in (0, -1, 1) for dx, dz in CARDINAL]
                stands.sort(key=lambda stand: math.dist(stand_position(stand), snap.pos))
                if stand := await self.probe.dry_destination(snap, stands):
                    return move(stand, "寻路到干燥的矿面站位")
            detour = item == "@stone" or types <= LOGS
            avoid = tuple(self.probe.walked)[-4:] if mineral or detour else ()
            if action := await self.move_toward(snap, point, "走近已观察到的资源", avoid=avoid,
                                               detour=detour, local_steps=local_wood):
                return action
        if mineral or (item == "@planks" and hits):
            targets = [point for name, point in hits if name in types] if self.probe.cube_batch else []
            toward = next((point for point in targets if not self.probe.deferred("mining_target", point)), None)
            if inside_passage:
                self.mining_route_blocked = True
                if toward and (action := await self.build_mining_passage(snap, inventory, bag, toward)):
                    return action
                self.blocked_reason = self.blocked_reason or "留在已封闭矿道内，等候可封闭的下一段"
                if toward:
                    self.probe.defer("mining_target", toward)
                return None
            if targets and toward is None:
                return None
            if toward is None and snap.scope[2] != "nether" and item in {"gold_nugget", "quartz", "ancient_debris"}:
                return None
            return await self.tunnel(snap, inventory, bag, item, toward=toward)
        return None

    async def expose_stone(self, snap, inventory, bag):
        if (not snap.status.get("on_ground") or snap.status.get("in_water")
                or snap.status.get("health", 20) < 10):
            return None
        home = cell(snap.pos)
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

    async def direct_ore_approach(self, snap, point, *, avoid=()):
        if (cell(snap.pos) in self.passage_rooms
                or math.dist(snap.pos, stand_position(point)) > ORE_APPROACH_RADIUS):
            return None
        x, y, z = point
        stands = [(x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, -1, 1)]
        stands.sort(key=lambda stand: math.dist(snap.pos, stand_position(stand)))
        eligible = [stand for stand in stands
                    if stand not in avoid and self.probe.waypoint_available(snap, stand)
                    and not unsafe_destination(snap, stand, probe=self.probe)]
        safe_faces = await asyncio.gather(*(self.safe_ore_face(snap, point, origin=stand_position(stand))
                                            for stand in eligible))
        goals = [stand for stand, safe in zip(eligible, safe_faces) if safe]
        return await self.resource_route(snap, point, goals, "直接前往可采矿面", avoid=avoid,
                                         partial=True, whole_route=True)

    async def direct_ore_stand(self, snap, point, *, avoid=()):
        action = await self.direct_ore_approach(snap, point, avoid=avoid)
        return tuple(action.evidence) if action else None

    def mining_crowded(self, snap, point):
        return crowded_mining_area(snap, point, screened=self.probe.isolated_mobs(snap, point, work=True))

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

    def record_mined_drop(self, action, before_count):
        point = tuple(action.evidence)
        if action.item in MINERAL_DROPS | LOGS:
            self.mined_drop = action.item, point, before_count, time.monotonic()
        if self.controlled_collection and (mineral := MINE_ORES.get(action.block)):
            item, _ = mineral
            if self.vein_item != item:
                if self.vein_frontier:
                    return
                self.vein_item = item
            x, y, z = point
            self.vein_frontier.discard(point)
            self.vein_frontier.update((x + dx, y, z + dz) for dx, dz in CARDINAL)
            self.vein_frontier.update(((x, y - 1, z), (x, y + 1, z)))

    async def finish_vein(self, snap, inventory, bag):
        points = sorted(self.vein_frontier, key=lambda point: (eye_distance(snap, point), point))
        blocks = await asyncio.gather(*(self.probe.block(snap, point) for point in points))
        names = MINERAL_TARGETS[self.vein_item][0]
        ore = [(point, block["name"]) for point, block in zip(points, blocks) if block.get("name") in names]
        self.vein_frontier.difference_update(point for point, block in zip(points, blocks)
                                             if block.get("name") and block["name"] not in names)
        home = cell(snap.pos)
        in_passage = home in self.passage_rooms
        if in_passage and self.mining_passage and self.mining_passage.origin == home:
            if action := await self.continue_mining_passage(snap, inventory, bag):
                return action
        for point, name in ore:
            can_dig = not self.probe.deferred("dig", point) and math.dist(snap.pos, point) <= 3.75
            if can_dig and (not in_passage or await self.passage_ore_face(snap, point)):
                action = await self.dry_cut(snap, inventory, bag, point, name, "采完相连矿物")
                if action is not None and not self.probe.deferred(action.name, action_key(action)):
                    return action
            if in_passage:
                continue
            if not can_dig:
                continue
            if (await self.safe_ore_face(snap, point, exposed=False)
                    and (obstacle := await self.mining_obstruction(snap, point))):
                blocked, block = obstacle
                name = block.get("name")
                if name in STAIR_ROCK and blocked[1] >= cell(snap.pos)[1] and math.dist(snap.pos, blocked) <= 3.75:
                    if action := await self.dry_cut(snap, inventory, bag, blocked, name, "清理相连矿物前的石块"):
                        if not self.probe.deferred(action.name, action_key(action)):
                            return action
            if seal := await self.seal_ore_water(snap, bag, point):
                return seal
            if stand := await self.direct_ore_stand(snap, point, avoid=tuple(self.probe.walked)[-4:]):
                return move(stand, "靠近相连矿面")
        if in_passage and ore:
            return await self.plan_mining_approach(snap, inventory, bag, tuple(point for point, _ in ore))
        if not self.vein_frontier:
            self.vein_item = None
        return None

    async def wood_descent(self, snap, home):
        if not snap.status.get("on_ground") or snap.status.get("in_water"):
            return None
        x, y, z = home
        support = await self.probe.block(snap, (x, y - 1, z))
        if not (support.get("name") or "").endswith(("_log", "_leaves")):
            return None
        if (lower := await self.probe.canopy_descent(snap)) and not unsafe_destination(snap, lower):
            return move(lower, "沿核对过的落脚格离开树冠")
        if blocked := await self.probe.canopy_descent(snap, obstruction=True):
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
        if (name.endswith("_leaves") and point[1] >= cell(snap.pos)[1]
                and snap.status.get("on_ground") and not snap.status.get("in_water")
                and not wet_block(block) and self.probe.inside(snap, point, 1)
                and eye_distance(snap, point) <= 4.1 and wood_dig_in_reach(snap.pos, point)
                and not self.probe.deferred("dig", point)):
            return Action("dig", {"pos": list(point), "collect": False},
                          "清理挡路的树叶", "dig", block=name, evidence=point)
        return None

    @staticmethod
    def approach_log_drop(stand, dropped, name):
        action = move(stand, f"从确认安全的站位拾取 {name}")
        if stand != cell(dropped):
            return replace(action, item=name)
        x, y, z = stand
        # 在已核对的格子内部对准物品，避免把 Bot 引到方块边缘。
        args = {**action.args, "x": x + min(0.75, max(0.25, dropped[0] - x)),
                "z": z + min(0.75, max(0.25, dropped[2] - z)), "range": 0.15}
        return replace(action, args=args, item=name, verify="gain")

    async def log_pickup(self, snap, dropped, name):
        if not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        home, point = cell(snap.pos), cell(dropped)
        if point == home or math.dist(home, point) > WOOD_SEARCH_RADIUS:
            return None
        x, y, z = point
        stands = [point, *((x + dx, y, z + dz) for dx, dz in CARDINAL
                           if math.dist(stand_position((x + dx, y, z + dz)), dropped) <= 1.15)]
        return await self.resource_route(snap, point, stands, "靠近原木掉落物",
                                         wood=True, pickup=(dropped, name), walk_span=2)

    async def pickup(self, snap, item, *, near=None):
        try:
            drops = await self.probe.dropped_items(snap)
        except GameError:
            return None
        for entity in drops:
            stack = entity.get("item") or ""
            name, separator, count = stack.rpartition("x")
            pos = position(entity.get("pos"))
            if not (pos and separator and count.isdigit() and int(count)):
                continue
            if near is not None:
                origin = stand_position(near)
                drop = (pos[0], origin[1], pos[2]) if item in LOGS else pos
                if name != item or math.dist(drop, origin) > 2.5:
                    continue
            wanted = bool(stock({name: 1}, item))
            along_route = (self.controlled_collection and item == "diamond" and name in {"raw_iron", "coal"}
                           and math.dist(pos, snap.pos) <= 2.5)
            if not wanted and not along_route:
                continue
            point = cell(pos)
            if self.controlled_collection and name in LOGS:
                if action := await self.log_pickup(snap, pos, name):
                    return action
                continue
            if item == "@meat" or (self.controlled_collection and name in MINERAL_DROPS | PLANKS):
                if action := await self.pickup_route(snap, pos, f"从确认安全的站位拾取 {name}"):
                    return replace(action, item=name)
                continue
            if (self.enclosed_mining and item in MINERAL_TARGETS
                    and point not in self.probe.walked):
                route = await self.unvisited_mineral_pickup(snap, point)
                if route:
                    return move(route, "沿已确认岩面拾取矿物")
                continue
            if (point != cell(snap.pos) and self.probe.inside(snap, point, 1)
                    and not self.probe.deferred("approach", point)):
                action = await self.move_toward(snap, point, "沿安全路点拾取掉落物")
                if action:
                    return action
        return None

    async def safe_pickup_stand(self, snap, dropped):
        action = await self.pickup_route(snap, dropped, "靠近掉落物")
        return tuple(action.evidence) if action else None

    async def pickup_route(self, snap, dropped, label):
        if (not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged")
                or math.dist(snap.pos, dropped) > 3.5):
            return None
        home = cell(snap.pos)
        x, y, z = point = cell(dropped)
        choices = [(x + dx, y, z + dz) for dx, dz in ((0, 0), *CARDINAL)]
        choices = [stand for stand in choices if stand != home and math.dist(stand_position(stand), dropped) <= 1.15]
        return await self.resource_route(snap, point, choices, label, walk_span=2)

    async def unvisited_mineral_pickup(self, snap, point):
        home = cell(snap.pos)
        if (point == home or math.dist(home, point) > 3.5 or abs(point[1] - home[1]) > 1
                or not snap.status.get("on_ground") or snap.status.get("in_water")
                or unsafe_destination(snap, point) or not (await self.probe.floor_check(snap, point)).safe):
            return None
        action = await self.resource_route(snap, point, (point,), "沿已确认岩面拾取矿物")
        return tuple(action.evidence) if action else None

    async def prepare_wood_axe(self, snap, inventory, bag):
        # The backend chooses the fastest usable axe for each log.
        if any(bag[name] for name in WOOD_AXES) or snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        axe = "stone_axe" if stock(bag, "@stone") >= 3 else "wooden_axe"
        planks = (0 if bag["stick"] >= 2 else 2) + (0 if bag["crafting_table"] else 4)
        if axe == "wooden_axe":
            planks += 3
        if stock(bag, "@planks") + 4 * stock(bag, "@log") < planks:
            return None
        action = await self.need(snap, inventory, bag, axe, 1)
        if action and not self.probe.deferred(action.name, action_key(action)):
            return action
        return None

    async def prepare_mining_wood(self, snap, inventory, bag):
        if self.mining_wood_ready or not self.enclosed_mining or not snap.status.get("on_ground"):
            return None
        logs = stock(bag, "@log")
        if logs < MINING_LOG_RESERVE:
            x, y, z = cell(snap.pos)
            overhead = (await self.probe.block(snap, (x, y + 3, z))).get("name") or ""
            if overhead in PASSABLE or overhead.endswith(("_leaves", "_log")):
                action = await self.gather(snap, inventory, bag, "@log", remaining=MINING_LOG_RESERVE - logs)
                if action:
                    return replace(action, summary=f"下矿前备木料（{logs}/{MINING_LOG_RESERVE} 个原木），{action.summary}")
        self.mining_wood_ready = True
        return None

    async def tunnel(self, snap, inventory, bag, item, *, toward=None):
        status = snap.status
        if status.get("food", 0) < 14 or status.get("in_water") or status.get("health", 0) < 15:
            if self.enclosed_mining:
                self.mining_route_blocked = True
                self.blocked_reason = "等待体力恢复或脱离水面后再开矿道"
            return None
        home = cell(snap.pos)
        if item != "@planks":
            if preparation := await self.prepare_mining_wood(snap, inventory, bag):
                return preparation
        if toward and self.enclosed_mining and (await self.probe.block(snap, toward)).get("name") in MINE_ORES:
            if self.mining_passage and self.mining_passage.origin == home:
                if action := await self.continue_mining_passage(snap, inventory, bag):
                    return action
            if action := await self.plan_mining_approach(snap, inventory, bag, (toward,)):
                return action
            self.mining_route_blocked = True
            self.blocked_reason = self.blocked_reason or "已找到矿石，暂时没有可确认的施工路线"
            self.probe.defer("mining_target", toward, 5)
            return None
        # 只在已到达的相应高度扩展短巷。安全的地表探索负责寻找下行入口。
        level = -54 if item in {"diamond", "redstone"} else 14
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
                    pick = (inventory.get("held") or {}).get("name")
                    tier = self.preferred_mining_tier(inventory, bag, 1)
                    eligible = pick_choices(tier)
                    if pick not in eligible:
                        selected = next((n for n in eligible if bag[n]), None)
                        if selected:
                            return Action("equip", {"item": selected, "slot": "hand"}, "装备开巷用镐", "held", selected)
                        return self.restore_mining_pick(inventory, bag, tier)
                    return self.dig_action(point, name, "", "开凿短支巷")
            if (await self.probe.floor_check(snap, here)).safe and not self.probe.deferred("move_to", here):
                return move(here, "沿已验明的巷道前进")
        if toward and (bridge := await self.build_mining_passage(snap, inventory, bag, toward, cut_supported=False)):
            return bridge
        if self.enclosed_mining:
            self.mining_route_blocked = True
            self.blocked_reason = self.blocked_reason or "短支巷前方有洞穴开口或支撑不明"
            if toward:
                self.probe.defer("mining_target", toward)
        return None

    async def mining_seal_allowed(self, snap, point, *, renewed=False):
        home = cell(snap.pos)
        x, _, z = point
        if (not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged")
                or (x, z) == (home[0], home[2]) or not self.probe.inside(snap, point, 1)
                or not wood_dig_in_reach(snap.pos, point) or eye_distance(snap, point) > 4.1
                or not (await self.probe.floor_check(snap, home, renewed=renewed)).safe):
            return False
        target = await self.probe.block(snap, point, renewed=renewed)
        return target.get("name") == "water" and await self.probe.placement_anchor(snap, point, renewed=renewed)

    async def passage_work(self, snap, step, *, renewed=False, terrain=None, state=None):
        """Read the complete next slice before changing or entering it."""
        home, stand = step.origin, step.landing
        x, y, z = stand
        dx, dz = x - home[0], z - home[2]
        if (abs(dx) + abs(dz) != 1 or abs(y - home[1]) > 1 or unsafe_destination(snap, stand, probe=self.probe)
                or not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged")):
            return None
        edits = dict(state.edits) if state else {}
        if terrain is None and (home != cell(snap.pos)
                                or not (await self.probe.floor_check(snap, home, renewed=renewed)).safe):
            return None

        async def read(point):
            if terrain is not None:
                return await terrain.block(point, edits)
            return await self.probe.block(snap, point, renewed=renewed)

        # The swept volume includes the old head height on a descent and the jump on an ascent.
        top = max(home[1], y) + 1
        body = [(x, level, z) for level in range(top, y - 1, -1)]
        lateral = ((dz, -dx), (-dz, dx))
        sides = [(x + sx, level, z + sz) for level in range(y, top + 1) for sx, sz in lateral]
        floor = (x, y - 1, z)
        roofs = [(x, top + 1, z)]
        if y > home[1]:
            hx, _, hz = home
            body.append((hx, top, hz))
            roofs.append((hx, top + 1, hz))
            sides.extend((hx + sx, top, hz + sz) for sx, sz in (*lateral, (-dx, -dz)))
        cap = [(x + dx, level, z + dz) for level in range(y, top + 1)]
        shell = [floor, *sides, *roofs, *cap]
        points = [*shell, *body]
        if not all(self.probe.inside(snap, point, 1) for point in points):
            return None
        blocks = await asyncio.gather(*(read(point) for point in points))
        data = dict(zip(points, blocks))
        names = {point: block.get("name") for point, block in data.items()}
        if any(not name or name in HAZARDS or (wet_block(data[point]) and name not in WATER)
               for point, name in names.items()):
            return None
        rock = STAIR_BLOCKS | MINE_ORES.keys() | FALLING_BLOCKS
        if any(names[point] not in PASSABLE | WATER | rock for point in body):
            return None
        walked_air = {(a, b + height, c) for a, b, c in self.probe.walked for height in (0, 1)}
        opened = self.passage_air | (state.opened if state else frozenset())
        protected = opened | walked_air
        # A checked passage can share a side with the new slice. Its interior is never a floor or roof.
        if any(point in protected for point in (floor, *roofs)):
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
        required.extend(point for point in body if wet_block(data[point]))
        if any(point in protected or names[point] not in AIR | WATER for point in required):
            return None
        order = []
        if required:
            # If the lower floor is suspended, a temporary block against the old floor
            # can also anchor the walls. It is opened only after the shell is complete.
            # Extend the brace from the bottom up only if the existing shell has no usable anchor.
            braces = [point for point in reversed(body) if point not in protected and names[point] in AIR]
            possible = [*required, *braces]
            if terrain is None:
                anchors = (self.probe.placement_anchor(snap, p, renewed=renewed) for p in possible)
            else:
                anchors = (terrain.anchor(p, edits, solid_ground) for p in possible)
            anchored = await asyncio.gather(*anchors)
            reachable = {point for point, exists in zip(possible, anchored) if exists}
            while required:
                point = next((p for p in required if p in reachable), None)
                if point is None:
                    point = next((p for p in braces if p in reachable and p not in order), None)
                    if point is None:
                        return None
                else:
                    required.remove(point)
                order.append(point)
                reachable.update(p for p in possible if math.dist(p, point) == 1)
            point = order[0]
            part = ("底板" if point == floor else "顶板" if point in roofs else
                    "前端封墙" if point in cap else "侧壁" if point in sides else
                    "排水填块" if wet_block(data[point]) else "临时支撑")
            if terrain is None:
                return step, "place", point, part, len(order)
        if terrain is not None:
            cuts = tuple((point, names[point]) for point in body if names[point] not in PASSABLE or point in order)
            return tuple(order), cuts, frozenset(body)
        for point in body:
            if names[point] not in PASSABLE:
                return step, "dig", point, names[point], 0
        return step, "move_to", stand, "", 0

    async def continue_mining_passage(self, snap, inventory, bag, *, step=None):
        previous = self.mining_passage
        step = step or previous
        if step is None:
            return None
        work = await self.passage_work(snap, step)
        if work is None:
            if step == previous:
                self.mining_passage = None
            return None
        step, name, point, detail, needed = work
        if self.probe.deferred(name, point):
            self.probe.defer("mining_passage", step.landing)
            if previous and previous.landing == step.landing:
                self.mining_passage = None
            return None
        if name == "place":
            if sum(bag[block] for block in BRIDGE_BLOCKS) < needed:
                self.blocked_reason = f"贯通下一段还需要 {needed} 块搭路材料"
                return None
            material = next(block for block in BRIDGE_BLOCKS if bag[block])
            if not wood_dig_in_reach(snap.pos, point) or eye_distance(snap, point) > 4.1:
                return None
            action = Action("place", {"item": material, "pos": list(point)}, f"搭建贯通矿道：{detail}",
                            "mining_passage", material, evidence=point)
        elif name == "dig":
            action = await self.dry_cut(snap, inventory, bag, point, detail, "开出封闭矿道的通行空间")
        else:
            action = move(point, PASSAGE_ENTRY)
        if action:
            self.mining_passage = step
            self.passage_rooms.add(step.origin)
            if self.mining_route:
                _, _, route, target = self.mining_route
                edge = route.steps[0]
                if edge.kind == "passage" and edge.state.point == step.landing:
                    action = self.routed_action(action, step.origin, edge, route, target)
        return action

    def record_passage_action(self, action, start):
        point = tuple(action.evidence)
        if action.name == "move_to" and action.summary == PASSAGE_ENTRY and start and point:
            home = cell(start)
            self.passage_rooms.update((home, point))
            self.passage_links.setdefault(home, set()).add(point)
            self.passage_links.setdefault(point, set()).add(home)
            top = max(home[1], point[1]) + 1
            old_top = top if point[1] > home[1] else home[1] + 1
            for (x, y, z), clearance in ((home, old_top), (point, top)):
                self.passage_air.update((x, level, z) for level in range(y, clearance + 1))
            if self.mining_passage and self.mining_passage.landing == point:
                self.mining_passage = None
        elif action.verify == "mining_passage" and point in self.passage_air:
            self.passage_fills[point] = action.item
        elif action.name == "dig":
            self.passage_fills.pop(point, None)

    def passage_walk_allowed(self, home, point):
        return (home not in self.passage_rooms or home == point
                or point in self.passage_links.get(home, ()))

    async def passage_ore_face(self, snap, point, *, renewed=False):
        home = cell(snap.pos)
        if home not in self.passage_rooms:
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
        if (step := self.mining_passage) and step.origin == home and step.contains_body(point):
            return await self.passage_precheck(snap, "dig", point)
        faces = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y - 1, z), (x, y + 1, z)]
        blocks = await asyncio.gather(*(self.probe.block(snap, p, renewed=renewed) for p in faces))
        return all(not wet_block(block) and (solid_ground(block.get("name"))
                   or (block.get("name") in PASSABLE and p in self.passage_air))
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
                                      "target": target, "goal": route.goal, "cost": route.cost,
                                      "reason": route.reason, "waypoints": waypoints})

    async def return_toward_vein(self, snap, inventory, bag, target):
        return await self.plan_mining_approach(snap, inventory, bag, (target,), extend=False)

    async def passage_precheck(self, snap, name, point):
        if not self.mining_passage:
            return False
        work = await self.passage_work(snap, self.mining_passage, renewed=True)
        return bool(work and (name, point) == work[1:3])

    async def build_mining_passage(self, snap, inventory, bag, toward, *, cut_supported=True):
        return await self.plan_mining_approach(snap, inventory, bag, (toward,), cut_supported=cut_supported)

    async def plan_mining_approach(self, snap, inventory, bag, targets, *, extend=True, cut_supported=True):
        home = cell(snap.pos)
        if not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        targets = tuple(sorted(set(targets)))
        terrain = Terrain(self.probe, snap)
        materials = sum(bag.get(block, 0) for block in BRIDGE_BLOCKS)
        available_picks = {n for n in PICKS if bag.get(n, 0)}
        available_picks.update(slot.get("name") for slot in (inventory.get("held") or {}, inventory.get("offhand") or {}))
        goals = {point for x, y, z in targets for dx, dz in CARDINAL for dy in (0, -1, 1)
                 if (point := (x + dx, y + dy, z + dz)) != home}
        goals.update(targets)
        shortage = None
        reached = {}

        async def accepts(state):
            for ore in targets:
                if (ore == state.point or ore == (state.point[0], state.point[1] - 1, state.point[2])
                        or math.dist(stand_position(state.point), ore) > 3.75):
                    continue
                edits = dict(state.edits)
                if (await terrain.block(ore, edits)).get("name") not in MINE_ORES:
                    continue
                x, y, z = state.point
                eye = (x + 0.5, y + 1.62, z + 0.5)
                center = tuple(n + .5 for n in ore)
                if math.dist(eye, center) > 4.1:
                    continue
                if not all(dry_air(b) for b in await terrain.read(tuple(ray_cells(eye, center)), edits)):
                    continue
                if not state.edits:
                    projected = replace(snap, status={**snap.status, "pos": stand_position(state.point)})
                    if not (await self.passage_ore_face(projected, ore)
                            and await self.safe_ore_face(projected, ore, origin=stand_position(state.point))):
                        continue
                else:
                    ox, oy, oz = ore
                    faces = [(ox + dx, oy, oz + dz) for dx, dz in CARDINAL] + [(ox, oy - 1, oz), (ox, oy + 1, oz)]
                    blocks = await terrain.read(faces, edits)
                    if any(wet_block(b) or (not solid_ground(b.get("name")) and
                           not (p in self.passage_air | state.opened and dry_air(b)))
                           for p, b in zip(faces, blocks)):
                        continue
                if not self.probe.deferred("dig", ore):
                    reached[state.point] = ore
                    return True
            return False

        async def neighbors(state, only=None):
            nonlocal shortage
            origin = state.point
            edits = dict(state.edits)
            x, y, z = origin
            linked = self.passage_links.get(origin, ())
            possible = set(linked)
            if extend and state.sections < 2:
                possible.update((x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, -1, 1))
            if only is not None:
                possible.intersection_update((only,))
            for landing in sorted(possible, key=lambda p: (p not in linked,
                                                            min(math.dist(p, goal) for goal in targets), p)):
                if (max(abs(landing[0] - home[0]), abs(landing[2] - home[2])) > HORIZONTAL_RANGE
                        or abs(landing[1] - home[1]) > 8 or unsafe_destination(snap, landing, probe=self.probe)
                        or not self.probe.inside(snap, landing, 1)):
                    continue
                cost = WALK_COST if landing[1] == y else STEP_COST
                if landing in linked:
                    body = await terrain.step(origin, landing, edits)
                    if body is None:
                        continue
                    plugs = tuple((p, b.get("name")) for p, b in zip(opening_cells(origin, landing), body) if not dry_air(b))
                    if any(not name or name != self.passage_fills.get(p) for p, name in plugs):
                        continue
                    kind = "repair" if plugs else "walk"
                    if self.probe.deferred("route_edge", edge_key(origin, landing, kind)):
                        continue
                    if origin == home:
                        if not plugs and self.probe.deferred("move_to", landing):
                            continue
                        if plugs and not await self.passage_ore_face(snap, plugs[0][0]):
                            continue
                    next_edits = {**edits, **dict.fromkeys((p for p, _ in plugs), "air")}
                    next_state = replace(state, point=landing, edits=frozenset(next_edits.items()))
                    yield Edge(next_state, kind, cost + DIG_COST * len(plugs), len(plugs), plugs)
                    continue
                if (self.probe.deferred("route_edge", edge_key(origin, landing, "passage"))
                        or self.probe.deferred("mining_passage", landing)):
                    continue
                if not cut_supported and origin == home and y == landing[1]:
                    site = await self.probe.floor_check(snap, landing)
                    if solid_ground(site.cells[0]) and all(name in STAIR_BLOCKS | MINE_ORES.keys()
                                                           for name in site.cells[1:]):
                        continue
                step = MiningPassage(origin, landing)
                preview = await self.passage_work(snap, step, terrain=terrain, state=state)
                if preview is None:
                    continue
                places, cuts, opened = preview
                if origin == home:
                    first = ("place", places[0]) if places else ("dig", cuts[0][0]) if cuts else ("move_to", landing)
                    if self.probe.deferred(*first):
                        continue
                if state.materials + len(places) > materials:
                    shortage = min(shortage or len(places), len(places))
                    continue
                if any((tier := MINE_ORES.get(name, (None, 1 if name in STAIR_ROCK else 0))[1])
                       and not available_picks.intersection(pick_choices(tier)) for _, name in cuts):
                    continue
                next_edits = {**edits, **dict.fromkeys(places, "cobblestone"), **dict.fromkeys(opened, "air")}
                next_state = SearchState(landing, frozenset(next_edits.items()), state.opened | opened,
                                         state.sections + 1, state.materials + len(places))
                changes = len(places) + len(cuts)
                yield Edge(next_state, "passage", cost + len(places) * PLACE_COST + len(cuts) * DIG_COST, changes)

        signature = snap.scope, self.probe.block_revision, targets, extend, cut_supported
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
                    if edge.kind == next_edge.kind:
                        route = replace(previous, steps=remaining, cost=previous.cost - sum(e.cost for e in completed))
                        selected = prior_target
                        break
        if route is None:
            route = await search(home, goals, neighbors, accepts, allow_progress=True,
                                 progress_goals=targets, allow_passage_plateau=extend)
        if route is None:
            self.mining_route = None
            if shortage:
                self.passage_material_shortage = True
                self.blocked_reason = f"贯通下一段还需要 {shortage} 块搭路材料"
            return None
        selected = selected or reached.get(route.goal) or min(targets, key=lambda ore: lower_bound(route.goal, ore))
        self.mining_route = signature, home, route, selected
        edge = route.steps[0]
        landing = edge.state.point
        if edge.kind == "passage":
            action = await self.continue_mining_passage(snap, inventory, bag, step=MiningPassage(home, landing))
        elif edge.kind == "repair":
            point, name = edge.work[0]
            action = await self.dry_cut(snap, inventory, bag, point, name, "清理误填的已通矿道")
        else:
            action = move(landing, "沿原矿道返回待采矿脉")
        return self.routed_action(action, home, edge, route, selected)

    async def seal_ore_water(self, snap, bag, ore):
        material = next((name for name in BRIDGE_BLOCKS if bag[name]), None)
        if material is None or math.dist(snap.pos, ore) > 3.75:
            return None
        x, y, z = ore
        neighbors = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y + 1, z), (x, y - 1, z)]
        blocks = await asyncio.gather(*(self.probe.block(snap, p) for p in neighbors))
        if not any(block.get("name") in PASSABLE for block in blocks):
            return None
        if any(not block.get("name") or block["name"] in HAZARDS for block in blocks):
            return None
        for p, block in zip(neighbors, blocks):
            if (block.get("name") == "water" and not self.probe.deferred("place", p)
                    and await self.mining_seal_allowed(snap, p)):
                return Action("place", {"item": material, "pos": list(p)}, "封住矿面旁的进水格",
                              "mining_seal", material, evidence=p)
        return None

    async def descend(self, snap, inventory, bag, *, item="raw_iron", toward=None):
        x, y, z = cell(snap.pos)
        if not snap.status.get("on_ground"):
            return None
        if toward and self.mining_passage:
            if action := await self.continue_mining_passage(snap, inventory, bag):
                return action
        if item == "@stone" and (preparation := await self.prepare_mining_wood(snap, inventory, bag)):
            return preparation
        if self.detour_heading and self.detour_heading[0] != y:
            self.detour_heading = None
        dig_route_ores = self.buried_routes or item == "diamond"
        ores = GATHER[item][0] if dig_route_ores else set()
        if self.buried_routes and self.enclosed_mining and bag["coal"] < MINING_COAL_RESERVE:
            ores = ores | GATHER["coal"][0]
        excavatable = STAIR_BLOCKS | MINE_ORES.keys() if dig_route_ores else STAIR_BLOCKS
        collect_stone = item == "@stone"
        home = (x, y, z)
        preferred = None
        if collect_stone and self.stone_step:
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
            if (not self.probe.inside(snap, point, 1) or not self.probe.waypoint_available(snap, point)
                    or self.probe.deferred("blocked_mining_pocket", point)):
                continue
            if self.enclosed_mining and self.mining_crowded(snap, point):
                continue
            site = await self.probe.floor_check(snap, point)
            below_support = await self.probe.block(snap, (point[0], point[1] - 2, point[2]))
            if wet_block(below_support):
                continue
            entry = (point[0], y + 1, point[2])
            ceiling = (await self.probe.block(snap, entry)).get("name")
            if (site.safe and ceiling in PASSABLE and (not self.enclosed_mining
                    or (toward and not unsafe_destination(snap, point, probe=self.probe))
                    or await self.probe.covered_mining_stand(snap, point)
                    or await self.probe.surface_mining_step(snap, point))):
                stairs.append((1, point, point, None))
                continue
            if self.enclosed_mining and not (await self.probe.enclosed_mining_step(snap, point)
                                             or await self.probe.surface_mining_step(snap, point)):
                continue
            support, feet, head = site.cells
            if support not in excavatable or any(block not in PASSABLE | excavatable for block in (ceiling, head, feet)):
                continue
            # 迈出当前这一步时头仍在原高度，入口上方也要清出来。
            column = ((entry, ceiling), ((point[0], y, point[2]), head), (point, feet))
            for tile, block in column:
                if block in excavatable:
                    priority = await self.excavation_priority(snap, column, ores)
                    stairs.append((priority, point, tile, block))
                    break
        for _, landing, point, block in sorted(stairs, key=lambda option: (
                option[1] != preferred, option[0], math.dist(option[2], toward) if toward else 0)):
            action = (move(landing, "循有支撑的低处入口探路") if block is None else
                      await self.dry_cut(snap, inventory, bag, point, block, "开凿有支撑的下行台阶",
                                         collect_stone=collect_stone))
            if action:
                if collect_stone:
                    self.stone_step = (home, landing)
                return action
        if collect_stone:
            self.stone_step = None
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
                if (not self.probe.inside(snap, point, 1) or not self.probe.waypoint_available(snap, point)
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
                if site.safe and (not self.enclosed_mining or await self.probe.covered_mining_stand(snap, point)):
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
                action = (move(point, "沿干燥通道绕开下方空洞或水层") if block is None
                          else await self.dry_cut(snap, inventory, bag, point, block, "开凿干燥的绕行通道"))
                if action:
                    self.detour_heading = heading
                    return action
        self.blocked_reason = "没有可确认的干燥下行或绕行路线"
        if self.enclosed_mining:
            previous = [point for point in reversed(self.probe.walked)
                        if abs(point[1] - y) <= 1 and 0 < math.dist((x, y, z), point) <= 4
                        and not self.probe.deferred("blocked_mining_pocket", point)
                        and not unsafe_destination(snap, point, probe=self.probe)]
            if stand := await self.probe.dry_destination(snap, previous, returning=True):
                return move(stand, "沿走过的路退出不明洞穴边缘")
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

    async def dry_cut(self, snap, inventory, bag, point, block, description, *, collect_stone=False):
        if self.probe.deferred("dig", point) or eye_distance(snap, point) > 4.1:
            return None
        x, y, z = point
        adjacent = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y + 1, z)]
        blocks = await asyncio.gather(*(self.probe.block(snap, neighbor) for neighbor in adjacent))
        if any(not b.get("name") or b["name"] in HAZARDS or wet_block(b) for b in blocks):
            return None
        if blocks[-1]["name"] in {"sand", "red_sand", "gravel"}:
            return None
        drop, tier = MINE_ORES.get(block, ("", 1 if block in STAIR_ROCK else 0))
        tier = self.preferred_mining_tier(inventory, bag, tier)
        if collect_stone and block in STONE:
            drop = "@stone"
        if drop and not await self.safe_ore_face(snap, point):
            return None
        if self.controlled_collection and drop in MINERAL_DROPS and math.dist(snap.pos, point) > 4:
            return None
        held = (inventory.get("held") or {}).get("name")
        if tier and held not in pick_choices(tier):
            pick = next((name for name in pick_choices(tier) if bag[name]), None)
            if not pick:
                return self.restore_mining_pick(inventory, bag, tier)
            return Action("equip", {"item": pick, "slot": "hand"}, "装备开路用镐", "held", pick)
        summary = description
        if drop == "@stone":
            summary = f"{description}并收集石料"
        elif drop:
            summary = LABELS.get(drop, "采集矿物")
        return self.dig_action(point, block, drop, summary, stationary=cell(snap.pos) in self.passage_rooms)

    def dig_action(self, point, block, item, summary, *, stationary=False):
        # 由 Harness 为原木和矿物的掉落物选安全站位。
        verify = "dig"
        if self.controlled_collection or stationary:
            if item in LOGS:
                verify = "break_log"
            elif item in MINERAL_DROPS | PLANKS:
                verify = "break_ore"
        return Action("dig", {"pos": list(point), "collect": bool(item) and verify == "dig" and not stationary},
                      summary, verify, item, block=block, evidence=point)

    async def smelt(self, snap, inventory, bag, item, need, chain):
        material = SMELTS[item]
        wanted = max(sorted(LOGS), key=lambda name: bag[name]) if material == "@log" else material
        batch = min(need, 8) if item == "iron_ingot" else 1
        fuel = next((name for name in FUELS if bag[name] and name != wanted), None)
        furnace = await self.station(snap, inventory, bag, "furnace")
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
        sections = (view[1].get("sections") or {}) if view else {}
        far = not await self.work_block_reachable(snap, furnace)
        if (view or far) and bag[wanted] < batch and not (sections.get("input") or sections.get("output")):
            return await self.need(snap, inventory, bag, material, batch, chain)
        if (view and not fuel and not any(sections.get(slot) for slot in ("input", "fuel", "output"))
                and (view[1].get("info") or {}).get("burning") is not True):
            return await self.smelting_fuel(snap, inventory, bag, chain)
        if far:
            return await self.move_toward(snap, furnace, "走近熔炉", work_block=True)
        target = {"pos": list(furnace)}
        if not view or time.monotonic() - view[0] > 3:
            return Action("window/view", {"target": target}, "查看熔炉", "window", evidence=furnace)
        data = view[1]
        output = sections.get("output") or []
        if output:
            product = output[0].get("name")
            if product == item or (item == "iron_ingot" and product == "charcoal"):
                return Action("window/act", {"target": target, "ops": [{"op": "take", "from": "output"}]},
                              "取出熔炼产物", "gain", product, evidence=furnace)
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
            return await self.need(snap, inventory, bag, material, need, chain)
        burning = (data.get("info") or {}).get("burning") is True
        if not burning and not sections.get("fuel"):
            if fuel and fuel not in {"coal", "charcoal"}:
                if coal := await self.gather(snap, inventory, bag, "coal", local_only=True):
                    return coal
            if not fuel:
                return await self.smelting_fuel(snap, inventory, bag, chain)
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
            self.waiting_for_furnace = True
            self.blocked_reason = "等待熔炉完成熔炼"
            return None
        return await self.need(snap, inventory, bag, material, need, chain)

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
        result = await self.api.observe("get_entities", {"types": list(ANIMALS), "radius": 10})
        for animal in result.get("entities", ()):
            name, ident = animal.get("name"), animal.get("id")
            pos = position(animal.get("pos"))
            if (name not in ANIMALS or type(ident) is not int or not pos
                    or not self.probe.inside(snap, pos, 2) or self.probe.deferred("attack", ident)):
                continue
            if math.dist(snap.pos, pos) > 3:
                if action := await self.move_toward(snap, cell(pos), "沿安全路点靠近食物来源"):
                    return action
                continue
            chase = not self.allow_pickup
            return Action("attack", {"entity_id": ident, "max_hits": 4, "timeout": 3500,
                                     "stop_on": ["hurt", "death"], "chase": chase, "feedback": True},
                          "补充食物", "gain" if chase else "combat", ANIMALS[name],
                          evidence=cell(pos), target_entity=ident)
        return None


def action_key(action):
    if action.verify == "defensive_hit" or (action.name == "attack" and action.target_entity is not None):
        return action.target_entity
    return tuple(action.evidence) if action.evidence else action.item or action.name
