"""Member B: goal selection, task scoring and strategy switching.

This is the "what should I do now" layer.  It consumes the observation that
member A produces (``world.candidates`` and ``world.entities`` included) and
returns either a concrete ``{reason, action, args}`` decision or ``None`` when
the situation needs the language model instead.

Survival is not a branch inside the task logic: it is evaluated first, and a
task decision is only produced while the survival layer reports "safe".

Design rule from the split: deterministic sub-tasks must not burn a model call.
Cheap, fully-known steps (craft what we already have, dig a candidate that is
already ranked) are answered here; open-ended choices fall through to the LLM.
"""
from __future__ import annotations

from . import task_graph as tg

# Intent labels, ordered by urgency.
SURVIVE = "survive"
CRAFT = "craft"
GATHER = "gather"
EXPLORE = "explore"
WAIT = "wait"

FOOD_ITEMS = (
    "bread", "cooked_beef", "cooked_porkchop", "cooked_chicken", "cooked_mutton",
    "baked_potato", "apple", "carrot", "golden_carrot", "cooked_cod", "cooked_salmon",
    "beef", "porkchop", "chicken", "mutton", "cod", "salmon", "rotten_flesh",
)

SWORDS = ("netherite_sword", "diamond_sword", "iron_sword", "stone_sword", "wooden_sword")

# Candidate names we treat as diggable for a recipe input.
# Island materials can sit beyond the old 32-block search window.
SEARCH_RADIUS = 64

GATHER_BLOCKS = {
    "log": tuple(p + "_log" for p in tg.WOOD_PREFIXES),
    "cobblestone": ("stone", "cobblestone", "andesite", "granite", "diorite"),
    "coal": ("coal_ore", "deepslate_coal_ore"),
    "iron_ore": ("iron_ore", "deepslate_iron_ore"),
    "stone": ("stone", "andesite", "granite", "diorite"),
}

AIR_BLOCKS = ("air", "cave_air", "void_air")
DANGER_BLOCKS = ("lava", "water", "bedrock", "fire", "soul_fire", "magma_block")

# Digging reach on this server is ~4-5 blocks; closer targets need no walk.
REACH = 4.5

# ---- threat model -------------------------------------------------------
# Mobs in this API arrive as entities with ``type`` and a concrete ``name``.
# A single "hostile" flag is not enough: a creeper, a skeleton and a zombie
# each need a different answer.
THREAT_CLASS = {
    # explodes; the danger radius is the blast, not the melee reach
    "creeper": "explosive",
    # shoots from range: running in a straight line is suicide
    "skeleton": "ranged", "stray": "ranged", "bogged": "ranged",
    "pillager": "ranged", "witch": "ranged", "blaze": "ranged",
    "ghast": "ranged", "shulker": "ranged",
    # closes to melee range and hits hard
    "zombie": "melee", "husk": "melee", "drowned": "melee",
    "spider": "melee", "cave_spider": "melee", "silverfish": "melee",
    "slime": "melee", "magma_cube": "melee", "vex": "melee",
    # only hostile if provoked; ignore unless it is already close
    "enderman": "neutral", "piglin": "neutral", "zombified_piglin": "neutral",
    "wolf": "neutral", "iron_golem": "neutral",
}

# Distance at which each class becomes a problem.
THREAT_RANGE = {"explosive": 10, "ranged": 14, "melee": 6, "neutral": 3}

# Below this health a single mistake kills us.
CRITICAL_HEALTH = 6
WARN_HEALTH = 12


def _status(world):
    return (world or {}).get("status") or {}


def _counts(world):
    inventory = (world or {}).get("inventory") or {}
    counts = inventory.get("counts")
    if isinstance(counts, dict):
        return counts
    # Fall back to summing slots when a caller builds the observation by hand.
    out = {}
    for item in inventory.get("items", []) or []:
        if isinstance(item, dict) and item.get("name"):
            out[item["name"]] = out.get(item["name"], 0) + int(item.get("count", 0) or 0)
    return out


def _health(status):
    value = status.get("health")
    return 20 if value is None else value


def _food(status):
    value = status.get("food")
    return 20 if value is None else value


def _pos(world):
    raw = _status(world).get("pos")
    if isinstance(raw, list) and len(raw) == 3:
        return [round(v) for v in raw]
    return None


def first_food(counts):
    """First edible item the player holds, or None."""
    for name in FOOD_ITEMS:
        if int(counts.get(name, 0) or 0) > 0:
            return name
    return None


def has_sword(counts):
    return next((s for s in SWORDS if counts.get(s)), None)


# ---- threat assessment --------------------------------------------------

def threats(world):
    """Every hostile entity the observation reported, nearest first.

    Sources are merged because a full ``observe_world`` gives ``entities`` while
    a hand-built observation (tests, offline demos) may only carry ranked
    ``candidates`` or the single ``status.nearest_hostile``.
    """
    found = []
    seen = set()

    def add(entry, kind):
        if not isinstance(entry, dict):
            return
        name = str(entry.get("name") or "unknown")
        entity_id = entry.get("id")
        if entity_id is not None:
            if entity_id in seen:
                return
            seen.add(entity_id)
        found.append({
            "name": name,
            "class": THREAT_CLASS.get(name, "melee"),
            "dist": entry.get("dist", entry.get("distance")),
            "id": entity_id,
            "pos": entry.get("pos"),
            "source": kind,
        })

    for entity in (world or {}).get("entities") or []:
        if isinstance(entity, dict) and entity.get("type") in ("hostile", "monster"):
            add(entity, "entities")
    for target in (world or {}).get("candidates") or []:
        if isinstance(target, dict) and target.get("kind") == "entity":
            risk = target.get("risk")
            name = str(target.get("name") or "")
            if name in THREAT_CLASS or (isinstance(risk, (int, float)) and risk >= 2):
                add(target, "candidates")
    single = _status(world).get("nearest_hostile")
    if isinstance(single, dict):
        add(single, "status")

    found.sort(key=lambda t: t["dist"] if isinstance(t["dist"], (int, float)) else 999)
    return found


def threat_level(world):
    """Highest danger among all reported threats (0 none .. 3 lethal)."""
    level = 0
    for threat in threats(world):
        reach = THREAT_RANGE.get(threat["class"], 6)
        if threat["class"] == "neutral":
            reach = THREAT_RANGE["neutral"]
        if not isinstance(threat["dist"], (int, float)) or threat["dist"] > reach:
            continue
        if threat["class"] == "explosive":
            return 3
        if threat["class"] == "ranged":
            level = max(level, 2)
        elif threat["class"] == "melee":
            level = max(level, 2)
    return level


def danger_level(world):
    """0 safe, 1 caution, 2 retreat. Derived only from observed data."""
    status = _status(world)
    health, food = _health(status), _food(status)
    if health <= CRITICAL_HEALTH:
        return 2
    if health <= WARN_HEALTH or food <= 6:
        return 1
    return max(threat_level(world), 1 if health <= 14 else 0)


def immediate_threat(world):
    """The one threat that should interrupt the current task, or None."""
    for threat in threats(world):
        reach = THREAT_RANGE.get(threat["class"], 6)
        if isinstance(threat["dist"], (int, float)) and threat["dist"] <= reach:
            return threat
    return None


# ---- survival decisions -------------------------------------------------

def survival_decision(world):
    """A decision that addresses an immediate threat, or None when safe.

    Order matters: an explosive first (blasts ignore armour), then ranged
    (a straight sprint only feeds arrows), then melee.
    """
    status = _status(world)
    counts = _counts(world)
    health = _health(status)

    worst = immediate_threat(world)
    if worst is None and health > CRITICAL_HEALTH:
        return None

    # 1) Already critical: eat if possible, otherwise break contact.
    if health <= CRITICAL_HEALTH:
        food = first_food(counts)
        if food:
            return {"reason": f"[survive] critical health, eat {food}",
                    "action": "use_item", "args": {"item": food}}
        return {"reason": "[survive] critical health, hold position",
                "action": "posture", "args": {"sneak": True}}

    if worst is None:
        return None

    pos = _pos(world)

    # 2) Explosive: any direction away, far enough to clear the blast.
    if worst["class"] == "explosive":
        target = _away_from(pos, worst.get("pos"), 16)
        if target:
            return {"reason": f"[survive] creeper at {worst['dist']}m, back off",
                    "action": "move_to", "args": {"pos": target, "range": 2}}
        return {"reason": "[survive] creeper nearby, retreat", "action": "posture",
                "args": {"sneak": True}}

    # 3) Ranged: sprinting in the open just feeds arrows. Close the gap or
    #    break line of sight; with a sword, closing is the better play.
    if worst["class"] == "ranged":
        sword = has_sword(counts)
        if sword and isinstance(worst.get("pos"), list):
            return {"reason": f"[survive] skeleton at {worst['dist']}m, close in and fight",
                    "action": "move_to", "args": {"pos": [round(v) for v in worst["pos"]],
                                                  "range": 2}}
        target = _away_from(pos, worst.get("pos"), 12)
        if target:
            return {"reason": f"[survive] ranged mob at {worst['dist']}m, break line of sight",
                    "action": "move_to", "args": {"pos": target, "range": 2}}

    # 4) Melee: fight when armed, otherwise back off.
    sword = has_sword(counts)
    if sword:
        return {"reason": f"[survive] fight {worst['name']} at {worst['dist']}m",
                "action": "attack", "args": {"entity_id": worst.get("id")}}
    target = _away_from(pos, worst.get("pos"), 10)
    if target:
        return {"reason": f"[survive] flee {worst['name']} at {worst['dist']}m",
                "action": "move_to", "args": {"pos": target, "range": 2}}
    return None


def _away_from(pos, threat_pos, distance):
    """A point roughly `distance` blocks away from the threat."""
    if not pos:
        return None
    if isinstance(threat_pos, list) and len(threat_pos) == 3:
        dx = pos[0] - round(threat_pos[0])
        dz = pos[2] - round(threat_pos[2])
    else:
        dx, dz = 1, 1
    if dx == 0 and dz == 0:
        dx = 1
    dx = (1 if dx >= 0 else -1) * distance
    dz = (1 if dz >= 0 else -1) * distance
    return [pos[0] + dx, pos[1], pos[2] + dz]


# ---- task decisions -----------------------------------------------------

def craftable_now(item, counts, wood=None):
    """True when every direct ingredient of ``item`` is already in the inventory."""
    recipe = tg.RECIPES.get(item)
    if not recipe:
        return False
    if recipe["station"] and tg.count_of(counts, recipe["station"]) == 0:
        return False
    return all(tg.count_of(counts, ingredient) >= amount
               for ingredient, amount in recipe["inputs"].items())


def ready_craft(plan, counts):
    """First craft in a bottom-up plan whose inputs are all present, if any."""
    if not plan:
        return None
    for craft in plan.get("craft", []):
        if craftable_now(craft["abstract"], counts):
            return craft
    return None


def needed_gather(plan, counts):
    """Abstract gather targets still outstanding, mapped to candidate block names."""
    if not plan:
        return []
    wanted = []
    for concrete, _count in plan.get("gather", {}).items():
        abstract = _abstract_for_concrete(concrete)
        if abstract and tg.count_of(counts, abstract) <= 0:
            wanted.append((abstract, concrete))
    return wanted


def _abstract_for_concrete(name):
    for abstract, names in GATHER_BLOCKS.items():
        if name in names or (abstract == "log" and name.endswith("_log")):
            return abstract
    return None


def pick_candidate(world, names, max_risk=2):
    """Closest safe candidate whose block name is in ``names``."""
    best = None
    for target in (world or {}).get("candidates") or []:
        if target.get("kind") != "block":
            continue
        if target.get("name") not in names:
            continue
        risk = target.get("risk")
        if isinstance(risk, (int, float)) and risk > max_risk:
            continue
        if best is None or target.get("score", 0) < best.get("score", 0):
            best = target
    return best


def gather_decision(world, target):
    """Turn an A candidate into a dig or move_to decision."""
    if not target:
        return None
    distance = target.get("distance")
    dig = target.get("dig")
    move = target.get("move_to")
    name = target.get("name")
    if isinstance(distance, (int, float)) and distance <= REACH and dig:
        return {"reason": f"dig nearby {name} at {target.get('pos')}",
                "action": "dig", "args": dict(dig)}
    if move:
        args = dict(move)
        if "pos" not in args and all(k in args for k in ("x", "y", "z")):
            args["pos"] = [args.pop("x"), args.pop("y"), args.pop("z")]
        if "pos" in args or all(k in args for k in ("x", "z")):
            return {"reason": f"move toward {name} before digging", "action": "move_to",
                    "args": args}
    return None


def descend_decision(world, target_y=52):
    """One step of a staircase descent, or None when already deep enough.

    The safety rule belongs to the executor: it must confirm the block *below*
    is solid before digging, treat ``air`` as "cave reached, stop", and treat a
    failed ``get_block`` as "unknown, wait" rather than as air.  This function
    only decides which cell is the next candidate to dig.
    """
    pos = _pos(world)
    if pos is None:
        return None
    if pos[1] <= target_y:
        return None
    below = [pos[0], pos[1] - 1, pos[2]]
    return {"reason": f"descend toward y={target_y}, dig {below} after checking it is solid",
            "action": "dig", "args": {"pos": below, "collect": True}}


def decide(world, *, goal=None):
    """Deterministic decision for a routine step, or None to defer to the LLM.

    Order: survival, then craft what is already craftable, then gather a ranked
    candidate, then ask for a broader search.
    """
    status = _status(world)
    if status.get("ready") is False:
        return {"reason": "bot is not ready; wait locally", "action": "wait",
                "args": {"seconds": 2}}
    if status.get("busy"):
        return {"reason": f"bot busy with {status['busy']}; wait", "action": "wait",
                "args": {"seconds": 1}}

    # 1) Survival always wins over the task.
    urgent = survival_decision(world)
    if urgent is not None:
        return urgent

    counts = _counts(world)
    wood = tg.wood_prefix(counts)

    # 2) Craft whatever the current plan says is ready.
    plan = tg.plan_next(counts, wood=wood)
    craft = ready_craft(plan, counts)
    if craft:
        return {"reason": f"craft {craft['item']} for {plan['goal']}",
                "action": "craft",
                "args": {"item": craft["item"], "count": craft.get("count", 1)}}

    # 3) Gather the next missing material from A's ranked candidates.
    for abstract, concrete in needed_gather(plan, counts):
        names = GATHER_BLOCKS.get(abstract, (concrete,))
        target = pick_candidate(world, names)
        if target:
            decision = gather_decision(world, target)
            if decision:
                return decision
        # Nothing observed for this material: ask the perception layer.
        return {"reason": f"need {concrete}; search for it",
                "action": "find_blocks",
                "args": {"types": list(names), "radius": SEARCH_RADIUS, "limit": 12}}

    # 4) Nothing routine fits; let the model choose.
    return None


def describe(world):
    """Compact strategy context for prompts and JSONL diagnostics."""
    counts = _counts(world)
    plan = tg.plan_next(counts)
    found = threats(world)
    return {
        "danger": danger_level(world),
        "threats": [{"name": t["name"], "class": t["class"], "dist": t["dist"]}
                    for t in found[:5]],
        "health": _health(_status(world)),
        "food": _food(_status(world)),
        "next_milestone": tg.next_task(counts),
        "plan": tg.describe_plan(plan) if plan else "route complete",
        "has_candidates": len((world or {}).get("candidates") or []),
        "food_item": first_food(counts),
        "sword": has_sword(counts),
    }
