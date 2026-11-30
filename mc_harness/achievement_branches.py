import math
import time
from .actions import Action
from .inventory import stock
from .world import cell
from .strategy import action_key
from .probe import AIR
from .probe import CARDINAL
from .achievement_rules import (
    ADVENTURE,
    ANCIENT,
    BREW,
    CRYING,
    ENCHANT,
    HUSBANDRY,
    LAVA_BUCKET,
    NETHER,
    add,
)
from .achievement_portals import liquids, place, sources


async def optional(route, snap, inv, bag, done, scores, remaining, *, nearby=False):
    dim = snap.scope[2]
    if remaining < 20:
        return []
    tasks = []

    def offer(ident, seconds, chance, plan):
        if ident in scores and ident not in done and seconds <= remaining:
            tasks.append((scores[ident] * chance / seconds, ident, plan))

    if dim == "overworld":
        if not nearby:
            offer(ENCHANT, 75, 1, lambda: enchant(route, snap, inv, bag))
            if route.state["stage"] == 8:
                offer(BREW, 200, .5, lambda: fill_brewing_bottle(route, snap, inv, bag))
        offer(ADVENTURE + "sleep_in_bed", 18, 1, lambda: sleep(route, snap, nearby))
        offer(HUSBANDRY + "plant_seed", 35, 1, lambda: plant(route, snap, inv, bag, nearby))
        offer(HUSBANDRY + "breed_an_animal", 30, 1, lambda: breed(route, snap, bag))
        offer(HUSBANDRY + "fishy_business", 55, .8, lambda: fish(route, snap, inv, bag, nearby))
        offer(HUSBANDRY + "tactical_fishing", 25, .9, lambda: bucket_fish(route, snap, bag))
        offer(HUSBANDRY + "tame_an_animal", 30, .85, lambda: use_entity(route, snap, bag, "bone", {"wolf"}))
        offer(ADVENTURE + "trade", 40, .9, lambda: trade(route, snap, bag, nearby))
        offer(ADVENTURE + "use_lodestone", 35, 1, lambda: lodestone(route, snap, inv, bag, nearby))
        offer(HUSBANDRY + "make_a_sign_glow", 30, .9, lambda: glow_sign(route, snap, bag, nearby))
        offer(ADVENTURE + "shoot_arrow", 25, .85, lambda: shoot(route, snap, bag))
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
            if not route.probe.deferred(action.name, action_key(action)):
                return [(ident, action, rank)]
    combat = ADVENTURE + "kill_a_mob"
    if (not route.mob and dim == "overworld" and combat in scores and combat not in done
            and remaining > 40 and snap.status.get("health", 0) >= 16
            and (bag["diamond_sword"] or bag["iron_sword"] or bag["stone_sword"])):
        targets = await route.entities(snap, {"zombie", "spider"}, 8)
        if len(targets) == 1:
            route.mob = targets[0][0]["name"]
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
        if action := await route.dig(snap, inv, bag, point, block, item, nearby=nearby):
            return action
    return None


async def sleep(route, snap, nearby):
    if snap.status.get("is_day") is not False or snap.status.get("is_sleeping"):
        return None
    beds = {f"{color}_bed" for color in ("white", "orange", "magenta", "light_blue", "yellow", "lime",
                                        "pink", "gray", "light_gray", "cyan", "purple", "blue", "brown",
                                        "green", "red", "black")}
    for name, point in await route.hits(snap, beds, 4 if nearby else 16):
        if action := await route.interact(snap, point, name, "", "夜间睡床", "route_sleep", nearby=nearby):
            return action
    return None


async def plant(route, snap, inv, bag, nearby):
    if not bag["wheat_seeds"]:
        return None
    for name, point in await route.hits(snap, {"farmland"}, 4 if nearby else 12):
        if (await route.probe.block(snap, add(point, dy=1))).get("name") in AIR:
            if action := await route.interact(snap, point, name, "wheat_seeds", "在耕地播种",
                                             "spend", expected="wheat_seeds", nearby=nearby):
                return action
    hoe = next((name for name in bag if name.endswith("_hoe") and bag[name]), None)
    if not hoe:
        if not nearby and stock(bag, "@planks") >= 2 and bag["stick"] >= 2:
            return await route.need(snap, inv, bag, "wooden_hoe")
        return None
    for name, point in await route.hits(snap, {"grass_block", "dirt"}, 4 if nearby else 8):
        if point != add(cell(snap.pos), dy=-1) and (await route.probe.block(snap, add(point, dy=1))).get("name") in AIR:
            if action := await route.interact(snap, point, name, hoe, "用锄头翻土", nearby=nearby):
                return action
    return None


async def fish(route, snap, inv, bag, nearby):
    for _, point in await route.hits(snap, {"water"}, 8 if nearby else 16):
        if not 3 <= math.dist(snap.pos, point) <= 10 or not (await route.probe.floor_check(snap, cell(snap.pos))).safe:
            continue
        if not bag["fishing_rod"]:
            if not nearby and bag["stick"] >= 3 and bag["string"] >= 2:
                return await route.need(snap, inv, bag, "fishing_rod")
            return None
        if not route.probe.deferred("use_item", point):
            return Action("use_item", {"item": "fishing_rod", "target": {"pos": list(point)}, "timeout": 45000},
                          "在岸边钓鱼", "route_fish", evidence=point)
    return None


async def entity_action(route, snap, entity, point, item, summary, *, nearby=True):
    ident = entity["id"]
    if route.probe.deferred("interact", ident):
        return None
    if math.dist(snap.pos, point) > 3:
        if not nearby:
            return await route.strategy.move_toward(snap, cell(point), "沿安全路点靠近目标")
        return None
    return Action("interact", {"entity_id": ident, "item": item}, summary, "route_entity",
                  evidence=cell(point))


async def use_entity(route, snap, bag, item, names):
    if bag[item]:
        for entity, point in await route.entities(snap, names, 5):
            if action := await entity_action(route, snap, entity, point, item, "对生物使用 " + item):
                return action
    return None


async def bucket_fish(route, snap, bag):
    if bag["water_bucket"] and (await route.probe.floor_check(snap, cell(snap.pos))).safe:
        return await use_entity(route, snap, bag, "water_bucket", {"cod", "salmon", "pufferfish", "tropical_fish"})
    if route.state["stage"] >= 8 and bag["bucket"]:
        fish = await route.entities(snap, {"cod", "salmon", "pufferfish", "tropical_fish"}, 5)
        if fish:
            for point in await sources(route, snap, "water", nearby=True):
                if action := await route.interact(snap, point, "water", "bucket", "装取捕鱼用水",
                                                 "gain", expected="water_bucket", nearby=True):
                    return action
    return None


async def breed(route, snap, bag):
    food = {"cow": "wheat", "sheep": "wheat", "pig": "carrot", "chicken": "wheat_seeds"}
    targets = await route.entities(snap, food, 5) if any(bag[name] for name in food.values()) else ()
    for entity, point in targets:
        name = entity.get("name")
        item = food.get(name)
        if not item or not bag[item]:
            continue
        other = [(e, p) for e, p in targets if e["id"] != entity["id"] and e.get("name") == name
                 and math.dist(p, point) <= 4]
        if not other:
            continue
        known = route.state.get("fed") or {}
        if bag[item] >= 2 or any(known.get(str(e["id"]), 0) > time.time() - 40 for e, _ in other):
            if known.get(str(entity["id"]), 0) <= time.time() - 40:
                if action := await entity_action(route, snap, entity, point, item, "喂食同种动物"):
                    return action
    return None


async def lodestone(route, snap, inv, bag, nearby):
    for name, point in await route.hits(snap, {"lodestone"}, 4 if nearby else 24):
        if bag["compass"]:
            if action := await route.interact(snap, point, name, "compass", "以磁石校准指南针", nearby=nearby):
                return action
        elif not nearby and bag["iron_ingot"] >= 4 and bag["redstone"]:
            return await route.need(snap, inv, bag, "compass")
    return None


async def glow_sign(route, snap, bag, nearby):
    if not bag["glow_ink_sac"]:
        return None
    signs = {wood + suffix for wood in ("oak", "spruce", "birch", "jungle", "acacia", "dark_oak", "mangrove",
                                       "crimson", "warped", "cherry", "bamboo", "pale_oak")
             for suffix in ("_sign", "_wall_sign", "_hanging_sign", "_wall_hanging_sign")}
    for name, point in await route.hits(snap, signs, 4 if nearby else 12):
        if action := await route.interact(snap, point, name, "glow_ink_sac", "用螢光墨囊处理告示牌",
                                         "spend", expected="glow_ink_sac", nearby=nearby):
            return action
    return None


async def shoot(route, snap, bag):
    if not bag["bow"] or not bag["arrow"]:
        return None
    targets = await route.entities(snap, {"zombie", "spider", "skeleton"}, 12)
    if len(targets) != 1:
        return None
    entity, point = targets[0]
    ident = entity["id"]
    if 5 <= math.dist(snap.pos, point) <= 12 and not route.probe.deferred("shoot", ident):
        return Action("shoot", {"entity_id": ident, "weapon": "bow", "charge_ms": 1000},
                      "从安全站位向敌对生物射箭", "route_shoot", evidence=cell(point))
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
            home = cell(snap.pos)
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


async def enchant(route, snap, inv, bag):
    if snap.status.get("xp_level", 0) < 1:
        return None
    hits = await route.hits(snap, {"enchanting_table"}, 24)
    if not hits:
        if not bag["lapis_lazuli"]:
            return await route.strategy.gather(snap, inv, bag, "lapis_lazuli", local_only=True)
        if bag["diamond"] < 2 and not bag["enchanting_table"]:
            return None
        if bag["enchanting_table"]:
            home = cell(snap.pos)
            for dx, dz in CARDINAL:
                if action := await place(route, snap, add(home, dx * 2, 0, dz * 2), "enchanting_table"):
                    return action
            return None
        if bag["obsidian"] < 4:
            return await liquids(route, snap, inv, bag, {LAVA_BUCKET}, opportunistic=False, reserve=4)
        if bag["book"] or (bag["leather"] and (bag["paper"] >= 3 or bag["sugar_cane"] >= 3)):
            return await route.need(snap, inv, bag, "enchanting_table")
        return None
    block, point = hits[0]
    target = {"pos": list(point)}
    reach = await route.reach(snap, point, "靠近附魔台")
    if reach is not True:
        return reach
    if not bag["lapis_lazuli"]:
        return await route.strategy.gather(snap, inv, bag, "lapis_lazuli", local_only=True)
    item = next((row["name"] for row in inv.get("items") or ()
                 if row.get("name") in {"diamond_sword", "diamond_pickaxe", "iron_pickaxe",
                                        "stone_pickaxe", "book", "bow"}
                 and not row.get("enchantments")), None)
    if not item:
        return None
    # Closing the enchanting window returns its inputs, so submit the operations together.
    return window(target, "完成首次附魔并取回装备", block=block, point=point, ops=[
        {"op": "put", "item": item, "count": 1, "to": "item", "enchanted": False},
        {"op": "put", "item": "lapis_lazuli", "count": 1, "to": "lapis"},
        {"op": "select", "option": 0}, {"op": "take", "from": "item"},
    ], verify="route_enchant")


def cached_window(route, snap, target):
    if route.window_view and route.window_view[:2] == (snap.scope, target):
        return route.window_view[2]
    return {}


async def trade(route, snap, bag, nearby):
    for entity, point in await route.entities(snap, {"villager"}, 4 if nearby else 16):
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
    return None


async def brew(route, snap, inv, bag):
    # A bottle of awkward potion is sufficient when it is taken from the brewing stand.
    ingredients = {"nether_wart", "blaze_powder"}
    hits = await route.hits(snap, {"brewing_stand"}, 20)
    if not hits:
        has_water = any(it.get("potion") == "water" for it in inv.get("items") or ())
        if has_water and all(bag[i] for i in ingredients):
            if bag["brewing_stand"]:
                home = cell(snap.pos)
                for dx, dz in CARDINAL:
                    if action := await place(route, snap, add(home, dx * 2, 0, dz * 2), "brewing_stand"):
                        return action
            elif bag["blaze_rod"] > route.blaze_needed(bag) and bag["cobblestone"] >= 3:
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
