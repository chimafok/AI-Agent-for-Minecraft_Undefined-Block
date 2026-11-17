"""基础配方的材料检查；任务选择和材料补齐仍由 Planner 负责。"""
from __future__ import annotations

from math import ceil

from ..api import MinecraftError

WOOD_TYPES = ("oak", "spruce", "birch", "jungle", "acacia", "dark_oak",
              "mangrove", "cherry", "pale_oak")
PLANKS = tuple(f"{wood}_planks" for wood in (*WOOD_TYPES, "crimson", "warped", "bamboo"))
RECIPES = {
    "crafting_table": (1, {"planks": 4}, False),
    "stick": (4, {"planks": 2}, False),
    "wooden_pickaxe": (1, {"planks": 3, "stick": 2}, True),
    "stone_pickaxe": (1, {"cobblestone": 3, "stick": 2}, True),
    "furnace": (1, {"cobblestone": 8}, True),
}
for _wood in WOOD_TYPES:
    RECIPES[f"{_wood}_planks"] = (4, {f"{_wood}_logs": 1}, False)
for _wood in ("crimson", "warped"):
    RECIPES[f"{_wood}_planks"] = (4, {f"{_wood}_logs": 1}, False)


def prepare_craft(args, inventory):
    """count 为期望产物数；一次配方可能产生多于 count 的物品。"""
    item, count = args.get("item"), args.get("count", 1)
    if not isinstance(item, str) or item not in RECIPES:
        raise MinecraftError("unsupported_recipe", "请使用已支持的具体物品 ID，例如 birch_planks",
                             {"item": item, "supported": sorted(RECIPES)})
    output, ingredients, table = RECIPES[item]
    batches = ceil(count / output)
    counts = inventory["counts"]
    missing = {}
    for material, amount in ingredients.items():
        required = amount * batches
        if material == "planks":
            available = sum(counts.get(name, 0) for name in PLANKS)
        elif material.endswith("_logs"):
            wood = material[:-5]
            suffixes = ("stem", "hyphae") if wood in {"crimson", "warped"} else ("log", "wood")
            names = [f"{prefix}{wood}_{suffix}" for prefix in ("", "stripped_") for suffix in suffixes]
            available = sum(counts.get(name, 0) for name in names)
        else:
            available = counts.get(material, 0)
        if available < required:
            missing[material] = {"required": required, "available": available}
    if missing:
        raise MinecraftError("missing_ingredients", "材料不足，需要重新规划补齐材料", {"missing": missing})
    if inventory.get("empty_slots") == 0:
        raise MinecraftError("inventory_full", "合成前需要预留背包空间")
    return {"kind": "inventory_gain", "item": item, "count": count,
            "expected_output": batches * output, "needs_table": table}
