"""Single source of truth for every functional block the agent cares about.

Two kinds of block are worth remembering across a long run:

* WORKSTATIONS - blocks the bot walks up to and *uses* (crafting, smelting,
  enchanting, ...).  Walking distance matters, so they carry a "usable
  distance" (beyond it, placing a new one or walking away is better).
* LANDMARKS - important places rather than tools (bed = respawn point,
  storage, portal).  Remembering where they are prevents losing the base.

Reference: Minecraft Wiki "Workstation" and the in-game functional-blocks
creative tab.
"""
from __future__ import annotations

# --- blocks you interact with to convert items -----------------------------
WORKSTATIONS = (
    "crafting_table",       # 3x3 crafting
    "crafter",              # redstone auto-crafting
    "furnace",              # smelting
    "blast_furnace",        # ore smelting / tools
    "smoker",               # food
    "campfire",             # cooking without fuel
    "soul_campfire",
    "anvil",                # repair / rename / enchant combining
    "chipped_anvil",
    "damaged_anvil",
    "grindstone",           # repair / disenchant
    "enchanting_table",     # enchanting
    "brewing_stand",        # potions
    "stonecutter",          # stone recipes
    "smithing_table",       # netherite upgrades
    "loom",                 # banners
    "cartography_table",    # maps
    "fletching_table",      # arrows
    "composter",            # bone meal
    "cauldron",             # water / potions
    "bell",                 # village landmark
)

# --- places worth remembering (not "used", just known) ---------------------
LANDMARKS = (
    "bed",                  # respawn point
    "chest",                # storage
    "trapped_chest",
    "barrel",
    "ender_chest",
    "beacon",               # buffs
    "nether_portal",        # dimension travel
    "end_portal",
    "end_portal_frame",
    "respawn_anchor",
)

# every block name the station memory accepts
ALL_REMEMBERED = WORKSTATIONS + LANDMARKS

# how far walking to a remembered workstation is still worth it
USABLE_DIST = 24.0

# blocks whose placement is worth recording as a station
PLACEABLE = set(WORKSTATIONS) | set(LANDMARKS)


def is_station(name: str) -> bool:
    return str(name or "") in WORKSTATIONS


def is_landmark(name: str) -> bool:
    return str(name or "") in LANDMARKS


def is_remembered(name: str) -> bool:
    return str(name or "") in ALL_REMEMBERED
