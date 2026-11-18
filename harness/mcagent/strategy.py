"""Member B: goal selection, task scoring and strategy switching.

This is the "what should I do now" layer.  It consumes the observation that
member A produces (``world.candidates`` included) and returns either a concrete
``{reason, action, args}`` decision or ``None`` when the situation needs the
language model instead.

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
)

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


def first_food(counts):
    """First edible item the player holds, or None."""
    for name in FOOD_ITEMS:
        if int(counts.get(name, 0) or 0) > 0:
            return name
    return None


def danger_level(world):
    """0 safe, 1 caution, 2 retreat. Derived only from observed data."""
    status = _status(world)
    health, food = _health(status), _food(status)
    if health <= 6:
        return 2
    if health <= 12 or food <= 6:
        return 1
    hostiles = 0
    for target in (world or {}).get("candidates") or []:
        if target.get("kind") != "entity":
            continue
        risk = target.get("risk")
        distance = target.get("distance")
        if isinstance(risk, (int, float)) and risk >= 3:
            return 2  # one clearly dangerous mob is enough to stop the task
        if isinstance(risk, (int, float)) and risk >= 2:
            hostiles += 1
        elif isinstance(distance, (int, float)) and distance <= 6:
            hostiles += 1
    if hostiles >= 2:
        return 2
    if hostiles == 1:
        return 1
    return 0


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
    if isinstance(distance, (int, float)) and distance <= 4 and dig:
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


def decide(world, *, goal=None):
    """Deterministic decision for a routine step, or None to defer to the LLM.

    The order is deliberate: survive, then craft what is already craftable, then
    gather a ranked candidate, then ask for a broader search.
    """
    status = _status(world)
    if status.get("ready") is False:
        return {"reason": "bot is not ready; wait locally", "action": "wait",
                "args": {"seconds": 2}}
    if status.get("busy"):
        return {"reason": f"bot busy with {status['busy']}; wait", "action": "wait",
                "args": {"seconds": 1}}

    counts = _counts(world)
    wood = tg.wood_prefix(counts)

    # 1) Survival first.
    if danger_level(world) >= 2:
        food = first_food(counts)
        if food:
            return {"reason": f"low health; eat {food}", "action": "use_item",
                    "args": {"item": food}}
        return {"reason": "danger nearby; stop and hold position", "action": "posture",
                "args": {"sneak": True}}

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
    return {
        "danger": danger_level(world),
        "health": _health(_status(world)),
        "food": _food(_status(world)),
        "next_milestone": tg.next_task(counts),
        "plan": tg.describe_plan(plan) if plan else "route complete",
        "has_candidates": len((world or {}).get("candidates") or []),
        "food_item": first_food(counts),
    }
