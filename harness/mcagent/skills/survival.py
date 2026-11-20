"""Food, support blocks and item actions available to ordinary skills."""

from ..api import MinecraftError


FOODS = {"bread", "apple", "baked_potato", "carrot", "cooked_beef", "cooked_porkchop",
         "cooked_chicken", "cooked_mutton", "cooked_rabbit", "cooked_cod", "cooked_salmon",
         "golden_carrot", "melon_slice", "sweet_berries", "dried_kelp", "beef", "porkchop", "mutton", "chicken"}
HEALING_FOODS = {"golden_apple", "enchanted_golden_apple"}
FOODS |= HEALING_FOODS
FOOD_PRIORITY = ("cooked_beef", "cooked_porkchop", "golden_carrot", "bread", "baked_potato",
                 "cooked_mutton", "cooked_chicken", "cooked_rabbit", "cooked_salmon", "cooked_cod", "apple",
                 "carrot", "beef", "porkchop", "mutton", "melon_slice", "sweet_berries", "dried_kelp")
CRITICAL_HEALTH = 6
RECOVERED_HEALTH = 10
REGENERATION_FOOD = 18
FOOD_CROPS = {"carrots": ("carrot", 7), "sweet_berry_bush": ("sweet_berries", 3), "wheat": ("wheat", 7)}
FOOD_ANIMALS = {"cow": "beef", "pig": "porkchop", "sheep": "mutton", "chicken": "chicken"}
SOLID_FLOORS = {"stone", "cobblestone", "deepslate", "cobbled_deepslate", "grass_block", "dirt",
                "coarse_dirt", "rooted_dirt", "podzol", "granite", "diorite", "andesite", "stone_bricks",
                "mossy_cobblestone", "sandstone", "red_sandstone", "netherrack", "end_stone"}
SOLID_FLOORS |= {f"{wood}_{suffix}" for wood in ("oak", "birch", "spruce", "jungle", "acacia", "dark_oak",
                                                "mangrove", "cherry", "pale_oak") for suffix in ("planks", "log", "wood")}


def check_status(status):
    if status.get("ready") is not True:
        raise MinecraftError("not_ready", "角色尚未进入可操作世界")
    if status.get("alive") is not True:
        raise MinecraftError("dead", "角色未存活或存活状态未知")
    if status.get("busy"):
        raise MinecraftError("busy", "角色正在执行其他动作")


def food_to_eat(counts, hunger, health, rejected=()):
    healing = ("golden_apple", "enchanted_golden_apple")
    ordinary = FOOD_PRIORITY if type(hunger) in (int, float) and hunger < 20 else ()
    priority = (*healing, *ordinary) if health <= CRITICAL_HEALTH else (*ordinary, *healing)
    return next((item for item in priority if counts.get(item) and item not in rejected), None)


def food_crop_drop(block):
    item, age = FOOD_CROPS[block["name"]]
    properties = block.get("properties") or {}
    return item if block.get("mature") is True or str(properties.get("age")) == str(age) else None


def prepare_item_action(action, args, inventory):
    item = args.get("item")
    if not isinstance(item, str) or inventory["counts"].get(item, 0) < 1:
        raise MinecraftError("missing_item", "背包中没有要使用或装备的物品")
    if action == "use_item" and item not in FOODS:
        raise MinecraftError("unsupported_skill", "当前物品使用技能只支持已知安全食物")
    slot = args.get("slot", "hand")
    if action == "equip" and (not isinstance(slot, str) or slot not in {"hand", "off-hand", "head", "torso", "legs", "feet"}):
        raise MinecraftError("bad_args", "不支持的装备槽位")
    return {"kind": "food_consumed" if action == "use_item" else "equipped",
            "item": item, "slot": args.get("slot", "hand")}
