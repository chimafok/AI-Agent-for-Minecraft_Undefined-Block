"""Short self-defense actions using the official Minecraft API.

Mindcraft's self_defense mode observes nearby hostiles and reevaluates after
each exchange. Here the server equips a melee weapon and performs the hits.
"""
from ..exploration import rank_targets


DEFENSE_REACH = 3.5
RETALIATE_REACH = 6


def attacker_ids(world):
    return {event["source_entity"]["id"] for event in world.get("events", {}).get("events", [])
            if event.get("type") == "hurt" and isinstance(event.get("source_entity"), dict)
            and type(event["source_entity"].get("id")) is int}


def within_defense_reach(target, attackers):
    reach = RETALIATE_REACH if target.get("id") in attackers else DEFENSE_REACH
    return target.get("type") == "hostile" and target["distance"] <= reach


def nearby_threat(world):
    attackers = attacker_ids(world)
    threats = [target for target in rank_targets(world, ["hostile"], radius=RETALIATE_REACH, limit=12)
               if within_defense_reach(target, attackers)]
    return min(threats, key=lambda target: target["distance"], default=None)


def defense_attack(target):
    return {"entity_id": target["id"], "max_hits": 2, "timeout": 2000, "self_defense": True}
