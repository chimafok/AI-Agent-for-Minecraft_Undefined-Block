from collections import Counter

WOODS = ("oak", "birch", "spruce", "jungle", "acacia", "dark_oak", "mangrove", "cherry", "pale_oak")
LOGS = {wood + "_log" for wood in WOODS}
PLANKS = {wood + "_planks" for wood in WOODS}
BRIDGE_BLOCKS = ("cobblestone", "cobbled_deepslate", "andesite", "diorite", "granite", "tuff",
                 "stone", "deepslate", "blackstone", "netherrack", "dirt", "coarse_dirt", "rooted_dirt")
ANIMALS = {"cow": "beef", "pig": "porkchop", "sheep": "mutton"}
PICK_GROUPS = (("wooden_pickaxe", "golden_pickaxe"), ("stone_pickaxe", "copper_pickaxe"),
               ("iron_pickaxe",), ("diamond_pickaxe", "netherite_pickaxe"))
PICK_TIERS = {name: tier for tier, group in enumerate(PICK_GROUPS, 1) for name in group}
PICKS = tuple(PICK_TIERS)
PICK_DURABILITY = dict(zip(PICKS, (59, 32, 131, 190, 250, 1561, 2031)))


def count_items(inventory):
    result = Counter()
    for item in inventory.get("items") or ():
        name, count = item.get("name"), item.get("count")
        if isinstance(name, str) and type(count) is int and count > 0:
            result[name] += count
    return result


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
    return bag.get(item, 0)


def pick_choices(tier):
    return tuple(pick for pick, rank in PICK_TIERS.items() if rank >= tier)


def worn_pick(item):
    limit = PICK_DURABILITY.get(item.get("name"))
    used = item.get("durability_used", 0)
    return limit is not None and type(used) is int and limit - used <= max(8, limit // 5)
