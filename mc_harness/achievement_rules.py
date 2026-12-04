STORY = "minecraft:story/"
NETHER = "minecraft:nether/"
END = "minecraft:end/"
ADVENTURE = "minecraft:adventure/"
HUSBANDRY = "minecraft:husbandry/"
BREED_ANIMAL = HUSBANDRY + "breed_an_animal"
BREEDING_FOOD = {"cow": "wheat", "sheep": "wheat", "pig": "carrot", "chicken": "wheat_seeds"}
BREEDING_SECONDS = 30
COLORS = ("white", "orange", "magenta", "light_blue", "yellow", "lime", "pink", "gray", "light_gray",
          "cyan", "purple", "blue", "brown", "green", "red", "black")
ENTER_END = STORY + "enter_the_end"
STRONGHOLD = STORY + "follow_ender_eye"
END_CITY = END + "find_end_city"
ELYTRA = END + "elytra"
ENCHANT = STORY + "enchant_item"
SLEEP = ADVENTURE + "sleep_in_bed"
PLANT = HUSBANDRY + "plant_seed"
FISH = HUSBANDRY + "fishy_business"
BUCKET_FISH = HUSBANDRY + "tactical_fishing"
OVERWORLD_REQUIRED = frozenset({ENCHANT, SLEEP, PLANT, FISH, BREED_ANIMAL})
LAVA_BUCKET = STORY + "lava_bucket"
CRYING = NETHER + "obtain_crying_obsidian"
ANCIENT = NETHER + "obtain_ancient_debris"
FORTRESS = NETHER + "find_fortress"
BLAZE = NETHER + "obtain_blaze_rod"
NETHERITE_ARMOR = NETHER + "netherite_armor"
BASTION = NETHER + "find_bastion"
BASTION_LOOT = NETHER + "loot_bastion"
WITHER_SKULL = NETHER + "get_wither_skull"
NETHER_BIOMES = NETHER + "explore_nether"
NETHERITE_HOE = HUSBANDRY + "obtain_netherite_hoe"
SPYGLASS_GHAST = ADVENTURE + "spyglass_at_ghast"
NETHERITE_TEMPLATE = "netherite_upgrade_smithing_template"
PIGLIN_BARTER = NETHER + "distract_piglin"
RESPAWN_ANCHOR = NETHER + "charge_respawn_anchor"
BREW = NETHER + "brew_potion"
LODESTONE = ADVENTURE + "use_lodestone"
EARLY_DIAMOND_PICKAXES = 2
DIAMOND_ARMOR = (
    ("head", "head", "diamond_helmet"),
    ("chest", "torso", "diamond_chestplate"),
    ("legs", "legs", "diamond_leggings"),
    ("feet", "feet", "diamond_boots"),
)
IRON_ARMOR = STORY + "obtain_armor"
UPGRADE_TOOLS = STORY + "upgrade_tools"
PORTAL_TYPES = {"nether_portal"}
SLOT_NAMES = {item: observed for observed, _, item in DIAMOND_ARMOR}
SLOT_NAMES["iron_boots"] = "feet"
FORTRESS_BLOCKS = {"nether_bricks", "nether_brick_fence", "nether_brick_stairs", "spawner"}
CITY_BLOCKS = {"purpur_block", "purpur_pillar", "purpur_stairs", "end_rod"}


def add(point, dx=0, dy=0, dz=0):
    return point[0] + dx, point[1] + dy, point[2] + dz


def wearing_diamond_armor(inventory):
    armor = inventory.get("armor") or {}
    return all((armor.get(slot) or {}).get("name") == item for slot, _, item in DIAMOND_ARMOR)
