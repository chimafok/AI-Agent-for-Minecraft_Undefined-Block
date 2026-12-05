MINERAL_TARGETS = {
    item: ({ore + "_ore", "deepslate_" + ore + "_ore"}, tier)
    for ore, item, tier in (
        ("coal", "coal", 1),
        ("copper", "raw_copper", 2),
        ("iron", "raw_iron", 2),
        ("gold", "raw_gold", 3),
        ("lapis", "lapis_lazuli", 2),
        ("redstone", "redstone", 3),
        ("emerald", "emerald", 3),
        ("diamond", "diamond", 3),
    )
}
MINERAL_TARGETS.update({
    "gold_nugget": ({"nether_gold_ore"}, 1),
    "quartz": ({"nether_quartz_ore"}, 1),
    "ancient_debris": ({"ancient_debris"}, 4),
    "amethyst_shard": ({"amethyst_cluster"}, 3),
    "obsidian": ({"obsidian"}, 4),
})
MINE_ORES = {block: (item, tier) for item, (blocks, tier) in MINERAL_TARGETS.items() for block in blocks}
MINERAL_DROPS = set(MINERAL_TARGETS)
# Strategy uses one mining and collection pipeline; these tables hold the
# unavoidable per-mineral differences in reach, depth and companion pickups.
MINERAL_FUEL_RESERVE = {"raw_iron", "diamond"}
MINERAL_COMPANION_ITEMS = {"diamond": {"raw_iron", "coal"}}
MINERAL_FACE_REACH = dict.fromkeys(MINERAL_TARGETS, 4.1)
MINERAL_FACE_REACH["diamond"] = 3.3
MINERAL_SEARCH_LEVEL = dict.fromkeys(MINERAL_TARGETS, 14)
MINERAL_SEARCH_LEVEL.update({"diamond": -54, "redstone": -54})

VEIN_FOLLOW_LIMIT = 32
VEIN_ALWAYS = {"diamond"}
VEIN_NEVER = {"raw_copper", "redstone", "quartz", "obsidian"}


def follows_vein(item, quantity):
    if item in VEIN_NEVER:
        return False
    return item in VEIN_ALWAYS or quantity < VEIN_FOLLOW_LIMIT


def vein_neighbors(point):
    x, y, z = point
    return {
        (x + dx, y + dy, z + dz)
        for dx in (-1, 0, 1) for dy in (-1, 0, 1) for dz in (-1, 0, 1)
        if (dx, dy, dz) != (0, 0, 0)
    }
