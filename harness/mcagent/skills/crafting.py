"""基础配方的材料检查；任务选择和材料补齐仍由 Planner 负责。"""
from __future__ import annotations

from math import ceil
import time

from ..api import MinecraftError
from ..task_graph import RECIPES as STRATEGY_RECIPES

WOOD_TYPES = ("oak", "spruce", "birch", "jungle", "acacia", "dark_oak",
              "mangrove", "cherry", "pale_oak")
PLANKS = tuple(f"{wood}_planks" for wood in (*WOOD_TYPES, "crimson", "warped", "bamboo"))
LOGS = [f"{wood}_{suffix}" for wood in WOOD_TYPES for suffix in ("log", "wood")]
RECIPES = {
    "crafting_table": (1, {"planks": 4}, False),
    "stick": (4, {"planks": 2}, False),
    "wooden_pickaxe": (1, {"planks": 3, "stick": 2}, True),
    "stone_pickaxe": (1, {"cobblestone": 3, "stick": 2}, True),
    "furnace": (1, {"cobblestone": 8}, True),
}
for _item, _recipe in STRATEGY_RECIPES.items():
    if _item != "planks" and _recipe["station"] in (None, "crafting_table"):
        RECIPES.setdefault(_item, (_recipe["output"], _recipe["inputs"], _recipe["station"] == "crafting_table"))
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


class WorkbenchSkill:
    """连续木材加工技能；每次依据最新背包与候选选择下一步，不调用模型。"""

    def __init__(self, *, clock=time.monotonic, target_cooldown=30):
        self.clock, self.target_cooldown = clock, target_cooldown
        self.failed_targets = {}

    def decide(self, observation):
        world = observation["world"]
        counts = world["inventory"]["counts"]
        if sum(counts.get(item, 0) for item in PLANKS) >= 4:
            return {"reason": "确定性技能：已有四块木板，直接合成工作台", "action": "craft",
                    "args": {"item": "crafting_table", "count": 1}}
        for wood in WOOD_TYPES:
            if any(counts.get(f"{prefix}{wood}_{suffix}", 0)
                   for prefix in ("", "stripped_") for suffix in ("log", "wood")):
                return {"reason": "确定性技能：将已有原木加工为对应木板", "action": "craft",
                        "args": {"item": f"{wood}_planks", "count": 4}}
        dimension = world.get("status", {}).get("dimension")
        for row in observation.get("recent", []):
            if (row.get("error") or {}).get("code") not in {
                    "stalled", "path_not_found", "out_of_reach", "dig_unconfirmed", "protected_region"}:
                continue
            args = row.get("args") or {}
            pos = args.get("pos")
            if not isinstance(pos, list) or len(pos) != 3:
                continue
            key = (dimension, *pos)
            previous = self.failed_targets.get(key)
            step = row.get("step")
            if previous is None or (isinstance(step, int) and step != previous[1]):
                self.failed_targets[key] = (self.clock() + self.target_cooldown, step)
                if len(self.failed_targets) > 512:
                    self.failed_targets.pop(next(iter(self.failed_targets)))
        for target in world.get("candidates", []):
            key = (dimension, *target.get("pos", []))
            if (target.get("name") in LOGS and "dig" in target
                    and self.failed_targets.get(key, (0, None))[0] <= self.clock()):
                return {"reason": "确定性技能：采集已观察且不在失败冷却中的原木", "action": "dig",
                        "args": dict(target["dig"])}
        return {"reason": "确定性技能：重新查找可用原木目标", "action": "find_blocks",
                "args": {"types": LOGS, "radius": 24, "limit": 20}}
