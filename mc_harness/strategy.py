import asyncio
import math
import time
from dataclasses import asdict, dataclass, field, replace

from .api import GameError
from .probe import (
    AIR, CARDINAL, FLOORS, HAZARDS, PASSABLE, PLACEMENT_OFFSETS, STONE, WATER, WAYPOINT_RANGE,
    solid_ground, wet_block,
)
from .safety import crowded_mining_area, nearby_threats, threat_reach, unsafe_destination
from .world import cell, count_items, position, stand_position

WOODS = ("oak", "birch", "spruce", "jungle", "acacia", "dark_oak", "mangrove", "cherry", "pale_oak")
LOGS = {wood + "_log" for wood in WOODS}
STAIR_EARTH = {"grass_block", "dirt", "coarse_dirt", "rooted_dirt", "podzol"}
STAIR_ROCK = STONE | {"andesite", "diorite", "granite", "tuff", "calcite", "sandstone"}
STAIR_BLOCKS = STAIR_EARTH | STAIR_ROCK
MINING_WOOD_RESERVE = 12
MINING_COAL_RESERVE = 2
FUELS = {"coal": 8, "charcoal": 8, **{wood + "_planks": 1.5 for wood in WOODS}}
FOOD = ("cooked_beef", "cooked_porkchop", "cooked_mutton", "cooked_chicken",
        "baked_potato", "bread", "cooked_cod", "cooked_salmon", "apple", "carrot",
        "potato", "beef", "porkchop", "mutton", "cod", "salmon", "sweet_berries")
ANIMALS = {"cow": "beef", "pig": "porkchop", "sheep": "mutton"}
SMELTS = {"iron_ingot": "raw_iron", "charcoal": "@log", "cooked_beef": "beef",
          "cooked_porkchop": "porkchop", "cooked_mutton": "mutton"}
PICKS = ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe")
PICK_DURABILITY = dict(zip(PICKS, (59, 131, 250, 1561, 2031)))
RECIPES = {
    **{wood + "_planks": (4, {wood + "_log": 1}, False) for wood in WOODS},
    "stick": (4, {"@planks": 2}, False),
    "crafting_table": (1, {"@planks": 4}, False),
    "wooden_pickaxe": (1, {"@planks": 3, "stick": 2}, True),
    "stone_pickaxe": (1, {"@stone": 3, "stick": 2}, True),
    "stone_sword": (1, {"@stone": 2, "stick": 1}, True),
    "furnace": (1, {"@stone": 8}, True),
    "iron_pickaxe": (1, {"iron_ingot": 3, "stick": 2}, True),
    "iron_boots": (1, {"iron_ingot": 4}, True),
    "diamond_chestplate": (1, {"diamond": 8}, True),
    "torch": (4, {"@coal": 1, "stick": 1}, False),
    "shield": (1, {"@planks": 6, "iron_ingot": 1}, True),
    "bread": (1, {"wheat": 3}, True),
}
GATHER = {
    **{log: ({log}, 0) for log in LOGS},
    "@log": (LOGS, 0),
    "@stone": (STONE, 1),
    "raw_iron": ({"iron_ore", "deepslate_iron_ore"}, 2),
    "coal": ({"coal_ore", "deepslate_coal_ore"}, 1),
    "diamond": ({"diamond_ore", "deepslate_diamond_ore"}, 3),
    "wheat": ({"wheat"}, 0),
}
MINE_ORES = {name: (item, GATHER[item][1])
             for item in ("raw_iron", "coal", "diamond") for name in GATHER[item][0]}
MINE_ORES.update({name: ("raw_copper", 2) for name in ("copper_ore", "deepslate_copper_ore")})
ROUTES = {
    "minecraft:story/mine_stone": ("@stone", 1, 4),
    "minecraft:story/upgrade_tools": ("stone_pickaxe", 1, 8),
    "minecraft:story/smelt_iron": ("iron_ingot", 1, 12),
    "minecraft:story/iron_tools": ("iron_pickaxe", 1, 15),
    "minecraft:story/obtain_armor": ("iron_boots", 1, 17),
    "minecraft:story/mine_diamond": ("diamond", 1, 28),
    "minecraft:story/shiny_gear": ("diamond_chestplate", 1, 65),
}
LABELS = {"@log": "采木", "@stone": "采石", "raw_iron": "采铁", "coal": "采煤",
          "diamond": "采钻石", "stick": "制作木棍", "crafting_table": "制作工作台",
          "furnace": "制作熔炉", "wooden_pickaxe": "制作木镐", "stone_pickaxe": "制作石镐",
          "iron_pickaxe": "制作铁镐", "iron_ingot": "熔炼铁锭", "iron_boots": "制作铁靴"}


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

    def serialize(self):
        return asdict(self)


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
    return bag.get(item, 0)


def eye_distance(snap, point):
    x, y, z = snap.pos
    return math.dist((x, y + 1.62, z), tuple(n + 0.5 for n in point))


def worn_pick(item):
    limit = PICK_DURABILITY.get(item.get("name"))
    used = item.get("durability_used", 0)
    return limit is not None and type(used) is int and limit - used <= max(8, limit // 5)


def move(point, description, *, emergency=False):
    x, y, z = stand_position(point)
    args = {"x": x, "y": y, "z": z, "range": WAYPOINT_RANGE}
    if emergency:
        args["stop_on"] = []
        args["timeout"] = 2000
    return Action("move_to", args, description, "move", emergency=emergency, evidence=tuple(point))


class Strategy:
    def __init__(self, api, probe, *, allow_pickup=True, buried_routes=False, enclosed_mining=False):
        self.api = api
        self.probe = probe
        self.allow_pickup = allow_pickup
        self.buried_routes = buried_routes
        self.enclosed_mining = enclosed_mining
        self.furnaces = {}
        self.placed_stations = {}
        self.used_stations = set()
        self.scope = None
        self.tunnel_anchor = None
        self.mining_wood_ready = False
        self.pickaxe_swap = None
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
            self.mining_wood_ready = False
            self.pickaxe_swap = None

    async def candidates(self, snap, inventory, completed, scores, *, goal=None, advancement=None,
                         elapsed=0, remaining=28800, compare_mining_targets=False):
        self.enter(snap)
        self.blocked_reason = None
        self.waiting_for_furnace = False
        self.mining_route_blocked = False
        bag = count_items(inventory)
        if supply := await self.supplies(snap, inventory, bag):
            return [Candidate("补给", supply, 1000)]
        spare = await self.prepare_spare_pickaxe(snap, inventory, bag, goal)
        if spare and not self.probe.deferred(spare.name, action_key(spare)):
            return [Candidate("预备替换镐", spare, 1000)]
        if goal:
            route = [(goal, goal, 1, 1)]
        else:
            route = [(aid, item, quantity, cost) for aid, (item, quantity, cost) in ROUTES.items()
                     if (aid == advancement if advancement else aid not in completed and aid in scores)]
        available = []
        for objective, item, quantity, cost in route:
            points = scores.get(objective, 1)
            missing = max(0, quantity - stock(bag, item))
            if not missing or (not goal and remaining < cost * 4):
                continue
            # 开局优先保证工具链，后段利用已获得的材料。
            effective = max(1, cost * (0.45 + 0.55 * missing / quantity))
            if elapsed < 1800 and not bag.get("iron_pickaxe") and item in {"diamond", "diamond_chestplate"}:
                effective *= 8
            available.append((points / effective, objective, item, quantity))
        result = []
        for rank, objective, item, quantity in sorted(available, reverse=True):
            action = await self.need(snap, inventory, bag, item, quantity)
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
        if len(result) == 1 and result[0].action.name == "move_to":
            if reclaim := await self.reclaim_station(snap, inventory, result[0].action.evidence):
                result[0] = replace(result[0], action=reclaim)
        if compare_mining_targets and len(result) == 1:
            return await self.mining_choices(snap, result[0])
        return result

    async def prepare_spare_pickaxe(self, snap, inventory, bag, goal):
        held = inventory.get("held") or {}
        offhand = inventory.get("offhand") or {}
        picks = [item for item in inventory.get("items") or () if item.get("name") in PICKS]
        if self.pickaxe_swap:
            name = self.pickaxe_swap
            first = next((item for item in picks if item["name"] == name), None)
            if offhand.get("name") == name and worn_pick(offhand) and first and not worn_pick(first):
                return Action("equip", {"item": name, "slot": "hand"},
                              "换上同型号的备用镐", "fresh_pick", name)
            self.pickaxe_swap = None

        name = held.get("name")
        if worn_pick(held):
            same = [item for item in picks if item["name"] == name]
            if same and any(not worn_pick(item) for item in same):
                if not worn_pick(same[0]):
                    return Action("equip", {"item": name, "slot": "hand"},
                                  "换上同型号的备用镐", "fresh_pick", name)
                if not offhand:
                    return Action("equip", {"item": name, "slot": "off-hand"},
                                  "将磨损的镐移到副手，为更换腾位", "park_pick", name)
            elif name in RECIPES:
                if (name == "stone_pickaxe" and goal in {"diamond", "diamond_chestplate"}
                        and not any(item["name"] in PICKS[2:] for item in picks)
                        and bag["iron_ingot"] and 2 <= bag["stick"] < 4
                        and stock(bag, "@planks") < 2 and not stock(bag, "@log")
                        and PICK_DURABILITY[name] - held.get("durability_used", 0) >= 8):
                    return None
                action = await self.need(snap, inventory, bag, name, bag[name] + 1)
                if action:
                    return replace(action, summary=f"耐久较低，准备备用镐，{action.summary}")

        diamond_tools = [item for item in picks if item["name"] in PICKS[2:]]
        if (goal in {"diamond", "diamond_chestplate"} and diamond_tools
                and all(worn_pick(item) for item in diamond_tools)):
            action = await self.need(snap, inventory, bag, "iron_pickaxe", bag["iron_pickaxe"] + 1)
            if action:
                return replace(action, summary=f"耐久较低，提前补铁镐，{action.summary}")
        return None

    async def mining_choices(self, snap, primary):
        action = primary.action
        if action.name != "dig" or not action.item:
            return [primary]
        hits = self.probe.recent_visible(snap, action.block)

        x, y, z = cell(snap.pos)
        support = (x, y - 1, z)
        points = [action.evidence]
        for _, point in hits:
            if (point in (action.evidence, support) or eye_distance(snap, point) > 4.1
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
            if bag["wheat"] >= 3:
                return await self.need(snap, inventory, bag, "bread", 1)
            action = await self.gather(snap, inventory, bag, "wheat")
            if action:
                return action
            return await self.hunt(snap)
        return None

    async def recover(self, snap, inventory, reason):
        bag = count_items(inventory)
        status = snap.status
        if status.get("submerged"):
            return Action("control", {"jump": True, "ms": 450, "stop_on": []},
                          "尝试上浮", "control", emergency=True)
        if reason == "附近有敌对生物":
            ranked = nearby_threats(snap)
            if not ranked:
                return None
            hostile = ranked[0][-1]
            threats = [(coord, threat_reach(snap, mob.get("name"))) for _, _, _, mob in ranked
                       if (coord := position(mob.get("pos"))) is not None]
            if threats and (action := await self.retreat_from_hostiles(snap, threats)):
                return action
            foe = position(hostile.get("pos"))
            if foe:
                if (len(ranked) == 1 and not snap.status.get("in_water") and snap.status.get("health", 0) >= 12
                        and hostile.get("name") not in {"creeper", "warden", "ender_dragon", "wither"}
                        and type(hostile.get("id")) is int
                        and math.dist(snap.pos, foe) <= 3.1 and self.probe.inside(snap, foe, 2)):
                    weapon = next((name for name in ("diamond_sword", "iron_sword", "stone_sword",
                                                      "iron_axe", "stone_axe") if bag[name]), None)
                    held = (inventory.get("held") or {}).get("name")
                    if weapon and held != weapon:
                        return Action("equip", {"item": weapon, "slot": "hand"}, "装备近身防御武器",
                                      "held", weapon, emergency=True)
                    if weapon or held in PICKS[1:]:
                        return Action("attack", {"entity_id": hostile["id"], "max_hits": 1, "timeout": 1200},
                                      "短时近身防御", "combat", emergency=True, evidence=cell(foe))
                if bag["shield"] and type(hostile.get("id")) is int and self.probe.inside(snap, foe, 2):
                    return Action("use_item", {"item": "shield", "target": {"entity_id": hostile["id"]},
                                               "ms": 750, "stop_on": []},
                                  "无安全退路，短时举盾防御", "shield", "shield", emergency=True)
        else:
            border = self.probe.bounds.get(snap.scope[2])
            target = (border.x, snap.pos[1], border.z) if border else cell(snap.pos)
            point = await self.probe.approach(snap, target, retreat=True)
            if point:
                return move(point, "撤离危险地面", emergency=True)
            if reason == "受伤" and status.get("food", 20) < 20:
                for name in FOOD:
                    if bag[name]:
                        return Action("use_item", {"item": name, "timeout": 2500}, "受伤后进食",
                                      "food", name, emergency=True)
        return None

    async def retreat_from_hostiles(self, snap, threats):
        home = cell(snap.pos)
        walked = set(self.probe.walked)
        nearby = {(home[0] + dx, home[1] + dy, home[2] + dz)
                  for dx, dz in CARDINAL for dy in (0, 1, -1)}
        nearby.update(point for point in walked if math.dist(home, point) <= 4)
        straight = {}
        if snap.status.get("health", 20) <= 16 and snap.status.get("on_ground"):
            for dx, dz in CARDINAL:
                path = tuple((home[0] + step * dx, home[1], home[2] + step * dz) for step in range(1, 5))
                for count in (2, 3, 4):
                    straight[path[count - 1]] = path[:count]
            nearby.update(straight)

        def clearance(pos):
            return min(math.dist(pos, foe) - reach for foe, reach in threats)

        current = clearance(snap.pos)
        candidates = []
        for point in nearby:
            if point[1] < home[1] and point not in walked:
                continue
            if not self.probe.waypoint_available(snap, point, retreat=True):
                continue
            gain = clearance(stand_position(point)) - current
            if gain >= 0.15:
                path = straight.get(point, (point,))
                if any(clearance(stand_position(step)) < current + 0.15 for step in path):
                    continue
                fresh = not any(self.probe.deferred("avoid_return", step) for step in path)
                candidates.append((fresh, gain + (0.75 if point in walked else 0), point))
        for _, _, point in sorted(candidates, reverse=True):
            path = straight.get(point, (point,))
            ground = await asyncio.gather(*(self.probe.floor_check(snap, step) for step in path))
            if not all(site.safe for site in ground):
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
                return await self.gather(snap, inventory, bag, "@log")
            return await self.need(snap, inventory, bag, selected, bag[selected] + quantity - have, chain)
        if item == "@coal":
            return await self.gather(snap, inventory, bag, "coal")
        if item == "cobblestone":
            return await self.gather(snap, inventory, bag, "@stone")
        if item in GATHER:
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
            station = await self.station(snap, inventory, bag, "crafting_table")
            if isinstance(station, Action):
                return station
            if not station:
                return await self.need(snap, inventory, bag, "crafting_table", 1, chain)
            if eye_distance(snap, station) > 4:
                return await self.move_toward(snap, station, "走近工作台")
        return Action("craft", {"item": item, "count": items * output},
                      LABELS.get(item, "合成物品"), "gain", item, items * output, evidence=station or ())

    async def station(self, snap, inventory, bag, name):
        hits = await self.probe.visible(snap, {name})
        for _, point in hits:
            if not self.probe.deferred("approach", point):
                return point
        if not bag[name]:
            return None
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

    async def reclaim_station(self, snap, inventory, destination):
        if not destination or inventory.get("empty_slots") == 0:
            return None
        x, y, z = stand_position(destination)
        next_eye = x, y + 1.62, z
        for point in sorted(self.used_stations, key=lambda point: eye_distance(snap, point)):
            name = self.placed_stations[point]
            center = tuple(axis + 0.5 for axis in point)
            if (eye_distance(snap, point) > 4 or math.dist(next_eye, center) <= 4
                    or self.probe.deferred("dig", point)):
                continue
            if name == "furnace":
                view = self.furnaces.get(point)
                if not view or time.monotonic() - view[0] > 3:
                    continue
                data = view[1]
                sections = data.get("sections") or {}
                if ((data.get("info") or {}).get("burning") is not False
                        or any(sections.get(slot) != [] for slot in ("input", "fuel", "output"))):
                    continue
            if await self.safe_ore_face(snap, point):
                label = "工作台" if name == "crafting_table" else "熔炉"
                return Action("dig", {"pos": list(point), "collect": True}, f"离开前回收自用{label}",
                              "dig", name, block=name, evidence=point)
        return None

    async def move_toward(self, snap, point, label, *, avoid=()):
        if not self.probe.deferred("approach", point):
            route = await self.probe.approach(snap, point, avoid=avoid)
            if route is not None and not self.probe.deferred("move_to", route):
                return move(route, label)
            self.probe.defer("approach", point)
        return None

    async def gather(self, snap, inventory, bag, item, *, pick_up=True, local_only=False):
        types, tier = GATHER[item]
        if self.allow_pickup and pick_up and not local_only:
            pickup = await self.pickup(snap, item)
            if pickup:
                return pickup
        if tier and not any(bag[name] for name in PICKS[tier - 1:]):
            if local_only:
                return None
            return await self.need(snap, inventory, bag, PICKS[tier - 1], 1, (item,))
        seek_coal = (self.enclosed_mining and item in {"raw_iron", "diamond"}
                     and bag["coal"] < MINING_COAL_RESERVE)
        scan_types = types | GATHER["coal"][0] if seek_coal else types
        mineral = item in {"raw_iron", "diamond", "coal"}
        if mineral and self.probe.cube_batch:
            if local_only:
                hits = [hit for name in scan_types for hit in self.probe.recent_visible(snap, name)]
                hits.sort(key=lambda hit: eye_distance(snap, hit[1]))
            else:
                hits = await self.probe.ore_candidates(snap, scan_types)
        elif item == "@stone" and self.probe.cube_batch:
            hits = self.probe.mineral_hits(snap, scan_types)
        else:
            hits = await self.probe.visible(snap, scan_types, extra={"mature": True} if item == "wheat" else None)
        if seek_coal:
            hits.sort(key=lambda hit: hit[0] not in types)
        if self.enclosed_mining and (mineral or item == "@stone"):
            hits = [(name, point) for name, point in hits if not crowded_mining_area(snap, point)]
        distant = []
        for name, point in hits:
            if self.probe.deferred("dig", point) or self.probe.deferred("approach", point):
                continue
            if point == (cell(snap.pos)[0], cell(snap.pos)[1] - 1, cell(snap.pos)[2]):
                continue
            if eye_distance(snap, point) > 4.1:
                distant.append(point)
                continue
            if (name in MINE_ORES or (self.probe.cube_batch and name in STONE)) and not (
                    await self.safe_ore_face(snap, point)):
                continue
            collected, required_tier = (item, tier) if name in types else ("coal", GATHER["coal"][1])
            if required_tier:
                held = (inventory.get("held") or {}).get("name")
                if held not in PICKS[required_tier - 1:]:
                    pick = next(n for n in PICKS[required_tier - 1:] if bag[n])
                    return Action("equip", {"item": pick, "slot": "hand"}, "装备对应镐", "held", pick)
            expected = name if item == "@log" else collected
            return Action("dig", {"pos": list(point), "collect": True}, LABELS.get(collected, "采集材料"),
                          "dig", expected, block=name, evidence=point)
        if local_only:
            return None
        for point in distant:
            if item in ("raw_iron", "diamond", "coal"):
                if self.enclosed_mining:
                    continue
                if not await self.safe_ore_face(snap, point):
                    continue
                x, y, z = point
                stands = [(x + dx, y + dy, z + dz) for dy in (0, -1, 1) for dx, dz in CARDINAL]
                stands.sort(key=lambda stand: math.dist(stand_position(stand), snap.pos))
                if stand := await self.probe.dry_destination(snap, stands):
                    return self.path_to(stand, "寻路到干燥的矿面站位")
            avoid = tuple(self.probe.walked)[-4:] if item in {"raw_iron", "diamond", "coal"} else ()
            if action := await self.move_toward(snap, point, "走近已观察到的资源", avoid=avoid):
                return action
        if mineral:
            toward = next((point for name, point in hits if name in types), None) if self.probe.cube_batch else None
            if toward and self.probe.deferred("mining_target", toward):
                toward = next((point for name, point in hits if name in types
                               and not self.probe.deferred("mining_target", point)), None)
            return await self.tunnel(snap, inventory, bag, item, toward=toward)
        return None

    async def safe_ore_face(self, snap, point, *, exposed=True, renewed=False):
        x, y, z = point
        home = cell(snap.pos)
        if (point == (home[0], home[1] - 1, home[2]) or not snap.status.get("on_ground")
                or snap.status.get("in_water") or snap.status.get("submerged")
                or (self.enclosed_mining and crowded_mining_area(snap, point))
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
            not self.probe.cube_batch or await self.probe.clear_mining_face(snap, point))

    @staticmethod
    def path_to(point, description):
        # 观测确认站位，实际路径交给赛方 API 的 Mineflayer 寻路器。
        action = move(point, description)
        return replace(action, args={**action.args, "timeout": 5000})

    async def pickup(self, snap, item):
        try:
            result = await self.api.observe("get_entities", {"types": ["item"], "radius": 6})
        except GameError:
            return None
        for entity in result.get("entities", ()):
            stack = entity.get("item") or ""
            name, separator, count = stack.rpartition("x")
            pos = position(entity.get("pos"))
            if not (pos and separator and count.isdigit() and int(count) and stock({name: 1}, item)):
                continue
            point = cell(pos)
            if (self.enclosed_mining and item in {"raw_iron", "diamond", "coal"}
                    and point not in self.probe.walked):
                continue
            if (point != cell(snap.pos) and self.probe.inside(snap, point, 1)
                    and not self.probe.deferred("approach", point)):
                action = await self.move_toward(snap, point, "沿安全路点拾取掉落物")
                if action:
                    return action
        return None

    async def prepare_mining_wood(self, snap, inventory, bag):
        if self.mining_wood_ready or not self.enclosed_mining or not snap.status.get("on_ground"):
            return None
        if 4 * stock(bag, "@log") + stock(bag, "@planks") < MINING_WOOD_RESERVE:
            x, y, z = cell(snap.pos)
            overhead = (await self.probe.block(snap, (x, y + 3, z))).get("name") or ""
            if overhead in PASSABLE or overhead.endswith(("_leaves", "_log")):
                action = await self.gather(snap, inventory, bag, "@log", pick_up=False)
                if action:
                    return replace(action, summary=f"下矿前备木料，{action.summary}")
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
        if preparation := await self.prepare_mining_wood(snap, inventory, bag):
            return preparation
        # 只在已到达的相应高度扩展短巷。安全的地表探索负责寻找下行入口。
        level = -54 if item == "diamond" else 14
        if ((toward is None and home[1] > level + 8)
                or (toward and home[1] - toward[1] > 2)):
            action = await self.descend(snap, inventory, bag, item=item, toward=toward)
            if not action and toward:
                self.probe.defer("mining_target", toward)
            return action
        if toward is None and home[1] < level - 8:
            self.mining_route_blocked = self.enclosed_mining
            return None
        if not bag["torch"]:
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
        if bag["torch"] and int(distance) % 5 == 0:
            nearby = [(home[0] + dx, home[1], home[2] + dz)
                      for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1))]
            ground = [await self.probe.floor_check(snap, point) for point in nearby]
            if not any("torch" in node.cells or "wall_torch" in node.cells for node in ground):
                for node in ground:
                    if node.safe and node.cells[1] in AIR and not self.probe.deferred("place", node.target):
                        return Action("place", {"item": "torch", "pos": list(node.target)},
                                      "照亮短巷退路", "place", "torch", evidence=node.target)
        if int(distance) % 5 == 0 and distance >= 5:
            directions = ((0, 1), (0, -1), (1, 0))
        else:
            directions = ((1, 0), (0, 1), (0, -1))
        if toward:
            directions = sorted(CARDINAL, key=lambda offset: math.dist(
                (home[0] + offset[0], home[1], home[2] + offset[1]), toward))
        recent = tuple(self.probe.walked)[-4:]
        for dx, dz in directions:
            support = (home[0] + dx, home[1] - 1, home[2] + dz)
            here = (support[0], home[1], support[2])
            if self.enclosed_mining and (here in recent or crowded_mining_area(snap, here)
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
                    if pick not in PICKS:
                        selected = next((n for n in PICKS if bag[n]), None)
                        if selected:
                            return Action("equip", {"item": selected, "slot": "hand"}, "装备开巷用镐", "held", selected)
                        return None
                    return Action("dig", {"pos": list(point), "collect": True}, "开凿短支巷",
                                  "dig", block=name, evidence=point)
            if (await self.probe.floor_check(snap, here)).safe and not self.probe.deferred("move_to", here):
                return move(here, "沿已验明的巷道前进")
        if self.enclosed_mining:
            self.mining_route_blocked = True
            self.blocked_reason = "短支巷前方有洞穴开口或支撑不明"
            if toward:
                self.probe.defer("mining_target", toward)
        return None

    async def descend(self, snap, inventory, bag, *, item="raw_iron", toward=None):
        x, y, z = cell(snap.pos)
        if not snap.status.get("on_ground"):
            return None
        ores = GATHER[item][0] if self.buried_routes else set()
        if self.buried_routes and self.enclosed_mining and bag["coal"] < MINING_COAL_RESERVE:
            ores = ores | GATHER["coal"][0]
        excavatable = STAIR_BLOCKS | MINE_ORES.keys() if self.buried_routes else STAIR_BLOCKS
        stairs = []
        for dx, dz in CARDINAL:
            point = (x + dx, y - 1, z + dz)
            if (not self.probe.inside(snap, point, 1) or not self.probe.waypoint_available(snap, point)
                    or self.probe.deferred("blocked_mining_pocket", point)):
                continue
            if self.enclosed_mining and (crowded_mining_area(snap, point)
                                         or not (await self.probe.enclosed_mining_step(snap, point)
                                                 or await self.probe.surface_mining_step(snap, point))):
                continue
            site = await self.probe.floor_check(snap, point)
            below_support = await self.probe.block(snap, (point[0], point[1] - 2, point[2]))
            if wet_block(below_support):
                continue
            entry = (point[0], y + 1, point[2])
            ceiling = (await self.probe.block(snap, entry)).get("name")
            if site.safe and ceiling in PASSABLE:
                stairs.append((1, point, None))
                continue
            support, feet, head = site.cells
            if support not in excavatable or any(block not in PASSABLE | excavatable for block in (ceiling, head, feet)):
                continue
            # 迈出当前这一步时头仍在原高度，入口上方也要清出来。
            column = ((entry, ceiling), ((point[0], y, point[2]), head), (point, feet))
            for tile, block in column:
                if block in excavatable:
                    priority = await self.excavation_priority(snap, column, ores)
                    stairs.append((priority, tile, block))
                    break
        for _, point, block in sorted(stairs, key=lambda option: (
                option[0], math.dist(option[1], toward) if toward else 0)):
            if block is None:
                return move(point, "循有支撑的低处入口探路")
            if action := await self.dry_cut(snap, inventory, bag, point, block, "开凿有支撑的下行台阶"):
                return action

        # 绕过水层或空洞时保留底板。平路封闭后，可以抬高一格寻找干燥岩层。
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
                if self.enclosed_mining and (crowded_mining_area(snap, point)
                                             or not await self.probe.enclosed_mining_step(snap, point)):
                    continue
                site = await self.probe.floor_check(snap, point)
                support, feet, head = site.cells
                if support not in excavatable or any(block not in PASSABLE | excavatable for block in (head, feet)):
                    continue
                if site.safe:
                    detours.append((1, point, None))
                    continue
                column = (((point[0], point[1] + 1, point[2]), head), (point, feet))
                for tile, block in column:
                    if block in excavatable:
                        priority = await self.excavation_priority(snap, column, ores)
                        detours.append((priority, tile, block))
                        break
            for _, point, block in sorted(detours, key=lambda option: (
                    option[0], math.dist(option[1], toward) if toward else 0)):
                if block is None:
                    return move(point, "沿干燥通道绕开下方空洞或水层")
                if action := await self.dry_cut(snap, inventory, bag, point, block, "开凿干燥的绕行通道"):
                    return action
        self.blocked_reason = "没有可确认的干燥下行或绕行路线"
        if self.enclosed_mining:
            previous = [point for point in reversed(self.probe.walked)
                        if point[1] >= y and 0 < math.dist((x, y, z), point) <= 4
                        and not self.probe.deferred("blocked_mining_pocket", point)]
            if stand := await self.probe.dry_destination(snap, previous):
                return self.path_to(stand, "沿走过的路退出不明洞穴边缘")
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
            return self.path_to(stand, "从湿岩层附近移到更高的干燥站位")
        return None

    async def excavation_priority(self, snap, column, ores):
        for tile, block in column:
            if block in ores and await self.safe_ore_face(snap, tile, exposed=False):
                return 0
        return 2

    async def dry_cut(self, snap, inventory, bag, point, block, description):
        if self.probe.deferred("dig", point) or eye_distance(snap, point) > 4.1:
            return None
        x, y, z = point
        adjacent = [(x + dx, y, z + dz) for dx, dz in CARDINAL] + [(x, y + 1, z)]
        blocks = await asyncio.gather(*(self.probe.block(snap, neighbor) for neighbor in adjacent))
        if any(not b.get("name") or b["name"] in HAZARDS or wet_block(b) for b in blocks):
            return None
        if blocks[-1]["name"] in {"sand", "red_sand", "gravel"}:
            return None
        drop, tier = MINE_ORES.get(block, ("", 2 if block in STAIR_ROCK else 0))
        if drop and not await self.safe_ore_face(snap, point):
            return None
        held = (inventory.get("held") or {}).get("name")
        if self.enclosed_mining and not drop and tier == 2 and held in PICKS[2:] and bag["stone_pickaxe"]:
            return Action("equip", {"item": "stone_pickaxe", "slot": "hand"},
                          "用石镐开路，保留可采钻石的镐", "held", "stone_pickaxe")
        if tier and held not in PICKS[tier - 1:]:
            pick = next((name for name in PICKS[tier - 1:] if bag[name]), None)
            if not pick:
                return None
            return Action("equip", {"item": pick, "slot": "hand"}, "装备开路用镐", "held", pick)
        summary = LABELS.get(drop, "采集矿物") if drop else description
        return Action("dig", {"pos": list(point), "collect": bool(drop)}, summary, "dig",
                      item=drop, block=block, evidence=point)

    async def smelt(self, snap, inventory, bag, item, need, chain):
        material = SMELTS[item]
        wanted = max(sorted(LOGS), key=lambda name: bag[name]) if material == "@log" else material
        fuel = next((name for name in FUELS if bag[name] and name != wanted), None)
        furnace = await self.station(snap, inventory, bag, "furnace")
        if isinstance(furnace, Action) or furnace is None:
            if not bag[wanted]:
                return await self.need(snap, inventory, bag, material, need, chain)
            if not fuel:
                return await self.smelting_fuel(snap, inventory, bag, chain)
        if isinstance(furnace, Action):
            return furnace
        if furnace is None:
            if bag["furnace"]:
                return None
            return await self.need(snap, inventory, bag, "furnace", 1, chain)
        if eye_distance(snap, furnace) > 4:
            view = self.furnaces.get(furnace)
            sections = (view[1].get("sections") or {}) if view else {}
            if not bag[wanted] and not (sections.get("input") or sections.get("output")):
                return await self.need(snap, inventory, bag, material, need, chain)
            return await self.move_toward(snap, furnace, "走近熔炉")
        view = self.furnaces.get(furnace)
        target = {"pos": list(furnace)}
        if not view or time.monotonic() - view[0] > 3:
            return Action("window/view", {"target": target}, "查看熔炉", "window", evidence=furnace)
        data = view[1]
        sections = data.get("sections") or {}
        output = sections.get("output") or []
        if output and output[0].get("name") == item:
            return Action("window/act", {"target": target, "ops": [{"op": "take", "from": "output"}]},
                          "取出熔炼产物", "gain", item, evidence=furnace)
        if output or any(entry.get("name") != wanted for entry in sections.get("input") or ()):
            return None
        amount = sum(entry.get("count", 0) for entry in sections.get("input") or ())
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
                    or not self.probe.inside(snap, pos, 2)):
                continue
            if math.dist(snap.pos, pos) > 3:
                return await self.move_toward(snap, cell(pos), "沿安全路点靠近食物来源")
            return Action("attack", {"entity_id": ident, "max_hits": 4, "timeout": 3500,
                                     "stop_on": ["hurt", "death"]},
                          "补充食物", "gain", ANIMALS[name], evidence=cell(pos))
        return None


def action_key(action):
    return tuple(action.evidence) if action.evidence else action.item or action.name
