from collections import Counter

from .achievement_rules import wearing_diamond_armor
from .minerals import MINERAL_TARGETS

WOODS = ("oak", "birch", "spruce", "jungle", "acacia", "dark_oak", "mangrove", "cherry", "pale_oak")
LOGS = {wood + "_log" for wood in WOODS}
PLANKS = {wood + "_planks" for wood in WOODS}
BRIDGE_BLOCKS = ("cobblestone", "cobbled_deepslate", "andesite", "diorite", "granite", "tuff",
                 "stone", "deepslate", "blackstone", "netherrack", "dirt", "coarse_dirt", "rooted_dirt",
                 "basalt", "smooth_basalt", "soul_soil", "nether_bricks", "red_nether_bricks")
DISCARDABLE_JUNK = ("rotten_flesh", "spider_eye", "poisonous_potato", "gunpowder", "ink_sac")
DISCARDABLE_MINERALS = (
    "redstone", "raw_copper", "copper_ingot",
    *sorted(MINERAL_TARGETS["redstone"][0] | MINERAL_TARGETS["raw_copper"][0]),
)
ANIMALS = {"cow": "beef", "pig": "porkchop", "sheep": "mutton"}
COOKED_MEAT = {
    "beef": "cooked_beef", "porkchop": "cooked_porkchop", "mutton": "cooked_mutton",
    "salmon": "cooked_salmon", "chicken": "cooked_chicken", "cod": "cooked_cod",
    "rabbit": "cooked_rabbit",
}
RAW_MEAT = frozenset(COOKED_MEAT)
LOW_FOOD_HEALTH = 12
MEAT_RESERVE = 8
# Minecraft Java 1.21.11 food points, in the existing preference order for ties.
FOOD_POINTS = {
    "cooked_beef": 8, "cooked_porkchop": 8, "cooked_mutton": 6, "cooked_chicken": 6,
    "baked_potato": 5, "bread": 5, "cooked_cod": 5, "cooked_salmon": 6,
    "apple": 4, "carrot": 3, "potato": 1, "beef": 3, "porkchop": 3, "mutton": 2,
    "cod": 2, "salmon": 2, "sweet_berries": 2,
    "rabbit_stew": 10, "pumpkin_pie": 8, "mushroom_stew": 6, "beetroot_soup": 6,
    "golden_carrot": 6, "cooked_rabbit": 5, "rabbit": 3, "melon_slice": 2,
    "cookie": 2, "glow_berries": 2, "beetroot": 1, "dried_kelp": 1,
}
FOOD_PRIORITY = tuple(sorted(FOOD_POINTS, key=FOOD_POINTS.__getitem__, reverse=True))
PICK_GROUPS = (("wooden_pickaxe", "golden_pickaxe"), ("stone_pickaxe", "copper_pickaxe"),
               ("iron_pickaxe",), ("diamond_pickaxe", "netherite_pickaxe"))
PICK_TIERS = {name: tier for tier, group in enumerate(PICK_GROUPS, 1) for name in group}
PICKS = tuple(PICK_TIERS)
PICK_DURABILITY = dict(zip(PICKS, (59, 32, 131, 190, 250, 1561, 2031)))
PICK_REPLACEMENT_TIERS = {
    "wooden_pickaxe": PICK_TIERS["iron_pickaxe"],
    "stone_pickaxe": PICK_TIERS["diamond_pickaxe"],
}


def count_items(inventory):
    result = Counter()
    for item in inventory.get("items") or ():
        name, count = item.get("name"), item.get("count")
        if isinstance(name, str) and type(count) is int and count > 0:
            result[name] += count
    return result


def inventory_cleanup_amounts(inventory, bag):
    amounts = {item: bag[item] for item in (*DISCARDABLE_JUNK, *DISCARDABLE_MINERALS) if bag.get(item, 0) > 0}
    for item in BRIDGE_BLOCKS:
        count = bag.get(item, 0)
        if 0 < count < 32:
            amounts[item] = count
        elif count > 64:
            amounts[item] = count - 64
    if bag.get("iron_boots", 0) > 0 and wearing_diamond_armor(inventory):
        amounts["iron_boots"] = bag["iron_boots"]
    amounts.update({item: bag[item] for item in obsolete_pickaxes(inventory, bag) if bag.get(item, 0) > 0})
    return amounts


def needs_food(status):
    food = status.get("food", 20)
    return food < 20 and (food <= 16 or status.get("health", 20) <= LOW_FOOD_HEALTH)


def can_eat(item, status):
    return (item in FOOD_POINTS and needs_food(status)
            and (item not in RAW_MEAT or status.get("health", 20) <= LOW_FOOD_HEALTH))


def stock(bag, item):
    if item == "@planks":
        return sum(bag.get(wood + "_planks", 0) for wood in WOODS)
    if item == "@log":
        return sum(bag.get(log, 0) for log in LOGS)
    if item == "@stone":
        return sum(bag.get(name, 0) for name in ("cobblestone", "cobbled_deepslate", "blackstone"))
    if item == "@bridge_blocks":
        return sum(bag.get(name, 0) for name in BRIDGE_BLOCKS)
    if item == "@coal":
        return bag.get("coal", 0) + bag.get("charcoal", 0)
    if item == "@meat":
        return sum(bag.get(name, 0) for name in ANIMALS.values())
    if item == "@gravel_drop":
        return bag.get("gravel", 0) + bag.get("flint", 0)
    return bag.get(item, 0)


def pick_choices(tier):
    return tuple(pick for pick, rank in PICK_TIERS.items() if rank >= tier)


def meets_pick_requirement(bag, tier):
    return tier == 0 or any(bag.get(pick, 0) > 0 for pick in pick_choices(tier))


def obsolete_pickaxes(inventory, bag):
    held = (inventory.get("held") or {}).get("name")
    best_tier = max((tier for pick, tier in PICK_TIERS.items() if bag.get(pick, 0) > 0 or pick == held), default=0)
    return tuple(pick for pick, replacement_tier in PICK_REPLACEMENT_TIERS.items() if best_tier >= replacement_tier)


def worn_pick(item):
    limit = PICK_DURABILITY.get(item.get("name"))
    used = item.get("durability_used", 0)
    return limit is not None and type(used) is int and limit - used <= max(8, limit // 5)
