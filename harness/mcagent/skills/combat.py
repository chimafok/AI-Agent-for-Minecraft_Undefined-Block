"""Short self-defense actions using the official Minecraft API.

Mindcraft's self_defense mode observes nearby hostiles and reevaluates after
each exchange. Here the server equips a melee weapon and performs the hits.
"""
from ..exploration import rank_targets
from ..task_graph import RECIPES, count_of


DEFENSE_REACH = 3.5
RETALIATE_REACH = 6
CREEPER_REACH = 5
RETREAT_DISTANCE = 7


def has_weapon(counts):
    return any(count > 0 and name.endswith(("_sword", "_axe")) for name, count in counts.items())


def weapon_recipe(counts):
    return next((item for item in ("stone_sword", "wooden_sword")
                 if all(count_of(counts, material) >= amount for material, amount in RECIPES[item]["inputs"].items())),
                None)


def attacker_ids(world):
    return {event["source_entity"]["id"] for event in world.get("events", {}).get("events", [])
            if event.get("type") == "hurt" and isinstance(event.get("source_entity"), dict)
            and type(event["source_entity"].get("id")) is int}


def within_defense_reach(target, attackers):
    reach = RETALIATE_REACH if target.get("id") in attackers else DEFENSE_REACH
    if target.get("name") == "creeper":
        reach = max(reach, CREEPER_REACH)
    return target.get("type") == "hostile" and target["distance"] <= reach


def nearby_hostiles(world):
    return [target for target in rank_targets(world, ["hostile"], radius=RETREAT_DISTANCE, limit=16)
            if target.get("type") == "hostile"]


def nearby_threat(world, hostiles):
    attackers = attacker_ids(world)
    threats = [target for target in hostiles if within_defense_reach(target, attackers)]
    return min(threats, key=lambda target: target["distance"], default=None)


def defense_attack(target):
    return {"entity_id": target["id"], "max_hits": 1, "timeout": 1500, "self_defense": True}
