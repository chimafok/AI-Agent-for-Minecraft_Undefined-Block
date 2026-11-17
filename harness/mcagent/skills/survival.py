"""执行前的生存检查；不猜测安全路线或自动使用未知食物。"""
from __future__ import annotations

from ..api import MinecraftError, _number

PICKAXE_BLOCKS = {"stone", "cobblestone", "deepslate", "cobbled_deepslate", "coal_ore"}
PICKAXES = {f"{material}_pickaxe" for material in ("wooden", "stone", "iron", "golden", "diamond", "netherite")}
FOODS = {"bread", "apple", "baked_potato", "carrot", "cooked_beef", "cooked_porkchop",
         "cooked_chicken", "cooked_mutton", "cooked_rabbit", "cooked_cod", "cooked_salmon",
         "golden_carrot", "melon_slice", "sweet_berries", "dried_kelp"}


def check_status(status):
    if status.get("ready") is not True:
        raise MinecraftError("not_ready", "角色尚未进入可操作世界")
    if status.get("alive") is not True:
        raise MinecraftError("dead", "角色未存活或存活状态未知")
    if status.get("busy"):
        raise MinecraftError("busy", "角色正在执行其他动作")


def check_survival(action, status, inventory, target=None):
    if action in {"dig", "move_to", "attack", "shoot"}:
        health, food = status.get("health"), status.get("food")
        if not _number(health) or not _number(food):
            raise MinecraftError("unknown_survival_state", "生命值或饥饿值未知，先重新观察")
        if health <= 6 or food <= 4:
            raise MinecraftError("survival_risk", "生命值或饥饿值过低，暂停高风险动作",
                                 {"health": health, "food": food})
        if target and target.get("risk", 0) >= 0.75:
            raise MinecraftError("survival_risk", "目标附近存在已观察到的高风险，需重新规划")
    if action == "dig" and target and target.get("name") in PICKAXE_BLOCKS:
        if not any(inventory["counts"].get(item, 0) for item in PICKAXES):
            raise MinecraftError("missing_tool", "采集该方块前需要镐，不能把破坏方块当成获得资源")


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
