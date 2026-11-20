import math
import time
from dataclasses import asdict, dataclass, field, replace

from .api import GameError
from .probe import AIR, FLOORS, HAZARDS, PASSABLE, WATER
from .safety import urgent_hostile
from .world import cell, count_items, position

WOODS = ("oak", "birch", "spruce", "jungle", "acacia", "dark_oak", "mangrove", "cherry", "pale_oak")
LOGS = {wood + "_log" for wood in WOODS}
STONE = {"stone", "cobblestone", "deepslate", "cobbled_deepslate", "blackstone"}
FUELS = {"coal": 8, "charcoal": 8, **{wood + "_planks": 1.5 for wood in WOODS}}
FOOD = ("cooked_beef", "cooked_porkchop", "cooked_mutton", "cooked_chicken",
        "baked_potato", "bread", "cooked_cod", "cooked_salmon", "apple", "carrot",
        "potato", "beef", "porkchop", "mutton", "cod", "salmon", "sweet_berries")
ANIMALS = {"cow": "beef", "pig": "porkchop", "sheep": "mutton"}
SMELTS = {"iron_ingot": "raw_iron", "charcoal": "@log", "cooked_beef": "beef",
          "cooked_porkchop": "porkchop", "cooked_mutton": "mutton"}
PICKS = ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe")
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


def move(point, description, *, emergency=False):
    x, y, z = point
    args = {"x": x, "y": y, "z": z, "range": 0.65}
    if emergency:
        args["stop_on"] = []
    return Action("move_to", args, description, "move", emergency=emergency, evidence=tuple(point))


class Strategy:
    def __init__(self, api, probe, *, allow_pickup=True):
        self.api = api
        self.probe = probe
        self.allow_pickup = allow_pickup
        self.furnaces = {}
        self.scope = None
        self.tunnel_anchor = None

    def enter(self, snap):
        if self.scope != snap.scope:
            self.scope = snap.scope
            self.furnaces.clear()
            self.tunnel_anchor = None

    async def candidates(self, snap, inventory, completed, scores, *, goal=None, advancement=None,
                         elapsed=0, remaining=28800, compare_mining_targets=False):
        self.enter(snap)
        bag = count_items(inventory)
        if supply := await self.supplies(snap, inventory, bag):
            return [Candidate("补给", supply, 1000)]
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
        if not result and available:
            point = await self.probe.explore(snap)
            if point:
                result.append(Candidate("探路", move(point, "沿已确认路点探路"), 0))
        if compare_mining_targets and len(result) == 1:
            return await self.mining_choices(snap, result[0])
        return result

    async def mining_choices(self, snap, primary):
        action = primary.action
        if action.name != "dig" or not action.item:
            return [primary]
        try:
            hits = await self.probe.visible(snap, {action.block})
        except GameError:
            return [primary]

        x, y, z = cell(snap.pos)
        support = (x, y - 1, z)
        points = [action.evidence]
        for _, point in hits:
            if (point in (action.evidence, support) or eye_distance(snap, point) > 4.1
                    or self.probe.deferred("dig", point) or self.probe.deferred("approach", point)):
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
            hostile = urgent_hostile(snap)
            if not hostile:
                return None
            foe = position(hostile.get("pos"))
            if not foe:
                try:
                    result = await self.api.observe("get_entities", {"types": ["hostile"], "radius": 14})
                    enemy = next((h for h in result.get("entities", ()) if h.get("id") == hostile["id"]), {})
                    foe = position(enemy.get("pos"))
                except GameError:
                    return None
            if foe:
                home = cell(snap.pos)
                delta = tuple((a > b) - (a < b) for a, b in zip(home, cell(foe)))
                target = tuple(a + 2 * b for a, b in zip(home, delta))
                point = await self.probe.approach(snap, target, retreat=True)
                if point and math.dist(point, foe) > math.dist(home, foe):
                    return move(point, "退到有支撑的路点", emergency=True)
                if (not snap.status.get("in_water") and snap.status.get("health", 0) >= 12
                        and hostile.get("name") not in {"creeper", "warden", "ender_dragon", "wither"}
                        and type(hostile.get("id")) is int
                        and math.dist(snap.pos, foe) <= 3.1 and self.probe.inside(snap, foe, 2)):
                    weapon = next((name for name in ("diamond_sword", "iron_sword", "stone_sword",
                                                      "iron_axe", "stone_axe") if bag[name]), None)
                    held = (inventory.get("held") or {}).get("name")
                    if weapon and held != weapon:
                        return Action("equip", {"item": weapon, "slot": "hand"}, "装备近身防御武器",
                                      "held", weapon, emergency=True)
                    if weapon:
                        return Action("attack", {"entity_id": hostile["id"], "max_hits": 1, "timeout": 1200},
                                      "短时近身防御", "combat", emergency=True, evidence=cell(foe))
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
        if table:
            station = await self.station(snap, bag, "crafting_table")
            if isinstance(station, Action):
                return station
            if not station:
                return await self.need(snap, inventory, bag, "crafting_table", 1, chain)
            if eye_distance(snap, station) > 4:
                return await self.move_toward(snap, station, "走近工作台")
        for ingredient, amount in materials.items():
            if stock(bag, ingredient) < amount * items:
                return await self.need(snap, inventory, bag, ingredient, amount * items, chain)
        return Action("craft", {"item": item, "count": items * output},
                      LABELS.get(item, "合成物品"), "gain", item, items * output)

    async def station(self, snap, bag, name):
        hits = await self.probe.visible(snap, {name})
        for _, point in hits:
            if not self.probe.deferred("approach", point):
                return point
        if not bag[name]:
            return None
        x, y, z = cell(snap.pos)
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            point = (x + dx, y, z + dz)
            if self.probe.deferred("place", point):
                continue
            support = await self.probe.floor_check(snap, point)
            if support.safe and support.cells[1] in AIR:
                return Action("place", {"item": name, "pos": list(point)}, "放置工作站",
                              "place", name, evidence=point)
        return None

    async def move_toward(self, snap, point, label):
        if not self.probe.deferred("approach", point):
            route = await self.probe.approach(snap, point)
            if route is not None and not self.probe.deferred("move_to", route):
                return move(route, label)
            self.probe.defer("approach", point)
        return None

    async def gather(self, snap, inventory, bag, item):
        types, tier = GATHER[item]
        if self.allow_pickup:
            pickup = await self.pickup(snap, item)
            if pickup:
                return pickup
        if tier and not any(bag[name] for name in PICKS[tier - 1:]):
            return await self.need(snap, inventory, bag, PICKS[tier - 1], 1, (item,))
        hits = await self.probe.visible(snap, types, extra={"mature": True} if item == "wheat" else None)
        for name, point in hits:
            if self.probe.deferred("dig", point) or self.probe.deferred("approach", point):
                continue
            if point == (cell(snap.pos)[0], cell(snap.pos)[1] - 1, cell(snap.pos)[2]):
                continue
            if eye_distance(snap, point) > 4.1:
                action = await self.move_toward(snap, point, "走近已观察到的资源")
                if action:
                    return action
                continue
            if tier:
                held = (inventory.get("held") or {}).get("name")
                if held not in PICKS[tier - 1:]:
                    pick = next(n for n in PICKS[tier - 1:] if bag[n])
                    return Action("equip", {"item": pick, "slot": "hand"}, "装备对应镐", "held", pick)
            expected = name if item == "@log" else item
            return Action("dig", {"pos": list(point), "collect": True}, LABELS.get(item, "采集材料"),
                          "dig", expected, block=name, evidence=point)
        if item in {"raw_iron", "diamond", "coal"}:
            return await self.tunnel(snap, inventory, bag, item)
        return None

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
            if (point != cell(snap.pos) and self.probe.inside(snap, point, 1)
                    and not self.probe.deferred("approach", point)):
                action = await self.move_toward(snap, point, "沿安全路点拾取掉落物")
                if action:
                    return action
        return None

    async def tunnel(self, snap, inventory, bag, item):
        status = snap.status
        if status.get("food", 0) < 14 or status.get("in_water") or status.get("health", 0) < 15:
            return None
        home = cell(snap.pos)
        # 只在已到达的相应高度扩展短巷。安全的地表探索负责寻找下行入口。
        level = -54 if item == "diamond" else 14
        if abs(home[1] - level) > 8:
            return await self.descend(snap)
        if not bag["torch"]:
            material = "torch" if stock(bag, "@coal") else "charcoal"
            return await self.need(snap, inventory, bag, material, 1, (item,))
        base = self.tunnel_anchor or home
        self.tunnel_anchor = base
        distance = math.dist(home, base)
        if distance >= 14:
            return await self.move_toward(snap, base, "返回已知矿道入口")
        if int(distance) % 5 == 0:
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
        for dx, dz in directions:
            support = (home[0] + dx, home[1] - 1, home[2] + dz)
            floor = await self.probe.block(snap, support)
            if floor.get("name") not in FLOORS or not self.probe.inside(snap, support, 3):
                continue
            for dy in (1, 0):
                point = (support[0], home[1] + dy, support[2])
                block = await self.probe.block(snap, point)
                name = block.get("name")
                if (name in FLOORS - {"bedrock", "sand", "gravel", "red_sand"}
                        and not self.probe.deferred("dig", point)):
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
            here = (support[0], home[1], support[2])
            if (await self.probe.floor_check(snap, here)).safe and not self.probe.deferred("move_to", here):
                return move(here, "沿已验明的巷道前进")
        return None

    async def descend(self, snap):
        x, y, z = cell(snap.pos)
        for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            point = (x + dx, y - 1, z + dz)
            if self.probe.deferred("move_to", point):
                continue
            if (await self.probe.floor_check(snap, point)).safe:
                return move(point, "循有支撑的低处入口探路")
        return None

    async def smelt(self, snap, inventory, bag, item, need, chain):
        furnace = await self.station(snap, bag, "furnace")
        if isinstance(furnace, Action):
            return furnace
        if furnace is None:
            return await self.need(snap, inventory, bag, "furnace", 1, chain)
        if eye_distance(snap, furnace) > 4:
            return await self.move_toward(snap, furnace, "走近熔炉")
        view = self.furnaces.get(furnace)
        target = {"pos": list(furnace)}
        if not view or time.monotonic() - view[0] > 3:
            return Action("window/view", {"target": target}, "查看熔炉", "window", evidence=furnace)
        data = view[1]
        sections = data.get("sections") or {}
        wanted = SMELTS[item]
        if wanted == "@log":
            wanted = max(sorted(LOGS), key=lambda name: bag[name])
        output = sections.get("output") or []
        if output and output[0].get("name") == item:
            return Action("window/act", {"target": target, "ops": [{"op": "take", "from": "output"}]},
                          "取出熔炼产物", "gain", item, evidence=furnace)
        if output or any(entry.get("name") != wanted for entry in sections.get("input") or ()):
            return None
        amount = sum(entry.get("count", 0) for entry in sections.get("input") or ())
        burning = (data.get("info") or {}).get("burning") is True
        if not burning and not sections.get("fuel"):
            fuel = next((name for name in FUELS if bag[name] and name != wanted), None)
            if not fuel:
                return await self.need(snap, inventory, bag, "@planks", 4, chain)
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
            return None
        return await self.need(snap, inventory, bag, wanted, need, chain)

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
