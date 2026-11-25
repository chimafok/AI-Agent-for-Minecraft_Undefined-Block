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
})
MINE_ORES = {block: (item, tier) for item, (blocks, tier) in MINERAL_TARGETS.items() for block in blocks}
MINERAL_DROPS = set(MINERAL_TARGETS)
