import math
import time
from .actions import Action
from .inventory import stock
from .minerals import MINERAL_TARGETS
from .navigation import dry_air
from .world import cell, stand_cell
from .strategy import WOODS, action_key, interaction_stands
from .probe import AIR, CARDINAL, ray_cells
from .achievement_rules import (
    ADVENTURE,
    ANCIENT,
    BREW,
    BREED_ANIMAL,
    BREEDING_FOOD,
    BREEDING_SECONDS,
    BUCKET_FISH,
    COLORS,
    CRYING,
    ENCHANT,
    FISH,
    HUSBANDRY,
    LAVA_BUCKET,
    LODESTONE,
    NETHER,
    PLANT,
    SLEEP,
    add,
)
from .achievement_portals import liquids, place, sources
from .world import stand_position

BEDS = {f"{color}_bed" for color in COLORS}
LIVE_FISH = {"cod", "salmon", "pufferfish", "tropical_fish"}
SIGNS = {wood + suffix for wood in (*WOODS, "crimson", "warped", "bamboo")
         for suffix in ("_sign", "_wall_sign", "_hanging_sign", "_wall_hanging_sign")}
DIAMOND_ENCHANTABLE = {"diamond_sword", "diamond_axe", "diamond_shovel", "diamond_hoe",
                       "diamond_helmet", "diamond_chestplate", "diamond_leggings", "diamond_boots"}
OTHER_ENCHANTABLE = {"iron_pickaxe", "stone_pickaxe", "book", "bow"}


async def optional(route, snap, inv, bag, done, scores, remaining, *, nearby=False, only=None,
                   accept=None, proactive=False):
    dim = snap.scope[2]
    if remaining < 20:
        return []
    tasks = []

    def offer(ident, seconds, chance, plan):
        if ident in scores and ident not in done and seconds <= remaining and (only is None or ident in only):
            tasks.append((scores[ident] * chance / seconds, ident, plan))

    if dim == "overworld":
        if not nearby:
            offer(ENCHANT, 75, 1, lambda: enchant(route, snap, inv, bag, proactive=proactive))
            if route.state["stage"] == 8:
                offer(BREW, 200, .5, lambda: fill_brewing_bottle(route, snap, inv, bag))
        offer(SLEEP, 18, 1, lambda: sleep(route, snap, nearby, inv, bag, proactive=proactive))
        offer(PLANT, 35, 1, lambda: plant(route, snap, inv, bag, nearby, proactive=proactive))
        offer(BREED_ANIMAL, BREEDING_SECONDS, 1, lambda: breed(
            route, snap, bag, inv, proactive=proactive,
            reserve_seed=route.state["stage"] == 8 and PLANT in scores and PLANT not in done))
        offer(FISH, 55, .8, lambda: fish(route, snap, inv, bag, nearby, proactive=proactive))
        offer(BUCKET_FISH, 25, .9, lambda: bucket_fish(route, snap, bag, inv, proactive=proactive))
        offer(HUSBANDRY + "tame_an_animal", 30, .85, lambda: tame_wolf(route, snap, bag, proactive))
        offer(ADVENTURE + "trade", 40, .9, lambda: trade(route, snap, bag, nearby, proactive=proactive))
        offer(LODESTONE, 35, 1, lambda: lodestone(route, snap, inv, bag, nearby))
        offer(HUSBANDRY + "make_a_sign_glow", 30, .9, lambda: glow_sign(route, snap, bag, nearby))
    if dim in {"overworld", "nether"} and bag["diamond_pickaxe"]:
        offer(CRYING, 35, 1, lambda: mine_visible(route, snap, inv, bag, "crying_obsidian", nearby))
    if dim == "nether":
        if bag["diamond_pickaxe"]:
            offer(ANCIENT, 60, .85, lambda: mine_visible(route, snap, inv, bag, "ancient_debris", nearby))
        offer(NETHER + "distract_piglin", 20, 1, lambda: use_entity(route, snap, bag, "gold_ingot", {"piglin"}))
        offer(NETHER + "charge_respawn_anchor", 55, .9, lambda: anchor(route, snap, inv, bag, nearby))
        if not nearby:
            offer(BREW, 100, .85, lambda: brew(route, snap, inv, bag))
    for rank, ident, plan in sorted(tasks, key=lambda row: (-row[0], row[1])):
        if action := await plan():
            if not route.probe.deferred(action.name, action_key(action)) and (accept is None or accept(action)):
                return [(ident, action, rank)]
    return []


async def fill_brewing_bottle(route, snap, inv, bag):
    if (not bag["glass_bottle"] and bag["glass"] < 3
            or any(it.get("potion") == "water" for it in inv.get("items") or ())):
        return None
    for point in await sources(route, snap, "water", nearby=True):
        if not bag["glass_bottle"]:
            return await route.need(snap, inv, bag, "glass_bottle", 1)
        if action := await route.interact(snap, point, "water", "glass_bottle", "装一瓶水供下界酿造",
                                          "gain", expected="potion", nearby=True):
            return action
    return None


async def mine_visible(route, snap, inv, bag, item, nearby):
    if route.strategy.allow_pickup and (action := await route.strategy.pickup(snap, item)):
        if not nearby or math.dist(snap.pos, action.destination) <= 5:
            return action
    for block, point in await route.hits(snap, {item}, 5 if nearby else 32):
        if action := await route.dig(snap, bag, point, block, item, nearby=nearby):
            return action
    return None


async def sleep(route, snap, nearby, inv=None, bag=None, *, proactive=False):
    if snap.status.get("is_sleeping"):
        return None
    night = snap.status.get("is_day") is False
    if not (night or proactive):
        return None
    saved = route.state.get("overworld_bed")
    hits = list(await route.hits(snap, BEDS, 4 if nearby else 24 if proactive else 16))
    if proactive and saved:
        point = tuple(saved["pos"])
        if route.probe.inside(snap, point) and (await route.probe.block(snap, point)).get("name") == saved["block"]:
            hits.insert(0, (saved["block"], point))
    for name, point in hits:
        action = await route.interact(snap, point, name, "", "夜间睡床", "route_sleep", nearby=nearby)
        if action:
            if proactive:
                route.state["overworld_bed"] = {"pos": list(point), "block": name}
            return action if night else None
    if not proactive:
        return None
    if (bed := next((name for name in sorted(BEDS) if bag[name]), None)):
        for dx, dz in CARDINAL:
            point = add(stand_cell(snap), dx * 2, 0, dz * 2)
            if await route.bed_site(snap, point):
                return Action("place", {"pos": list(point), "item": bed}, "放床", "place", bed,
                              evidence=point, purpose="route_bed")
        return None
    color = max(COLORS, key=lambda name: bag[name + "_wool"])
    if bag[color + "_wool"] >= 3:
        return await route.need(snap, inv, bag, color + "_bed")
    if route.strategy.allow_pickup:
        for name in (color, *COLORS):
            if action := await route.strategy.pickup(snap, name + "_wool"):
                return action
    sheep = await route.entities(snap, {"sheep"}, 24)
    if not sheep:
        return None
    weapon = next((tier + "_sword" for tier in ("netherite", "diamond", "iron", "stone", "wooden", "golden")
                   if bag[tier + "_sword"]), None)
    if not weapon:
        return await route.need(snap, inv, bag, "wooden_sword")
    for entity, point in sheep:
        ident = entity["id"]
        if route.probe.deferred("attack", ident):
            continue
        if math.dist(snap.pos, point) > 3:
            if action := await route.strategy.move_toward(snap, cell(point), "沿安全路点靠近羊", detour=True):
                return action
            continue
        return Action("attack", {"entity_id": ident, "weapon": weapon, "max_hits": 4, "timeout": 3500,
                                 "stop_on": ["hurt", "death"], "chase": False, "feedback": True},
                      "击杀羊获取羊毛", "combat", block="sheep", evidence=cell(point), target_entity=ident,
                      purpose="route_hunt_material")
    return None


async def plant(route, snap, inv, bag, nearby, *, proactive=False):
    if not bag["wheat_seeds"]:
        return await route.need(snap, inv, bag, "wheat_seeds") if proactive else None
    for name, point in await route.hits(snap, {"farmland"}, 4 if nearby else 12):
        if (await route.probe.block(snap, add(point, dy=1))).get("name") in AIR:
            if action := await route.interact(snap, point, name, "wheat_seeds", "在耕地播种",
                                             "spend", expected="wheat_seeds", nearby=nearby):
                return action
    hoe = next((name for name in bag if name.endswith("_hoe") and bag[name]), None)
    if not hoe:
        if proactive or (not nearby and stock(bag, "@planks") >= 2 and bag["stick"] >= 2):
            return await route.need(snap, inv, bag, "wooden_hoe")
        return None
    for name, point in await route.hits(snap, {"grass_block", "dirt"}, 4 if nearby else 8):
        if point != add(stand_cell(snap), dy=-1) and (await route.probe.block(snap, add(point, dy=1))).get("name") in AIR:
            if action := await route.interact(snap, point, name, hoe, "用锄头翻土", nearby=nearby):
                return action
    return None


async def fish(route, snap, inv, bag, nearby, *, proactive=False):
    if proactive and not bag["fishing_rod"]:
        if bag["string"] < 2:
            if action := await hunt_for(route, snap, "string", {"spider"}):
                return action
        return await route.need(snap, inv, bag, "fishing_rod")
    water = {point for _, point in await route.hits(snap, {"water"}, 8 if nearby else 16)}
    if not water:
        return None
    if not (await route.probe.floor_check(snap, stand_cell(snap))).safe:
        return None

    surface = {point for point in water if add(point, dy=1) not in water}
    banks = {}
    for point in surface:
        for dx, dz in CARDINAL:
            if add(point, dx, 0, dz) not in water:
                for height in (1, 2):
                    banks.setdefault(add(point, dx, height, dz), []).append(point)

    async def cast_from(pos):
        stand = cell(pos)
        for edge in banks.get(stand, ()):
            if dry_air(await route.probe.block(snap, add(edge, dy=1))):
                break
        else:
            return None
        center = stand_position(stand)
        eye = (pos[0], pos[1] + 1.62, pos[2])
        for point in sorted(surface, key=lambda point: fishing_target_rank(pos, point, surface)):
            aim = stand_position(add(point, dy=1))
            if not 2 <= math.dist(center, aim) <= 10 or route.probe.deferred("use_item", point):
                continue
            if not dry_air(await route.probe.block(snap, add(point, dy=1))):
                continue
            for block_pos in ray_cells(eye, aim):
                block = await route.probe.block(snap, block_pos)
                if not dry_air(block) and block.get("name") != "water":
                    break
            else:
                return point, aim
        return None

    if target := await cast_from(snap.pos):
        point, aim = target
        if bag["fishing_rod"]:
            return Action("use_item", {"item": "fishing_rod", "target": {"pos": list(aim)}, "timeout": 45000},
                          "在岸边钓鱼", "route_fish", evidence=point)
        if not nearby and bag["stick"] >= 3 and bag["string"] >= 2:
            return await route.need(snap, inv, bag, "fishing_rod")
    if proactive:
        async def can_cast(state, _terrain):
            return await cast_from(stand_position(state.point)) is not None

        return await route.strategy.resource_route(snap, None, banks, "走到紧邻水面的安全岸边",
                                                  check=can_cast, dry_only=True)


def fishing_target_rank(pos, point, water):
    x, y, z = point
    dx, dz = pos[0] - x - .5, pos[2] - z - .5
    length = math.hypot(dx, dz)
    # Favor targets with water on the near side so a short cast still lands in water.
    inset = length > 0 and cell((x + .5 + dx / length, y, z + .5 + dz / length)) in water
    return not inset, math.dist(pos, point), point


async def entity_action(route, snap, entity, point, item, summary, *, nearby=True):
    ident = entity["id"]
    if route.probe.deferred("interact", ident):
        return None
    if math.dist(snap.pos, point) > 3:
        if not nearby:
            return await route.strategy.move_toward(snap, cell(point), "沿安全路点靠近目标", detour=True)
        return None
    return Action("interact", {"entity_id": ident, "item": item}, summary, "route_entity",
                  evidence=cell(point))


async def use_entity(route, snap, bag, item, names):
    if bag[item]:
        for entity, point in await route.entities(snap, names, 5):
            if action := await entity_action(route, snap, entity, point, item, "对生物使用 " + item):
                return action
    return None


async def hunt_for(route, snap, item, mobs):
    if item and route.strategy.allow_pickup and (action := await route.strategy.pickup(snap, item)):
        return action
    if not route.mob:
        targets = await route.entities(snap, mobs, 12)
        if targets:
            route.mob = targets[0][0]["name"]
    return None


async def tame_wolf(route, snap, bag, proactive):
    if not proactive:
        return await use_entity(route, snap, bag, "bone", {"wolf"})
    wolves = await route.entities(snap, {"wolf"}, 16)
    if wolves and not bag["bone"]:
        return await hunt_for(route, snap, "bone", {"skeleton"})
    if bag["bone"]:
        for entity, point in wolves:
            if action := await entity_action(route, snap, entity, point, "bone", "驯服狼", nearby=False):
                return action
    return None


async def bucket_fish(route, snap, bag, inv=None, *, proactive=False):
    if proactive:
        if not (bag["water_bucket"] or bag["bucket"]):
            return await route.need(snap, inv, bag, "bucket")
        if not bag["water_bucket"]:
            for point in await sources(route, snap, "water"):
                if action := await route.interact(snap, point, "water", "bucket", "装取捕鱼用水", "gain",
                                                  expected="water_bucket"):
                    return action
            return None
        for entity, point in await route.entities(snap, LIVE_FISH, 24):
            if (await route.probe.floor_check(snap, stand_cell(snap))).safe:
                if action := await entity_action(route, snap, entity, point, "water_bucket", "用水桶装鱼"):
                    return action
            if route.probe.deferred("interact", entity["id"]):
                continue
            stands = {stand for stand in interaction_stands(cell(point))
                      if math.dist(stand_position(stand), point) <= 3}
            if action := await route.strategy.resource_route(snap, None, sorted(stands), "走到鱼旁的安全岸边"):
                return action
        return None
    if bag["water_bucket"] and (await route.probe.floor_check(snap, stand_cell(snap))).safe:
        return await use_entity(route, snap, bag, "water_bucket", {"cod", "salmon", "pufferfish", "tropical_fish"})
    if route.state["stage"] >= 8 and bag["bucket"]:
        fish = await route.entities(snap, {"cod", "salmon", "pufferfish", "tropical_fish"}, 5)
        if fish:
            for point in await sources(route, snap, "water", nearby=True):
                if action := await route.interact(snap, point, "water", "bucket", "装取捕鱼用水",
                                                 "gain", expected="water_bucket", nearby=True):
                    return action
    return None


async def breed(route, snap, bag, inv=None, *, proactive=False, reserve_seed=False):
    food = BREEDING_FOOD
    targets = await route.entities(snap, food, 24 if proactive else 5) if proactive or any(
        bag[name] for name in food.values()) else ()
    cutoff = time.time() - 40
    known = route.state.get("fed") or {}
    for entity, point in targets:
        name = entity.get("name")
        item = food.get(name)
        if not item:
            continue
        other = [(e, p) for e, p in targets if e["id"] != entity["id"] and e.get("name") == name
                 and math.dist(p, point) <= 4]
        if not other or known.get(str(entity["id"]), 0) > cutoff:
            continue
        fed_partner = any(known.get(str(e["id"]), 0) > cutoff for e, _ in other)
        count = (1 if fed_partner else 2) + (item == "wheat_seeds" and reserve_seed)
        if bag[item] < count:
            if proactive and (action := await route.need(snap, inv, bag, item, count)):
                return action
            continue
        if action := await entity_action(route, snap, entity, point, item, "喂食同种动物", nearby=not proactive):
            return action
    return None


async def lodestone(route, snap, inv, bag, nearby):
    for name, point in await route.hits(snap, {"lodestone"}, 4 if nearby else 24):
        if bag["compass"]:
            if action := await route.interact(snap, point, name, "compass", "以磁石校准指南针",
                                             "route_advancement", expected=LODESTONE, nearby=nearby):
                return action
        elif not nearby and bag["iron_ingot"] >= 4 and bag["redstone"]:
            return await route.need(snap, inv, bag, "compass")
    return None


async def glow_sign(route, snap, bag, nearby):
    if not bag["glow_ink_sac"]:
        return None
    for name, point in await route.hits(snap, SIGNS, 4 if nearby else 12):
        if action := await route.interact(snap, point, name, "glow_ink_sac", "用螢光墨囊处理告示牌",
                                         "spend", expected="glow_ink_sac", nearby=nearby):
            return action
    return None


async def anchor(route, snap, inv, bag, nearby):
    if not bag["glowstone"] and bag["glowstone_dust"] < 4:
        return None
    hits = await route.hits(snap, {"respawn_anchor"}, 4 if nearby else 15)
    for name, point in hits:
        block = await route.probe.block(snap, point)
        charges = str((block.get("properties") or {}).get("charges"))
        if charges not in {"0", "1", "2", "3"}:
            continue
        count = int(charges)
        if (not nearby
                and bag["glowstone"] < 4 - count <= bag["glowstone"] + bag["glowstone_dust"] // 4):
            return await route.need(snap, inv, bag, "glowstone", 4 - count)
        if bag["glowstone"] >= 4 - count:
            if action := await route.interact(snap, point, name, "glowstone", "为下界重生锚充能",
                                             "spend", expected="glowstone", nearby=nearby):
                return action
    if not hits and not nearby:
        if bag["respawn_anchor"] and bag["glowstone"] >= 4:
            home = stand_cell(snap)
            for dx, dz in CARDINAL:
                if action := await place(route, snap, add(home, dx * 2, 0, dz * 2), "respawn_anchor"):
                    return action
        elif bag["crying_obsidian"] >= 6 and bag["glowstone"] >= 7:
            return await route.need(snap, inv, bag, "respawn_anchor")
    return None


def window(target, summary, *, block="", point=(), ops=None, verify="route_receipt"):
    name = "window/act" if ops else "window/view"
    args = {"target": target, "ops": ops} if ops else {"target": target}
    return Action(name, args, summary, verify if ops else "route_window", block=block, evidence=point,
                  purpose="route_block" if "pos" in target else "route_entity_window")


async def enchant(route, snap, inv, bag, *, proactive=False):
    if (snap.status.get("xp_level") or 0) < route.state.get("enchant_level", 1):
        if proactive:
            if action := await enchant_ore(route, snap, inv, bag, ("coal", "redstone", "lapis_lazuli", "diamond")):
                return action
            if bag["raw_iron"]:
                if action := await route.need(snap, inv, bag, "iron_ingot", bag["iron_ingot"] + 1):
                    return action
            return await hunt_for(route, snap, None, {"zombie", "spider", "skeleton"})
        return None
    if not bag["lapis_lazuli"] and proactive:
        if route.strategy.allow_pickup and (action := await route.strategy.pickup(snap, "lapis_lazuli")):
            return action
        return await enchant_ore(route, snap, inv, bag, ("lapis_lazuli",))
    hits = await route.hits(snap, {"enchanting_table"}, 24)
    if not hits:
        if not bag["lapis_lazuli"]:
            return await route.strategy.gather(snap, inv, bag, "lapis_lazuli", local_only=True)
        if bag["diamond"] < 2 and not bag["enchanting_table"]:
            return await route.need(snap, inv, bag, "diamond", 2) if proactive else None
        if bag["enchanting_table"]:
            home = stand_cell(snap)
            for dx, dz in CARDINAL:
                if action := await place(route, snap, add(home, dx * 2, 0, dz * 2), "enchanting_table"):
                    return action
            return None
        if bag["obsidian"] < 4:
            return await liquids(route, snap, inv, bag, {LAVA_BUCKET}, opportunistic=False, reserve=4)
        if proactive and not (bag["book"] or bag["leather"]):
            if route.strategy.allow_pickup:
                for item in ("book", "leather"):
                    if action := await route.strategy.pickup(snap, item):
                        return action
            for name, point in await route.hits(snap, {"bookshelf"}, 16):
                if action := await route.dig(snap, bag, point, name, "book", tier=0):
                    return action
            cows = await route.entities(snap, {"cow", "mooshroom"}, 16)
            for entity, point in cows:
                if (route.probe.deferred("attack", entity["id"]) or any(
                        other["id"] != entity["id"] and other["name"] == entity["name"]
                        and math.dist(point, pos) <= 4 for other, pos in cows)):
                    continue
                if math.dist(snap.pos, point) > 3:
                    if action := await route.strategy.move_toward(snap, cell(point), "靠近皮革来源", detour=True):
                        return action
                else:
                    ident = entity["id"]
                    return Action("attack", {"entity_id": ident, "max_hits": 4, "timeout": 3500,
                                             "stop_on": ["hurt", "death"], "chase": False, "feedback": True},
                                  "获取皮革", "combat", "leather", block=entity["name"], evidence=cell(point),
                                  target_entity=ident, purpose="route_hunt_material")
        if proactive or bag["book"] or (bag["leather"] and (bag["paper"] >= 3 or bag["sugar_cane"] >= 3)):
            return await route.need(snap, inv, bag, "enchanting_table")
        return None
    block, point = hits[0]
    target = {"pos": list(point)}
    reach = await route.reach(snap, point, "靠近附魔台")
    if reach is not True:
        return reach
    if not bag["lapis_lazuli"]:
        return await route.strategy.gather(snap, inv, bag, "lapis_lazuli", local_only=True)
    plain = [row.get("name") for row in inv.get("items") or () if not row.get("enchantments")]
    if "diamond_pickaxe" in plain:
        item = "diamond_pickaxe"
    else:
        item = next((name for name in plain if name in DIAMOND_ENCHANTABLE), None)
        item = item or next((name for name in plain if name in OTHER_ENCHANTABLE), None)
    if not item:
        return await route.need(snap, inv, bag, "stone_pickaxe") if proactive else None
    # Closing the enchanting window returns its inputs, so submit the operations together.
    return window(target, "完成首次附魔并取回装备", block=block, point=point, ops=[
        {"op": "put", "item": item, "count": 1, "to": "item", "enchanted": False},
        {"op": "put", "item": "lapis_lazuli", "count": 1, "to": "lapis"},
        {"op": "select", "option": 0}, {"op": "take", "from": "item"},
    ], verify="route_enchant")


async def enchant_ore(route, snap, inv, bag, items):
    # A surface return can have no fresh mining cache. Explicitly look for exposed ores.
    groups = {item: MINERAL_TARGETS[item][0] for item in items}
    visible = await route.hits(snap, set().union(*groups.values()), 24)
    for item, types in groups.items():
        hits = [(name, point) for name, point in visible if name in types]
        if hits:
            action, _ = await route.strategy.mine_candidates(snap, inv, bag, item, hits,
                                                              {point for _, point in hits})
            if action:
                return action
    return None


def cached_window(route, snap, target):
    if route.window_view and route.window_view[:2] == (snap.scope, target):
        return route.window_view[2]
    return {}


async def trade(route, snap, bag, nearby, *, proactive=False):
    villagers = await route.entities(snap, {"villager"}, 4 if nearby else 24 if proactive else 16)
    for entity, point in villagers:
        if math.dist(snap.pos, point) > 3:
            if not nearby:
                if action := await route.strategy.move_toward(snap, cell(point), "走近村民"):
                    return action
            continue
        target = {"entity_id": entity["id"]}
        view = cached_window(route, snap, target)
        if not view:
            return window(target, "查看村民交易", point=cell(point))
        for offer in view.get("options") or ():
            costs = offer.get("give") or ()
            if isinstance(costs, dict):
                costs = [costs]
            if (offer.get("available") and costs and type(offer.get("index")) is int
                    and all(bag[row["name"]] >= row["count"] for row in costs)):
                return window(target, "完成一笔村民交易", point=cell(point),
                                   ops=[{"op": "select", "option": offer["index"]}])
    if proactive and not villagers:
        for _, point in await route.hits(snap, {"bell"}, 32):
            if math.dist(snap.pos, point) > 4:
                if action := await route.strategy.move_toward(snap, point, "到村庄附近寻找村民", detour=True):
                    return action
    return None


async def brew(route, snap, inv, bag):
    # A bottle of awkward potion is sufficient when it is taken from the brewing stand.
    ingredients = {"nether_wart", "blaze_powder"}
    hits = await route.hits(snap, {"brewing_stand"}, 20)
    if not hits:
        has_water = any(it.get("potion") == "water" for it in inv.get("items") or ())
        if has_water and all(bag[i] for i in ingredients):
            if bag["brewing_stand"]:
                home = stand_cell(snap)
                for dx, dz in CARDINAL:
                    if action := await place(route, snap, add(home, dx * 2, 0, dz * 2), "brewing_stand"):
                        return action
            elif bag["blaze_rod"] and bag["cobblestone"] >= 3:
                return await route.need(snap, inv, bag, "brewing_stand")
        return None
    block, point = hits[0]
    target = {"pos": list(point)}
    reach = await route.reach(snap, point, "靠近酿造台")
    if reach is not True:
        return reach
    view = cached_window(route, snap, target)
    if not view:
        if all(bag[i] for i in ingredients) and bag["potion"]:
            return window(target, "查看酿造台", block=block, point=point)
        return None
    sections = view.get("sections") or {}
    bottles = sections.get("bottles") or ()
    if any(b.get("potion") == "awkward" for b in bottles):
        return window(target, "取出酿好的药水", block=block, point=point,
                           ops=[{"op": "take", "from": "bottles", "count": 1}])
    info = view.get("info") or {}
    if all(bag[i] for i in ingredients) and not sections.get("ingredient"):
        ops = []
        if not bottles and bag["potion"] and any(
                it.get("potion") == "water" for it in inv.get("items") or ()):
            ops.append({"op": "put", "item": "potion", "potion": "water", "to": "bottles", "count": 1})
        if bottles or ops:
            if not info.get("fuel_left") and not sections.get("fuel"):
                ops.append({"op": "put", "item": "blaze_powder", "to": "fuel", "count": 1})
            ops.append({"op": "put", "item": "nether_wart", "to": "ingredient", "count": 1})
            return window(target, "开始酿造药水", block=block, point=point, ops=ops)
    return window(target, "检查酿造进度", block=block, point=point) if bottles else None
