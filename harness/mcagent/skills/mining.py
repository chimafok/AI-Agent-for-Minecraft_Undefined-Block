"""Group failed paths to adjacent blocks of the same mining material."""
from math import dist

from ..api import valid_position


ORE_MATERIALS = {"raw_iron", "raw_gold", "raw_copper", "coal", "diamond", "redstone", "lapis", "emerald"}
MINED_MATERIALS = ORE_MATERIALS | {"cobblestone", "cobbled_deepslate"}
VEIN_RADIUS = 3
ORE_APPROACH_TIMEOUT_MS = 15000
ROUTE_ERRORS = {"stalled", "timeout", "path_not_found", "postcondition_failed", "out_of_reach", "out_of_range"}


def drop_item(entity):
    label = entity.get("item")
    if isinstance(label, str):
        item, _, quantity = label.rpartition("x")
        if item and quantity.isdecimal() and quantity.lstrip("0"):
            return item.removeprefix("minecraft:")
    return None


def ore_route(decision):
    skill, _, item = decision.get("reason", "").partition(" ")
    if (decision.get("action") == "move_to" and skill == "approach_resource"
            and item in MINED_MATERIALS):
        pos = decision["args"].get("pos")
        if valid_position(pos, block=True):
            return item, tuple(pos)
    return None


def failed_ore_route(decision, error):
    return ore_route(decision) if error.get("code") in ROUTE_ERRORS else None


def in_blocked_vein(pos, failed):
    return any(dist(pos, goal) <= VEIN_RADIUS for goal in failed)
