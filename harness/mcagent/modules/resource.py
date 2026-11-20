"""Resource module: turn the current task into concrete candidate actions.

Priority order (same as the design doc):
  1. safety supplies (food / weapon / armour)
  2. tools by tier
  3. stacking material
  4. the objective's own resources

Stacking blocks are scored, not hard-coded: hardness, how many we carry, whether
a later objective needs them, and how close they are.  Only the bag and the
observed blocks inside the snapshot are scored, so this stays O(items) instead
of walking the world.
"""
from __future__ import annotations

from dataclasses import dataclass

from ..strategy import GATHER_BLOCKS, SURPLUS_TARGETS


# Digging time is roughly proportional to hardness; low hardness = easy stack.
HARDNESS = {
    "dirt": 0.5, "sand": 0.5, "gravel": 0.6, "grass_block": 0.6,
    "cobblestone": 2.0, "stone": 1.5, "andesite": 1.5, "diorite": 1.5,
    "granite": 1.5, "deepslate": 3.0, "cobbled_deepslate": 3.5, "tuff": 1.5,
}
NEVER_STACK = {
    "crafting_table", "furnace", "chest", "torch", "bed", "coal", "charcoal",
    "iron_ingot", "raw_iron", "diamond", "stick", "string", "apple", "bread",
}

TOOL_TIERS = {
    "wooden_pickaxe": ("stone", "cobblestone"),
    "stone_pickaxe": ("iron_ore", "deepslate_iron_ore", "raw_iron"),
    "iron_pickaxe": ("diamond_ore", "deepslate_diamond_ore", "gold_ore",
                     "deepslate_gold_ore", "redstone_ore", "deepslate_redstone_ore"),
}


@dataclass
class Candidate:
    action: str
    args: dict
    priority: float = 0.0
    reason: str = ""
    source: str = "resource"


def stack_score(block_name: str, counts: dict, nearby=None) -> float:
    """How good is this block as a stacking block? Higher is better."""
    if block_name in NEVER_STACK:
        return -1.0
    score = 0.0
    hardness = HARDNESS.get(block_name, 3.0)
    score += 20.0 if hardness <= 1.0 else 10.0 if hardness <= 2.0 else 0.0
    carried = counts.get(block_name, 0)
    if carried >= 32:
        score += 15.0
    elif carried >= 8:
        score += 10.0
    elif carried > 0:
        score += 5.0
    if block_name in ("stone", "cobblestone", "cobbled_deepslate", "deepslate"):
        score += 10.0            # mining objectives need these anyway
    if nearby and any(b.get("name") == block_name for b in nearby):
        score += 10.0
    return score


def best_stack_block(snapshot) -> str | None:
    """Pick the cheapest block we can actually place right now."""
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    nearby = snapshot.data.get("blocks") or []
    best, best_score = None, 0.0
    for name, amount in counts.items():
        if amount <= 0:
            continue
        score = stack_score(name, counts, nearby)
        if score > best_score:
            best, best_score = name, score
    return best


def supply_candidates(snapshot) -> list[Candidate]:
    """Food / weapon / armour gaps come before anything else."""
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    out = []
    if not any(counts.get(item) for item in
               ("bread", "apple", "cooked_beef", "cooked_porkchop",
                "cooked_chicken", "beef", "porkchop", "carrot", "potato")):
        out.append(Candidate("find_blocks",
                             {"types": ["cow", "pig", "chicken", "sheep"],
                              "radius": 32, "limit": 6},
                             90.0, "food supply is empty", "supply"))
    if not counts.get("stone_sword") and not counts.get("iron_sword"):
        if counts.get("cobblestone", 0) >= 2 and counts.get("stick", 0) >= 1:
            out.append(Candidate("craft", {"item": "stone_sword", "count": 1},
                                 80.0, "no sword", "supply"))
    return out


def tool_candidates(snapshot) -> list[Candidate]:
    """Upgrade the pickaxe to the best tier the bag allows."""
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    out = []
    if counts.get("iron_ingot", 0) >= 3 and not counts.get("iron_pickaxe"):
        out.append(Candidate("craft", {"item": "iron_pickaxe", "count": 1},
                             85.0, "iron pickaxe affordable", "tool"))
    if counts.get("cobblestone", 0) >= 3 and not any(
            counts.get(t) for t in ("stone_pickaxe", "iron_pickaxe",
                                    "diamond_pickaxe")):
        out.append(Candidate("craft", {"item": "stone_pickaxe", "count": 1},
                             70.0, "stone pickaxe affordable", "tool"))
    return out


def gather_candidates(snapshot) -> list[Candidate]:
    """Objective materials, wood first because it gates every tier."""
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    out = []
    logs = sum(counts.get(name, 0) for name in GATHER_BLOCKS["log"])
    if logs < SURPLUS_TARGETS.get("log", 6):
        out.append(Candidate("find_blocks",
                             {"types": list(GATHER_BLOCKS["log"]),
                              "radius": 48, "limit": 8},
                             60.0, "wood below target", "gather"))
    return out


def candidates(snapshot) -> list[Candidate]:
    """All candidates, sorted by priority."""
    if snapshot is None:
        return []
    items = []
    items.extend(supply_candidates(snapshot))
    items.extend(tool_candidates(snapshot))
    items.extend(gather_candidates(snapshot))
    items.sort(key=lambda c: c.priority, reverse=True)
    return items
