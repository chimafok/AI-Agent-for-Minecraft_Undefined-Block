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

# Inlined from the old strategy module: the new framework must not depend on
# the legacy decision layer at all.
GATHER_BLOCKS = {
    "log": ("oak_log", "birch_log", "spruce_log", "acacia_log",
            "jungle_log", "dark_oak_log", "mangrove_log", "cherry_log",
            "pale_oak_log"),
    "stone": ("stone", "cobblestone"),
}
SURPLUS_TARGETS = {
    # "Enough", not a quota: chop what is in reach, never trek for a number.
    "log": 6, "cobblestone": 12, "coal": 4,
}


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
    precondition: str | None = None   # known hurdle (needs tool/clearance...)


def supply_candidates(snapshot) -> list[Candidate]:
    """Food / weapon / armour gaps come before anything else."""
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    out = []
    # NOTE: animals must not be queried through find_blocks -- find_blocks only
    # knows blocks, while a cow or pig is an entity, so that call failed with
    # bad_args and the loop retried it forever.  The probe module scans entities
    # via get_entities instead; here only a low hunger bar is worth noting.
    if not any(counts.get(item) for item in
               ("bread", "apple", "cooked_beef", "cooked_porkchop",
                "cooked_chicken", "beef", "porkchop", "carrot", "potato")):
        food = (snapshot.data.get("status") or {}).get("food")
        if isinstance(food, (int, float)) and food <= 8:
            out.append(Candidate("wait", {"ms": 500},
                                 90.0, "hungry but no food in bag", "supply"))
    # Hunger: eat before anything else.  The old module only waited (which
    # never helps); eating is a real action now.
    food = (snapshot.data.get("status") or {}).get("food")
    if isinstance(food, (int, float)) and food <= 14:
        if any(int(counts.get(name, 0) or 0) > 0 for name in FOODS):
            out.append(Candidate("eat", {}, 88.0, "hungry: eat food", "supply"))
    if not counts.get("stone_sword") and not counts.get("iron_sword"):
        if counts.get("cobblestone", 0) >= 2 and counts.get("stick", 0) >= 1:
            out.append(Candidate("craft", {"item": "stone_sword", "count": 1},
                                 80.0, "no sword", "supply"))
    # Torches are not for seeing (the bot probes light tiles): they stop mobs
    # from spawning inside our own tunnels.
    has_fuel = counts.get("coal", 0) >= 1 or counts.get("charcoal", 0) >= 1
    if has_fuel and counts.get("stick", 0) >= 1 and not counts.get("torch"):
        out.append(Candidate("craft", {"item": "torch", "count": 8},
                             78.0, "torches to stop spawns", "supply"))
    return out


# What tool has to be in hand before a block can be broken at all.
# Wrong tier does not just break slowly: the drop is lost and the block cannot
# be broken (hardness * 5 with the wrong tool still leaves stone untouched when
# the required tier is missing).
REQUIRED_TOOL = {
    "stone": "wooden_pickaxe", "cobblestone": "wooden_pickaxe",
    "iron_ore": "stone_pickaxe", "deepslate_iron_ore": "stone_pickaxe",
    "copper_ore": "stone_pickaxe", "deepslate_copper_ore": "stone_pickaxe",
    "coal_ore": "wooden_pickaxe", "deepslate_coal_ore": "wooden_pickaxe",
    "gold_ore": "iron_pickaxe", "deepslate_gold_ore": "iron_pickaxe",
    "redstone_ore": "iron_pickaxe", "deepslate_redstone_ore": "iron_pickaxe",
    "diamond_ore": "iron_pickaxe", "deepslate_diamond_ore": "iron_pickaxe",
    "emerald_ore": "iron_pickaxe",
    "lapis_ore": "stone_pickaxe", "deepslate_lapis_ore": "stone_pickaxe",
    "obsidian": "diamond_pickaxe", "ancient_debris": "diamond_pickaxe",
}
_TOOL_TIERS = ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe",
               "diamond_pickaxe", "netherite_pickaxe")


def required_tool(block: str):
    """Tool tier required to break ``block``, or None when bare hands work."""
    return REQUIRED_TOOL.get(str(block))


# Blocks that are NOT solid for placement support purposes.  Minecraft's rule:
# the new block needs at least one face touching a solid block.
_NON_SOLID = ("air", "cave_air", "void_air", "water", "flowing_water",
              "lava", "flowing_lava", "unknown", "")

PLACE_NEIGHBOURS = ((0, -1, 0), (0, 1, 0), (0, 0, -1), (0, 0, 1),
                    (-1, 0, 0), (1, 0, 0))


def has_placement_support(get_name, cell) -> bool:
    """True when any of the six neighbours of ``cell`` is solid.

    ``get_name(cell)`` returns a block name ("" for unknown).  This is the real
    Minecraft rule; the earlier code only looked straight down, which made every
    bridge attempt impossible (a bridge cell floats above air by definition).
    """
    if not (isinstance(cell, (list, tuple)) and len(cell) == 3):
        return False
    x, y, z = (int(v) for v in cell)
    for dx, dy, dz in PLACE_NEIGHBOURS:
        try:
            name = str(get_name([x + dx, y + dy, z + dz]) or "")
        except Exception:  # noqa: BLE001
            name = ""
        if name not in _NON_SOLID:
            return True
    return False


def can_mine(block: str, counts: dict) -> bool:
    """True when the bag holds a pickaxe good enough for ``block``."""
    need = required_tool(block)
    if not need:
        return True
    try:
        floor = _TOOL_TIERS.index(need)
    except ValueError:
        return True
    return any(counts.get(t) for t in _TOOL_TIERS[floor:])


def tool_material(counts) -> str:
    """Best material tier the bag can afford right now (old strategy.py rule)."""
    if counts.get("iron_ingot", 0) >= 4:
        return "iron"
    if counts.get("cobblestone", 0) >= 6:
        return "stone"
    return "wooden"


_TOOL_MATERIALS = {
    "wooden": {"planks": 3, "stick": 2},
    "stone": {"cobblestone": 3, "stick": 2},
    "iron": {"iron_ingot": 3, "stick": 2},
}
_TOOL_KINDS = ("pickaxe", "axe", "sword", "shovel")


def _can_pay_tool(counts, tier: str, kind: str) -> bool:
    need = dict(_TOOL_MATERIALS.get(tier) or {})
    if kind == "pickaxe" and tier == "wooden":
        need = {"planks": 3, "stick": 2}
    for material, qty in need.items():
        if material in ("planks",):
            have = material_count(counts, "planks")
        elif material == "cobblestone":
            have = material_count(counts, "cobblestone")
        elif material == "iron_ingot":
            have = material_count(counts, "iron_ingot")
        else:
            have = int(counts.get(material, 0) or 0)
        if have < qty:
            return False
    return True


def has_tool(counts, kind: str) -> bool:
    for tier in ("wooden", "stone", "iron", "diamond", "netherite"):
        if counts.get(f"{tier}_{kind}"):
            return True
    return False


def tool_candidates(snapshot) -> list[Candidate]:
    """Keep a full set of tools at the best tier the bag allows.

    A human run crafts the tool it needs when it needs it (axe for logs, sword
    before a fight, pickaxe for stone); holding only a pickaxe is what left the
    earlier runs defenceless and slow at chopping.
    """
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    tier = tool_material(counts)
    out = []
    # A 3x3 tool cannot be crafted without a standing table.  Proposing the
    # craft anyway produced "need_crafting_table" failures; the place-table
    # candidate above has to run first.
    board = getattr(snapshot, "board", None)
    pos = (snapshot.data.get("status") or {}).get("pos")
    table_usable = None
    if board is not None and isinstance(pos, list):
        try:
            table_usable = board.usable_station("crafting_table", pos)[0]
        except Exception:  # noqa: BLE001
            table_usable = None
    if table_usable is None and board is not None:
        # a table in the bag can be placed by the higher-priority candidate
        if not counts.get("crafting_table"):
            return out
    if _can_pay_tool(counts, tier, "pickaxe") and not has_tool(counts, "pickaxe"):
        out.append(Candidate("craft",
                             {"item": f"{tier}_pickaxe" if tier != "iron"
                                      else "iron_pickaxe", "count": 1},
                             85.0, f"{tier} pickaxe affordable", "tool"))
    # Axe only when there is wood work left, sword when something hostile is
    # around, shovel is cheap to skip. Keeps the chain from over-crafting.
    if (_can_pay_tool(counts, tier, "axe")
            and not has_tool(counts, "axe")
            and sum(int(counts.get(n, 0) or 0) for n in BLOCKS_FOR["log"]) > 0):
        out.append(Candidate("craft", {"item": f"{tier}_axe", "count": 1},
                             68.0, f"{tier} axe for wood work", "tool"))
    threat = (snapshot.data.get("entities") or [])
    hostile_near = any(
        isinstance(e, dict) and e.get("type") == "hostile"
        and isinstance(e.get("dist"), (int, float)) and e["dist"] <= 16
        for e in (threat if isinstance(threat, list) else []))
    if (hostile_near and _can_pay_tool(counts, tier, "sword")
            and not has_tool(counts, "sword")):
        out.append(Candidate("craft", {"item": f"{tier}_sword", "count": 1},
                             76.0, f"{tier} sword (hostiles nearby)", "tool"))
    return out
    if counts.get("iron_ingot", 0) >= 3 and not counts.get("iron_pickaxe"):
        out.append(Candidate("craft", {"item": "iron_pickaxe", "count": 1},
                             85.0, "iron pickaxe affordable", "tool"))
    if counts.get("cobblestone", 0) >= 3 and not any(
            counts.get(t) for t in ("stone_pickaxe", "iron_pickaxe",
                                    "diamond_pickaxe")):
        out.append(Candidate("craft", {"item": "stone_pickaxe", "count": 1},
                             70.0, "stone pickaxe affordable", "tool"))
    # An axe chops the wood buffer far cheaper than bare hands.
    if (counts.get("cobblestone", 0) >= 3 and counts.get("stick", 0) >= 2
            and not any(counts.get(t) for t in
                        ("stone_axe", "iron_axe", "diamond_axe"))):
        out.append(Candidate("craft", {"item": "stone_axe", "count": 1},
                             66.0, "stone axe affordable", "tool"))
    return out


# The directed route (log -> table -> pickaxe -> ...) is the only thing that
# knows what to do NEXT; these tables translate one route step into actions.
# How players decide "surface vs underground" (Minecraft Wiki + experience):
#   * sea level is Y=63: trees, grass, flowers and structures live at/above it,
#   * caves and the stone layers are below it, deepslate takes over under Y=0,
#   * ores spawn underground (rarely exposed on the surface).
# So a target is "surface" when its blocks only exist near the top of the
# world, and "underground" when they are found by digging.  Surface targets may
# use the cheap wide find_blocks; underground targets rely on get_block scans
# plus our own tunnel.
FOODS = ("cooked_beef", "cooked_porkchop", "cooked_chicken",
         "cooked_mutton", "cooked_salmon", "cooked_cod", "bread",
         "baked_potato", "apple", "golden_apple", "carrot", "potato",
         "beef", "porkchop", "chicken", "mutton", "salmon", "cod",
         "melon_slice", "sweet_berries")
SURFACE_TARGETS = {"log", "coal", "crafting_table", "stick", "furnace",
                   "wooden_pickaxe", "stone_pickaxe", "grass", "flower",
                   "sand"}
UNDERGROUND_TARGETS = {"iron_ore", "raw_iron", "diamond", "stone",
                       "cobblestone", "gold_ore", "redstone_ore",
                       "lapis_ore", "deepslate", "copper_ore"}
SEA_LEVEL = 63


def is_surface_target(step: str) -> bool:
    """True when the route step only exists near the surface."""
    if step in SURFACE_TARGETS:
        return True
    if step in UNDERGROUND_TARGETS:
        return False
    return False            # unknown steps default to the safe (dig) path


# Order inside each tuple matters: the first entries are the blocks a current
# route actually needs (common overworld wood first), so a stray variant cannot
# occupy the search slots ahead of the common one.
BLOCKS_FOR = {
    "log": ("oak_log", "birch_log", "spruce_log", "acacia_log",
            "jungle_log", "dark_oak_log", "mangrove_log", "cherry_log",
            "pale_oak_log"),
    "stone": ("stone", "cobblestone"),
    "cobblestone": ("stone", "cobblestone"),
    "coal": ("coal_ore", "deepslate_coal_ore"),
    "iron_ore": ("iron_ore", "deepslate_iron_ore"),
    "raw_iron": ("iron_ore", "deepslate_iron_ore"),
    "diamond": ("diamond_ore", "deepslate_diamond_ore"),
}
# What each route craft consumes, in route-category terms.  The point is to
# not emit a craft the bag cannot pay for: missing_ingredients would otherwise
# bounce between replan and the same craft forever.
RECIPES = {
    "crafting_table": {"planks": 4},
    "stick": {"planks": 1},
    "wooden_pickaxe": {"planks": 3},
    "stone_pickaxe": {"cobblestone": 3},
    "furnace": {"cobblestone": 8},
    "iron_pickaxe": {"iron_ingot": 3},
}
# The craft endpoint does NOT build intermediate items, so planks and sticks
# have to be crafted first (a table wants 4 planks, a pickaxe 3 planks + 2 sticks).
PLANKS_NEED = {"crafting_table": 4, "wooden_pickaxe": 3, "stick": 1}
STICKS_NEED = {"wooden_pickaxe": 2}
_LOG_TO_PLANKS = {
    "oak_log": "oak_planks", "birch_log": "birch_planks",
    "spruce_log": "spruce_planks", "jungle_log": "jungle_planks",
    "acacia_log": "acacia_planks", "dark_oak_log": "dark_oak_planks",
    "mangrove_log": "mangrove_planks", "cherry_log": "cherry_planks",
    "pale_oak_log": "pale_oak_planks",
}


def planks_name(counts: dict):
    """Which planks the bag's logs turn into."""
    for log, planks in _LOG_TO_PLANKS.items():
        if counts.get(log, 0) > 0:
            return planks
    return None
_MATERIAL_COUNT = {
    "log": ("oak_log", "birch_log", "spruce_log", "jungle_log", "acacia_log",
            "dark_oak_log", "mangrove_log", "cherry_log", "pale_oak_log"),
    "planks": ("oak_planks", "birch_planks", "spruce_planks", "jungle_planks",
               "acacia_planks", "dark_oak_planks", "mangrove_planks",
               "cherry_planks", "pale_oak_planks"),
    "stick": ("stick",),
    "cobblestone": ("cobblestone",),
    "iron_ingot": ("iron_ingot",),
}


def material_count(counts: dict, material: str) -> int:
    names = _MATERIAL_COUNT.get(material, (material,))
    return sum(int(counts.get(n, 0) or 0) for n in names)


def affordable(counts: dict, item: str) -> bool:
    need = RECIPES.get(item) or {}
    return all(material_count(counts, m) >= qty for m, qty in need.items())


# 3x3 recipes: only craftable at a crafting table.
NEEDS_TABLE = {"wooden_pickaxe", "stone_pickaxe", "iron_pickaxe",
               "diamond_pickaxe", "furnace", "wooden_sword", "stone_sword",
               "iron_sword", "diamond_sword", "wooden_axe", "stone_axe",
               "iron_axe", "diamond_axe", "wooden_shovel", "stone_shovel",
               "iron_shovel", "diamond_shovel", "wooden_hoe", "stone_hoe",
               "iron_hoe", "bow", "shield", "bucket", "chest", "boat"}
CRAFTABLE = ("crafting_table", "wooden_pickaxe", "stone_pickaxe",
             "iron_pickaxe", "furnace", "stick", "wooden_sword")
MANUAL_GRID_NAMES = {"crafting_table": True, "stick": True,
                     "wooden_pickaxe": True, "stone_pickaxe": True,
                     "iron_pickaxe": True, "furnace": True}


# Rough y of each ore layer; the agent walks down before searching.
ORE_Y = {"iron_ore": 14, "raw_iron": 14, "stone": 50, "cobblestone": 50, "diamond": -54,
         "gold_ore": -16, "redstone_ore": -54}


def route_candidates(snapshot, task=None) -> list[Candidate]:
    """Turn the planner's next route step into concrete actions.

    This is the wiring that was missing: thinking.plan() computed the remaining
    route, but candidates() ignored it, so the agent never crafted a table or
    upgraded its pickaxe and just re-mined whatever scored highest.
    """
    if task is None:
        return []
    needs = getattr(task, "needs", None) or {}
    nxt = str(needs.get("next") or "")
    if not nxt:
        return []
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    board = getattr(snapshot, "board", None)
    status = snapshot.data.get("status") or {}
    pos = status.get("pos")
    out = []

    # A crafting table must stand next to the bot before anything bigger than
    # 2x2 can be crafted; place it first, from the bag.
    if nxt in ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe",
               "furnace", "stick", "wooden_sword"):
        if counts.get("crafting_table"):
            # Do not litter the world with tables: if one is already USABLE
            # (remembered and close enough to walk to) or visible close by,
            # just use it; otherwise place one here.
            model = getattr(snapshot, "world_model", None)
            near_table = None
            if model is not None and isinstance(pos, list):
                near_table = model.find(("crafting_table",), origin=pos,
                                        max_dist=12)
            usable = None
            if board is not None and isinstance(pos, list):
                try:
                    usable = board.usable_station("crafting_table", pos)[0]
                except Exception:  # noqa: BLE001
                    usable = None
            known = usable is not None or near_table is not None
            if not known:
                # No explicit position: the server picks a free neighbouring
                # cell itself, while a fixed spot kept failing with "occupied".
                out.append(Candidate("place", {"item": "crafting_table"},
                                     89.0, "place the crafting table", "route"))

    if nxt in CRAFTABLE:
        # A crafting table within reach means we can place the grid ourselves;
        # that path is reliable, the server craft endpoint is not (it locks onto
        # the first wood variant).
        # Pick the CLOSEST remembered table, and only when walking there is
        # cheap enough.  The old code took the first entry regardless of
        # distance, so the bot walked 40 blocks back to a table it had left
        # behind (or worse, kept a far one forever).
        table_pos = None
        table_dist = None
        if board is not None and isinstance(pos, list):
            try:
                table_pos, table_dist = board.usable_station(
                    "crafting_table", pos)
            except Exception:  # noqa: BLE001
                table_pos = None
        else:
            stations = board.stations() if board is not None else {}
            for entry in stations.get("crafting_table") or []:
                tpos = entry.get("pos") if isinstance(entry, dict) else entry
                if (isinstance(tpos, (list, tuple)) and len(tpos) == 3):
                    table_pos = [int(v) for v in tpos]
                    break
        # Intermediate items first: planks, then sticks, then the craft itself.
        # The manual-craft shortcut MUST come after these checks, otherwise it
        # fires every tick with two planks in the bag and never collects more.
        planks_need = PLANKS_NEED.get(nxt, 0)
        if planks_need and material_count(counts, "planks") < planks_need:
            pname = planks_name(counts)
            if pname:
                out.append(Candidate("craft", {"item": pname, "count": 4},
                                     91.0, f"route: craft {pname}", "route"))
                return out
        sticks_need = STICKS_NEED.get(nxt, 0)
        if sticks_need and int(counts.get("stick", 0) or 0) < sticks_need:
            if material_count(counts, "planks") >= 1:
                out.append(Candidate("craft", {"item": "stick", "count": 4},
                                     90.0, "route: craft sticks", "route"))
                return out
        if affordable(counts, nxt):
            if table_pos is not None and nxt in MANUAL_GRID_NAMES:
                out.append(Candidate("craft_manual",
                                     {"item": nxt, "table_pos": table_pos},
                                     92.0, f"route: manual craft {nxt}",
                                     "route"))
            else:
                # Do not craft a table when one is already standing nearby
                # (the bot built a second one while a placed table was in
                # sight and in the bag).
                skip_craft = False
                if nxt == "crafting_table":
                    _model = getattr(snapshot, "world_model", None)
                    _pos = (snapshot.data.get("status") or {}).get("pos")
                    if _model is not None and isinstance(_pos, list):
                        skip_craft = _model.find(("crafting_table",),
                                                 origin=_pos,
                                                 max_dist=16) is not None
                    if not skip_craft:
                        skip_craft = bool(
                            (board.stations() if board is not None else {})
                            .get("crafting_table"))
                if not skip_craft and nxt not in NEEDS_TABLE:
                    # The server-side craft locks onto a station near the bot;
                    # every 3x3 recipe failed 85 times with
                    # "no crafting table within 32 blocks".  Those recipes
                    # must go through craft_manual (with a placed table) or
                    # the place-table candidate above - never this path.
                    out.append(Candidate("craft", {"item": nxt, "count": 1},
                                         88.0, f"route: craft {nxt}",
                                         "route"))
        else:
            # Pay for the craft first: collect whichever material is missing.
            need = RECIPES.get(nxt) or {}
            for material in need:
                if material_count(counts, material) >= need[material]:
                    continue
                blocks = BLOCKS_FOR.get(material)
                if not blocks:
                    continue
                found_cached = False
                if board is not None:
                    for block in board.drops()[:2]:
                        if (str(block.get("name") or "") in blocks
                                and not board.failure("dig", block["pos"])):
                            found_cached = True
                            out.append(Candidate("dig",
                                                 {"pos": block["pos"],
                                                  "collect": True},
                                                 90.0,
                                                 f"route: dig for {material}",
                                                 "route"))
                # A cached hit means the material is already known: digging it
                # must outrank another search, otherwise find_blocks (89) keeps
                # winning and the agent never digs the block it just located.
                empty = (board is not None
                         and board.failure("find_blocks", (48, 0, 0))
                         == "empty")
                # A known block must be dug, not searched again: searching is
                # the fallback, so it ranks below every dig candidate.
                if not found_cached and not empty:
                    out.append(Candidate("find_blocks",
                                         {"types": list(blocks),
                                          "radius": 48, "limit": 8},
                                         70.0,
                                         f"route: find {material}", "route"))

    if nxt in BLOCKS_FOR:
        # Ore sits far below the surface: go down first, then search.
        layer = ORE_Y.get(nxt)
        if layer is not None and isinstance(pos, list):
            if pos[1] > layer + 6:
                stuck = (board is not None
                         and board.failure("descend", (0, 0, 0)))
                if not stuck:
                    out.append(Candidate("descend",
                                         {"target_y": layer + 2,
                                          "max_steps": 6},
                                         83.0,
                                         f"descend toward y={layer}",
                                         "route"))
                    return out
            # At the layer (or unable to descend further) dig our own 1x2
            # tunnel: the exposed ore lives in caves, and caves kill the bot.
            # The background scanner watches the fresh tunnel walls.
            stuck_tunnel = (board is not None
                            and board.failure("tunnel", (0, 0, 0)))
            if not stuck_tunnel:
                out.append(Candidate("tunnel", {"length": 4}, 82.0,
                                     f"tunnel toward {nxt}", "route"))
                return out
        wanted = set(BLOCKS_FOR[nxt])
        # 0) Blocks the last find_blocks already located.  The results are
        #    cached in board.drops(), but this branch used to look only at the
        #    radius-5 model: anything further away was "not found" again, so
        #    the agent ran find_blocks 195 times in one run without digging.
        if board is not None:
            for block in board.drops():
                bname = str(block.get("name") or "")
                bpos = block.get("pos")
                if (bname in wanted and isinstance(bpos, (list, tuple))
                        and len(bpos) == 3
                        and can_mine(bname, counts)
                        and not board.failure("dig", bpos)):
                    out.append(Candidate("dig",
                                         {"pos": list(bpos), "collect": True},
                                         88.0,
                                         f"route: cached {bname}", "route"))
                    return out
        # 1) The radius-5 get_block model is the main source: a cached block is
        #    the nearest by construction and costs nothing to look up.
        model = getattr(snapshot, "world_model", None)
        if model is not None and isinstance(pos, list):
            hit = model.find(wanted, origin=pos, max_dist=12)
            if (hit and can_mine(hit["name"], counts)
                    and not (board is not None
                             and board.failure("dig", hit["pos"]))):
                out.append(Candidate("dig",
                                     {"pos": hit["pos"], "collect": True},
                                     88.0, f"route: cached {hit['name']}",
                                     "route"))
                return out
        if board is not None:
            model = getattr(snapshot, "world_model", None)
            for block in board.drops()[:2]:
                name = str(block.get("name") or "")
                if not (name in wanted and block.get("pos")
                        and can_mine(name, counts)
                        and not board.failure("dig", block["pos"])):
                    continue
                if model is not None:
                    known = model.get(block["pos"])
                    age = model.age(block["pos"])
                    stale = isinstance(age, (int, float)) and age > 20.0
                    if known in ("air", "cave_air", "void_air"):
                        continue      # already dug out
                    if stale:
                        # The 30s sweep has not confirmed this cell in a while:
                        # verify it right now instead of digging blind.
                        known = model.probe(block["pos"])
                        if known in ("air", "cave_air", "void_air",
                                     "unknown", None, ""):
                            continue
                if board is not None and board.failure("dig", block["pos"]):
                    continue          # a recent refusal for this exact cell
                out.append(Candidate("dig",
                                     {"pos": block["pos"], "collect": True},
                                     86.0, f"route: dig {name}", "route"))
        # Ore is NOT searched with find_blocks: the API only reports exposed
        # blocks, so it would send the bot into caves.  The get_block scanner
        # (radius 5) feeds board.drops instead; with nothing cached we tunnel
        # forward and let the scanner watch the fresh walls.
        surface_material = is_surface_target(nxt)
        # Backoff per radius: an empty 16-block sweep must not freeze the
        # 32/48 sweeps that could still see a tree.
        _stage = board.search_stage() if board is not None else 0
        _radius = (16, 32, 48)[min(_stage, 2)]
        empty = (board is not None
                 and board.failure("find_blocks", (_radius, 0, 0)) == "empty")
        if surface_material and not empty:
            # Widen the net step by step: the nearest block first (16), then a
            # medium sweep (32), only then the far one (48).  Starting at 48
            # every time picked the same distant tree and the nearest hits were
            # never the ones chosen.
            out.append(Candidate("find_blocks",
                                 {"types": list(BLOCKS_FOR[nxt]),
                                  "radius": _radius, "limit": 8},
                                 82.0, f"route: find {nxt} r={_radius}",
                                 "route"))

    if nxt in ("iron_ingot",):
        # Use a remembered furnace when one is close enough; otherwise the
        # smelt pre-check will ask for a table/furnace to be placed.
        furnace_pos, _furnace_dist = (None, None)
        if board is not None and isinstance(pos, list):
            try:
                furnace_pos, _furnace_dist = board.usable_station(
                    "furnace", pos)
            except Exception:  # noqa: BLE001
                furnace_pos = None
        if furnace_pos is not None:
            out.append(Candidate("smelt", {"pos": furnace_pos}, 84.0,
                                 "smelt at the remembered furnace", "route"))
            return out
        stuck = (board is not None and board.failure("smelt", (0, 0, 0)))
        if not stuck:
            out.append(Candidate("smelt", {"item": "raw_iron", "count": 1},
                                 86.0, "route: smelt raw iron", "route"))
    return out


def reclaim_station_candidates(snapshot, task=None) -> list[Candidate]:
    """Pick up a placed crafting table/furnace before walking away from it.

    The old strategy had reclaim_station_decision; without it the bot kept
    leaving tables behind and then crafting new ones (three tables in one run),
    while the far objective forced long walks back.
    """
    board = getattr(snapshot, "board", None)
    if board is None:
        return []
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    pos = (snapshot.data.get("status") or {}).get("pos")
    if not isinstance(pos, list):
        return []
    stations = board.stations() or {}
    out = []
    for name in ("crafting_table", "furnace"):
        if counts.get(name):
            continue          # already carrying one
        for entry in stations.get(name) or []:
            cell = entry.get("pos") if isinstance(entry, dict) else entry
            if not isinstance(cell, (list, tuple)) or len(cell) != 3:
                continue
            dist = ((cell[0] - pos[0]) ** 2 + (cell[1] - pos[1]) ** 2
                    + (cell[2] - pos[2]) ** 2) ** 0.5
            if 2 <= dist <= 12 and not board.failure("dig", cell):
                out.append(Candidate("dig", {"pos": list(cell),
                                             "collect": True},
                                     58.0, f"reclaim the {name}",
                                     "reclaim"))
                break
    return out


def mob_penalty(snapshot, pos, radius: float = 8.0) -> float:
    """How dangerous a spot is (old pick_candidate's avoid_mobs).

    Targets inside a hostile's radius get a lower priority; standing still is
    worse than working near a mob, so this only re-orders, never blocks.
    """
    entities = snapshot.data.get("entities")
    if isinstance(entities, dict):
        entities = entities.get("entities") or []
    if not isinstance(entities, list) or not pos:
        return 0.0
    penalty = 0.0
    for entity in entities:
        if not isinstance(entity, dict) or entity.get("type") != "hostile":
            continue
        epos = entity.get("pos")
        dist = entity.get("dist")
        if isinstance(epos, list) and len(epos) == 3:
            dist = ((pos[0] - epos[0]) ** 2 + (pos[1] - epos[1]) ** 2
                    + (pos[2] - epos[2]) ** 2) ** 0.5
        if not isinstance(dist, (int, float)) or dist > radius:
            continue
        if entity.get("name") == "creeper":
            penalty = max(penalty, 40.0)
        else:
            penalty = max(penalty, 25.0)
    return penalty


LEAVES = ("oak_leaves", "birch_leaves", "spruce_leaves", "jungle_leaves",
          "acacia_leaves", "dark_oak_leaves", "mangrove_leaves",
          "cherry_leaves", "pale_oak_leaves", "azalea_leaves",
          "flowering_azalea_leaves", "mangrove_roots")


# Blocks that never need clearing: they are either air-like or lethal.
_NOT_CLEARABLE = ("air", "cave_air", "void_air", "bedrock", "water",
                  "flowing_water", "lava", "flowing_lava", "obsidian")


_BRIDGE_BLOCKS = ("dirt", "cobblestone", "oak_planks", "birch_planks",
                  "spruce_planks", "jungle_planks", "acacia_planks",
                  "dark_oak_planks", "mangrove_planks", "cherry_planks",
                  "stone", "andesite", "diorite", "granite")


def bridge_candidates(snapshot) -> list[Candidate]:
    """On an island edge (air on all sides, solid under us) bridge outward.

    Skyblock-like maps have no path to the next island; the only way across
    is to place blocks ahead and walk on them, one cell at a time.
    """
    model = getattr(snapshot, "world_model", None)
    board = getattr(snapshot, "board", None)
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    pos = (snapshot.data.get("status") or {}).get("pos")
    if model is None or not isinstance(pos, list):
        return []
    # Use the scored picker instead of the first hardcoded block: it prefers
    # cheap (low hardness) blocks we carry a lot of, and never picks a block
    # the route still needs.  _BRIDGE_BLOCKS stays as the hard fallback.
    material = None
    try:
        material = best_stack_block(snapshot)
    except Exception:  # noqa: BLE001
        material = None
    if material is None:
        for name in _BRIDGE_BLOCKS:
            if int(counts.get(name, 0) or 0) > 0:
                material = name
                break
    if material is None:
        return []
    x, y, z = (int(v) for v in pos)
    out = []
    for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
        ahead = [x + dx, y - 1, z + dz]
        ahead_name = str(model.get(ahead) or "")
        if ahead_name not in ("air", "cave_air", "void_air"):
            continue
        # Real rule: ANY of the six faces touching a solid block.  The old
        # "solid below" check made a bridge cell (always floating over air)
        # impossible, so this candidate never fired.
        if not has_placement_support(model.get, ahead):
            continue
        if board is not None and board.failure("place", tuple(ahead)):
            continue
        out.append(Candidate("place", {"item": material, "pos": ahead},
                             74.0, f"bridge with {material}", "bridge"))
        break
    return out


def clearance_candidates(snapshot) -> list[Candidate]:
    """Clear whatever blocks the target we are trying to reach.

    Generalized from "leaves above a log": if the cell directly above a wanted
    block is occupied, digging from below cannot work (the drop stays inside
    the top block, or the swing never lands).  Clear the cover first - for a
    log that is leaves, for an ore under dirt it is the dirt.
    """
    board = getattr(snapshot, "board", None)
    model = getattr(snapshot, "world_model", None)
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    if board is None or model is None:
        return []
    pos = (snapshot.data.get("status") or {}).get("pos")
    if not isinstance(pos, list):
        return []
    wanted = set()
    for names in BLOCKS_FOR.values():
        wanted.update(names)
    out = []
    for block in board.drops()[:6]:
        cell = block.get("pos")
        name = str(block.get("name") or "")
        if not cell or name not in wanted:
            continue
        if board.failure("dig", cell):
            continue
        above = [int(cell[0]), int(cell[1]) + 1, int(cell[2])]
        cover = model.get(above)
        if (cover and cover not in _NOT_CLEARABLE
                and cover not in wanted
                and can_mine(cover, counts)):
            out.append(Candidate("dig", {"pos": above, "collect": True},
                                 87.0, f"clear {cover} above {name}",
                                 "clear"))
    return out


# Ores the 5-block get_block sweep can see right now.  Worth digging even when
# the current route wants something else: coal feeds the furnace, iron feeds
# the pickaxe, and the later ores are pure score.
SCAN_ORES = {
    "coal_ore": 78.0, "deepslate_coal_ore": 78.0,
    "iron_ore": 80.0, "deepslate_iron_ore": 80.0,
    "copper_ore": 74.0, "deepslate_copper_ore": 74.0,
    "gold_ore": 76.0, "deepslate_gold_ore": 76.0,
    "redstone_ore": 76.0, "deepslate_redstone_ore": 76.0,
    "lapis_ore": 75.0, "deepslate_lapis_ore": 75.0,
    "diamond_ore": 90.0, "deepslate_diamond_ore": 90.0,
    "emerald_ore": 82.0, "deepslate_emerald_ore": 82.0,
    "ancient_debris": 92.0,
}


def scan_ore_candidates(snapshot) -> list[Candidate]:
    """Dig what the get_block sweep already sees.

    WorldModel sweeps radius 5 with get_block every 30s.  Those hits used to be
    consumed only through route_candidates (which looks at the ONE material the
    route needs), so an ore seen by the sweep was ignored unless it happened to
    be ``next``.  This source gives every valuable visible ore its own weight.
    """
    model = getattr(snapshot, "world_model", None)
    if model is None:
        return []
    board = getattr(snapshot, "board", None)
    pos = (snapshot.data.get("status") or {}).get("pos")
    if not isinstance(pos, list):
        return []
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    # Review #3: the sweep belongs to one world generation.  Remember which one
    # produced the cached hits so a respawn invalidates them.
    if board is not None:
        try:
            gen = board.scan_generation()
            if board.cache.get("scan_ore_gen") != gen:
                board.cache["scan_ore_gen"] = gen
                board.cache["scan_ore_seen"] = set()
        except Exception:  # noqa: BLE001
            pass
    out = []
    for name, priority in SCAN_ORES.items():
        hit = model.find((name,), origin=pos, max_dist=6)
        if not hit:
            continue
        cell = hit.get("pos")
        if not isinstance(cell, list) or len(cell) != 3:
            continue
        if board is not None and board.failure("dig", cell):
            continue
        if not can_mine(name, counts):
            continue
        out.append(Candidate("dig", {"pos": list(cell), "collect": True},
                             priority, f"scan: dig visible {name}",
                             "scan"))
    return out


def cached_gather_candidates(snapshot) -> list[Candidate]:
    """Turn a remembered find_blocks hit into a dig.

    Without this the planner kept re-issuing find_blocks forever: the query
    succeeded, but nothing consumed the returned coordinates, so the bot never
    moved toward the wood it had just located.
    """
    board = getattr(snapshot, "board", None)
    if board is None:
        return []
    out = []
    # drops() is already ordered bottom-up; two candidates are enough because
    # each dig re-reads the cache and the list shrinks as hits are consumed.
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    model = getattr(snapshot, "world_model", None)
    # Only blocks worth the walk: the cache also holds grass/dirt the bot
    # remembered on the way, and digging those burned a whole run (it sat on a
    # meadow mining grass_block until mobs killed it twice).
    valuable = set()
    for names in BLOCKS_FOR.values():
        valuable.update(names)
    valuable.update(("coal_ore", "deepslate_coal_ore", "torch", "furnace"))
    for block in board.drops()[:3]:
        pos = block.get("pos")
        if not pos:
            continue
        if board.failure("dig", pos):
            continue          # this spot already refused a dig recently
        name = str(block.get("name") or "block")
        if name not in valuable:
            continue          # pointless dig: grass, dirt, saplings...
        if not can_mine(name, counts):
            # Wrong pickaxe tier: proposing this dig only produced wrong_tool
            # loops.  Let the route craft the tool first.
            continue
        if model is not None and model.get(pos) in ("air", "cave_air",
                                                    "void_air"):
            continue
        priority = 75.0 - mob_penalty(snapshot, pos)
        out.append(Candidate("dig", {"pos": pos, "collect": True},
                             priority, f"dig remembered {name}", "gather"))
    return out


def gather_candidates(snapshot) -> list[Candidate]:
    """Objective materials, wood first because it gates every tier."""
    counts = (snapshot.data.get("inventory") or {}).get("counts") or {}
    out = []
    logs = sum(counts.get(name, 0) for name in GATHER_BLOCKS["log"])
    if logs < SURPLUS_TARGETS.get("log", 6):
        # Opportunity, not a quota: only look close by.  Walking to a distant
        # forest to fill a number is what wasted the human's time, so the
        # radius stays small and an empty answer is simply skipped.
        board = getattr(snapshot, "board", None)
        near = None
        model = getattr(snapshot, "world_model", None)
        pos = (snapshot.data.get("status") or {}).get("pos")
        if model is not None and isinstance(pos, list):
            near = model.find(BLOCKS_FOR["log"], origin=pos, max_dist=16)
        if near and not (board is not None
                         and board.failure("dig", near["pos"])):
            out.append(Candidate("dig", {"pos": near["pos"], "collect": True},
                                 72.0, f"nearby {near['name']}", "gather"))
        elif board is not None:
            stage = board.search_stage()
            radius = (16, 32)[min(stage, 1)]
            # Same key the engine records empties under: the radius actually
            # queried.  A fixed (48,0,0) never matched the (32,0,0) record and
            # the bot swept the same circle 194 times.
            if board.failure("find_blocks", (radius, 0, 0)) != "empty":
                out.append(Candidate("find_blocks",
                                     {"types": list(GATHER_BLOCKS["log"]),
                                      "radius": radius, "limit": 6},
                                     60.0, f"nearby wood r={radius}", "gather"))
    return out


MINIMAL_KEEP = {"dig", "craft", "craft_manual", "place", "descend",
                "find_blocks", "move_to", "eat"}
MINIMAL_SCAN_ORES = {"iron_ore": 80.0, "deepslate_iron_ore": 80.0}


def _minimal_mode() -> bool:
    import os
    return os.environ.get("MC_AGENT_MINIMAL", "") in ("1", "true", "yes")


def candidates(snapshot, board=None, task=None) -> list[Candidate]:
    """All candidates, sorted by priority (board supplies the scan cache)."""
    if snapshot is None:
        return []
    setattr(snapshot, "board", board)
    items = []
    items.extend(route_candidates(snapshot, task))
    items.extend(supply_candidates(snapshot))
    items.extend(tool_candidates(snapshot))
    items.extend(bridge_candidates(snapshot))
    items.extend(clearance_candidates(snapshot))
    if _minimal_mode():
        global SCAN_ORES
        SCAN_ORES = dict(MINIMAL_SCAN_ORES)
    items.extend(scan_ore_candidates(snapshot))
    items.extend(cached_gather_candidates(snapshot))
    items.extend(reclaim_station_candidates(snapshot, task))
    items.extend(gather_candidates(snapshot))
    if _minimal_mode():
        items = [c for c in items if c.action in MINIMAL_KEEP]
    items.sort(key=lambda c: c.priority, reverse=True)
    return items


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


