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

from . import advancements as adv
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

# ---- survival as avoidance, not as a task stopper -----------------------
# Policy from the team: the task is the main line and mobs are obstacles.
#   * mobs near the current target  -> switch to a different target
#   * mob in the way                -> route around it
#   * mob in melee range            -> run
#   * the task IS "kill a mob"      -> pick a loner and fight it
TARGET_DANGER_RADIUS = 10   # a target this close to a mob is contaminated
MELEE_ESCAPE_RADIUS = 5     # below this we drop the task and run
LONER_RADIUS = 12           # a mob counts as alone when no other is this close


def _distance(a, b):
    if not (isinstance(a, list) and isinstance(b, list) and len(a) == 3 and len(b) == 3):
        return None
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


def threat_points(world):
    """Hostile positions we can reason about spatially."""
    return [t for t in threats(world) if isinstance(t.get("pos"), list)]


def nearest_threat_distance(world):
    """Distance to the closest hostile, or None when none was observed."""
    found = threats(world)
    for threat in found:
        if isinstance(threat.get("dist"), (int, float)):
            return threat["dist"]
    return None


def block_is_safe(world, pos, margin=TARGET_DANGER_RADIUS):
    """True when no hostile is within ``margin`` of the block position."""
    for threat in threat_points(world):
        gap = _distance(pos, threat["pos"])
        if gap is not None and gap <= margin:
            return False
    return True


def objective_contaminated(world, objective):
    """True when every observed block the objective needs sits near a mob.

    If no block of that type has been observed at all, the objective cannot be
    judged contaminated yet -- the search has not happened.
    """
    plan = objective.get("plan") or {}
    wanted = set()
    for concrete in (plan.get("gather") or {}):
        abstract = _abstract_for_concrete(concrete)
        wanted.update(GATHER_BLOCKS.get(abstract, (concrete,)))
    if not wanted:
        return False
    seen = 0
    clean = 0
    for candidate in (world or {}).get("candidates") or []:
        if candidate.get("kind") != "block" or candidate.get("name") not in wanted:
            continue
        seen += 1
        if block_is_safe(world, candidate.get("pos")):
            clean += 1
    return seen > 0 and clean == 0


def loner_threat(world, max_distance=32):
    """A hostile with no other hostile nearby -- the safe one to fight."""
    found = [t for t in threat_points(world)
             if isinstance(t.get("dist"), (int, float)) and t["dist"] <= max_distance]
    for threat in sorted(found, key=lambda t: t["dist"]):
        neighbours = 0
        for other in found:
            if other is threat:
                continue
            gap = _distance(threat["pos"], other["pos"])
            if gap is not None and gap <= LONER_RADIUS:
                neighbours += 1
        if neighbours == 0:
            return threat
    return None


def detour_decision(world, goal_pos, threat, step=8):
    """Move sideways past a mob instead of straight through it."""
    pos = _pos(world)
    if not pos or not isinstance(goal_pos, list):
        return None
    threat_pos = threat.get("pos")
    dx, dz = 1, 0
    if isinstance(threat_pos, list):
        dx = pos[0] - round(threat_pos[0])
        dz = pos[2] - round(threat_pos[2])
    if dx == 0 and dz == 0:
        dx = 1
    # Perpendicular offset keeps us moving toward the goal while clearing the mob.
    side = [goal_pos[0] + (step if dz >= 0 else -step), pos[1],
            goal_pos[2] + (step if dx >= 0 else -step)]
    return {"reason": f"route around {threat['name']} at {threat.get('dist')}m",
            "action": "move_to", "args": {"pos": side, "range": 2}}


def escape_decision(world, threat):
    """Break contact when a mob is already in melee range."""
    pos = _pos(world)
    target = _away_from(pos, threat.get("pos"), 14)
    if target:
        return {"reason": f"escape {threat['name']} at {threat.get('dist')}m",
                "action": "move_to", "args": {"pos": target, "range": 2}}
    return {"reason": "escape: hold position", "action": "posture",
            "args": {"sneak": True}}


def survival_decision(world):
    """Only handles what cannot be routed around: melee contact and crisis.

    Mobs at medium range are handled by target selection, not here.
    """
    status = _status(world)
    counts = _counts(world)
    health = _health(status)

    if health <= CRITICAL_HEALTH:
        food = first_food(counts)
        if food:
            return {"reason": f"critical health, eat {food}",
                    "action": "use_item", "args": {"item": food}}
        return {"reason": "critical health, hold position",
                "action": "posture", "args": {"sneak": True}}

    closest = threats(world)
    if closest and isinstance(closest[0].get("dist"), (int, float)) \
            and closest[0]["dist"] <= MELEE_ESCAPE_RADIUS:
        return escape_decision(world, closest[0])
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

def station_available(world, station, max_distance=None):
    """True when ``station`` is an observed block within crafting reach.

    3x3 recipes need the table *placed* nearby; carrying one in the backpack
    does not count.  This was the cause of an endless "craft pickaxe" loop.
    """
    limit = REACH + 0.5 if max_distance is None else max_distance
    for candidate in (world or {}).get("candidates") or []:
        if candidate.get("kind") != "block" or candidate.get("name") != station:
            continue
        distance = candidate.get("distance")
        if isinstance(distance, (int, float)) and distance <= limit:
            return True
    return False


def first_station(plan):
    """First station item the plan needs, or None when everything is hand-crafted."""
    for craft in (plan or {}).get("craft", []):
        recipe = tg.RECIPES.get(craft.get("abstract"))
        if recipe and recipe.get("station"):
            return recipe["station"]
    return None


def craftable_now(item, counts, wood=None, world=None):
    """True when every direct ingredient of ``item`` is already at hand.

    When ``world`` is supplied the station check uses observed blocks; without
    it the inventory is used as a fallback (offline tests, hand-built worlds).
    """
    recipe = tg.RECIPES.get(item)
    if not recipe:
        return False
    station = recipe["station"]
    if station:
        if world is not None:
            if not station_available(world, station):
                return False
        elif tg.count_of(counts, station) == 0:
            return False
    return all(tg.count_of(counts, ingredient) >= amount
               for ingredient, amount in recipe["inputs"].items())


def ready_craft(plan, counts, world=None):
    """First craft in a bottom-up plan whose inputs are all present, if any."""
    if not plan:
        return None
    for craft in plan.get("craft", []):
        if craftable_now(craft["abstract"], counts, world=world):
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


def pick_candidate(world, names, max_risk=2, avoid_mobs=True):
    """Closest safe candidate whose block name is in ``names``.

    With ``avoid_mobs`` set, blocks sitting inside a mob's danger radius are
    skipped so the bot walks to a quiet corner instead of into a fight.
    """
    best = None
    for target in (world or {}).get("candidates") or []:
        if target.get("kind") != "block":
            continue
        if target.get("name") not in names:
            continue
        risk = target.get("risk")
        if isinstance(risk, (int, float)) and risk > max_risk:
            continue
        if avoid_mobs and not block_is_safe(world, target.get("pos")):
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


def choose_objective(world, limit=10):
    """Pick the advancement worth doing next: points per action, best first.

    The scoring rule is explicit -- completed scored advancements are summed and
    divided by the best total -- so the objective is a value/cost ratio, not a
    fixed survival checklist.

    Only entries that have an executable plan take part: ranking the 100-point
    nether/end goals first would otherwise crowd out every reachable one, since
    those need content this harness cannot drive.
    """
    done = adv.completed_from_world(world)
    counts = _counts(world)
    scored = []
    for advancement_id, meta in adv.ADVANCEMENTS.items():
        if meta["points"] <= 0 or meta["scored"] == "no":
            continue
        if advancement_id in done:
            continue
        if not adv.requirements_met(advancement_id, done):
            continue
        plan = tg.plan_for_advancement(advancement_id, counts)
        if plan is None:
            continue
        cost = tg.estimate_cost(plan)
        # A target whose only accessible material sits next to a mob is a
        # detour, not a task: price it out of the running.
        penalty = 40 if objective_contaminated(world, {"plan": plan}) else 0
        scored.append({"ratio": meta["points"] / max(1, cost + penalty),
                       "id": advancement_id, "points": meta["points"],
                       "cost": cost, "contaminated": bool(penalty), "plan": plan})
    if not scored:
        return None
    scored.sort(key=lambda item: (-item["ratio"], item["cost"], item["id"]))
    best = scored[0]
    best["ratio"] = round(best["ratio"], 2)
    best["alternatives"] = [item["id"] for item in scored[1:limit]]
    return best


def decide(world, *, goal=None):
    """Deterministic decision for a routine step, or None to defer to the LLM.

    Order: survival, then the best-value advancement, then the tooling it needs.
    """
    status = _status(world)
    if status.get("ready") is False:
        return {"reason": "bot is not ready; wait locally", "action": "wait",
                "args": {"seconds": 2}}
    if status.get("busy"):
        return {"reason": f"bot busy with {status['busy']}; wait", "action": "wait",
                "args": {"seconds": 1}}

    # 1) Survival always wins over scoring.
    urgent = survival_decision(world)
    if urgent is not None:
        return urgent

    counts = _counts(world)
    wood = tg.wood_prefix(counts)

    # 2) Score-driven objective; fall back to the tooling route when the best
    #    objective is blocked by something we do not own yet.
    objective = choose_objective(world)
    plan = objective["plan"] if objective else None
    if plan is None or plan.get("blocked"):
        plan = tg.plan_next(counts, wood=wood)
        if plan is None:
            return None
    prefix = f"[{objective['id'].split('/')[-1]} {objective['points']}分] " if objective else ""

    # 3) Requirement already satisfied: the award is decided by the server, so
    #    hold still for a beat and let the next observation confirm it.
    if plan.get("ready"):
        wanted_action = plan.get("action")
        if wanted_action == "attack":
            # "Kill a mob" tasks are completed on a mob that is actually alone.
            victim = loner_threat(world)
            if victim and victim.get("id") is not None:
                return {"reason": f"{prefix}attack a lone {victim['name']} "
                                  f"at {victim.get('dist')}m",
                        "action": "attack", "args": {"entity_id": victim["id"]}}
            return {"reason": f"{prefix}no lone mob yet; keep clear of the pack",
                    "action": "wait", "args": {"seconds": 2}}
        return {"reason": f"{prefix}requirement met, waiting for the server to award it",
                "action": "wait", "args": {"seconds": 1}}

    # 4) A 3x3 recipe needs the station standing next to the bot.
    station = first_station(plan)
    if station and counts.get(station) and not station_available(world, station):
        return {"reason": f"{prefix}place {station} before crafting",
                "action": "place", "args": {"item": station}}

    # 4) Craft whatever the plan says is ready.
    craft = ready_craft(plan, counts, world)
    if craft:
        return {"reason": f"{prefix}craft {craft['item']} for {plan['goal']}",
                "action": "craft",
                "args": {"item": craft["item"], "count": craft.get("count", 1)}}

    # 5) Gather the next missing material from A's ranked candidates.
    for abstract, concrete in needed_gather(plan, counts):
        names = GATHER_BLOCKS.get(abstract, (concrete,))
        target = pick_candidate(world, names)
        if target:
            decision = gather_decision(world, target)
            if decision:
                decision["reason"] = prefix + decision["reason"]
                return decision
        return {"reason": f"{prefix}need {concrete}; search for it",
                "action": "find_blocks",
                "args": {"types": list(names), "radius": SEARCH_RADIUS, "limit": 12}}

    # 6) Nothing routine fits; let the model choose.
    return None


def describe(world):
    """Compact strategy context for prompts and JSONL diagnostics."""
    counts = _counts(world)
    objective = choose_objective(world)
    plan = objective["plan"] if objective else tg.plan_next(counts)
    found = threats(world)
    return {
        "danger": danger_level(world),
        "threats": [{"name": t["name"], "class": t["class"], "dist": t["dist"]}
                    for t in found[:5]],
        "health": _health(_status(world)),
        "food": _food(_status(world)),
        "objective": objective["id"] if objective else None,
        "objective_points": objective["points"] if objective else 0,
        "objective_ratio": objective["ratio"] if objective else 0,
        "next_milestone": tg.next_task(counts),
        "plan": tg.describe_plan(plan) if plan else "route complete",
        "has_candidates": len((world or {}).get("candidates") or []),
        "food_item": first_food(counts),
        "sword": has_sword(counts),
        "points_claimed": adv.score(adv.completed_from_world(world)),
        "points_left": adv.unclaimed_points(adv.completed_from_world(world)),
    }
