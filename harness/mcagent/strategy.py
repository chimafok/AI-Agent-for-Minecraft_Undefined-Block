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

import json
import math
import random

from . import advancements as adv
from . import quick_actions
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
# Search widens step by step instead of jumping straight to the maximum: a tree
# at 20 blocks should not cost a 64-block query, but a target that is genuinely
# far still gets found.
# find_blocks only accepts 1..64; anything beyond that is rejected outright
# and the strategy would retry the same illegal radius forever.
SEARCH_STAGES = (24, 48, 64)
SEARCH_LIMITS = {24: 16, 48: 24, 64: 32}

# One table, owned by task_graph: keeping a second copy here silently drifted
# out of sync (raw_iron, diamond, obsidian were missing) and made plans that
# named those materials unexecutable.
GATHER_BLOCKS = dict(tg.GATHER_BLOCKS)

AIR_BLOCKS = ("air", "cave_air", "void_air")
DANGER_BLOCKS = ("lava", "water", "bedrock", "fire", "soul_fire", "magma_block")

# Digging reach on this server is ~4-5 blocks; closer targets need no walk.
REACH = 4.5          # how far an arm reaches
# Digging from the full arm's length separates the block from its drop: the drop
# lands where the block was, and pickup only works within a block of it.  A bot
# that mines at 4.5 blocks therefore never actually gains the item, retries, and
# slowly excavates the terrain while the packet says "postcondition failed".
DIG_REACH = 2.5

# ---- activity zone ------------------------------------------------------
# The player can pin the bot to an area: MC_AGENT_ZONE="cx,cy,cz,r".  Targets
# outside it are never chosen, so the bot cannot wander off the test ground.
import os as _os

_ZONE = []
for _part in (_os.environ.get("MC_AGENT_ZONE") or "").split(","):
    _part = _part.strip()
    if not _part:
        continue
    try:
        _ZONE.append(float(_part))
    except ValueError:
        _ZONE = []
        break


# MC_AGENT_MODEL_JUDGE=1 hands every routine judgement to the model planner;
# the deterministic rules stay as the fast path when it is off (tests, offline).
_MODEL_JUDGE = _os.environ.get("MC_AGENT_MODEL_JUDGE", "1").strip() in {"1", "true", "yes"}


def in_zone(pos):
    """True when pos is inside the configured activity zone (or no zone is set)."""
    if len(_ZONE) != 4 or not isinstance(pos, list) or len(pos) != 3:
        return True
    cx, cy, cz, radius = _ZONE
    return (math.hypot(pos[0] - cx, pos[2] - cz) <= radius
            and abs(pos[1] - cy) <= 24)


# ---- threat model -------------------------------------------------------# ---- threat model -------------------------------------------------------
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

# Ungerared, the only winning move is distance: react earlier and give every
# threat a wider berth so a fight never starts by accident.
GEARLESS_THREAT_RANGE = {"explosive": 18, "ranged": 22, "melee": 12, "neutral": 6}
ARMED_THREAT_RANGE = {"explosive": 12, "ranged": 16, "melee": 8, "neutral": 4}


def threat_range(world):
    """Danger radius per mob class, wider while unarmed."""
    counts = _counts(world)
    if gear_stage(counts) < 2:
        return GEARLESS_THREAT_RANGE
    return ARMED_THREAT_RANGE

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
    """The block cell the bot occupies (floored, not rounded).

    ``round`` is wrong here: a bot at x=-12280.5 stands in cell -12281, and
    rounding puts every neighbour calculation one block off, which then fails
    the executor's grounding check.
    """
    raw = _status(world).get("pos")
    if isinstance(raw, list) and len(raw) == 3:
        return [math.floor(v) for v in raw]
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

    # Lava is not a mob, but walking into it has the same cost, so it shares
    # the avoidance machinery (class "hazard").
    home = _pos(world)
    for block in (world or {}).get("blocks") or []:
        name = block.get("name")
        if name not in DANGER_BLOCKS:
            continue
        pos = block.get("pos")
        if not (isinstance(pos, list) and len(pos) == 3):
            continue
        found.append({"name": name, "class": "hazard",
                      "dist": _distance(home, pos) if home is not None else None,
                      "id": None, "pos": pos, "source": "blocks"})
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
FLEE_TRIGGER_RADIUS = 10    # any hostile this close and we break contact
FLEE_SAFE_RADIUS = 16       # distance that counts as "got away"
FLEE_MAX_RADIUS = 32        # keep going this far before hiding
LONER_RADIUS = 12
# Error codes that mean the bot cannot walk where it wants (	arget_attempt_exhausted#n# is the runtime's wrapper around a failed path search).
# Drops sit on the ground and are only collected within about one block.
PICKUP_RADIUS = 1.2
TRAPPED_CODES = {'path_not_found', 'stalled', 'out_of_reach', 'target_attempt_exhausted', 'interrupted'}           # a mob counts as alone when no other is this close

FOOD_BLOCKS = ("hay_block", "sweet_berry_bush", "carrots", "potatoes", "wheat", "melon")
FOOD_ANIMALS = ("cow", "pig", "chicken", "sheep", "rabbit")
SHELTER_BLOCKS = ("dirt", "cobblestone", "cobbled_deepslate", "oak_planks",
                  "birch_planks", "sand", "gravel")


def _distance(a, b):
    """True 3D distance.

    This used to be a Chebyshev (max-axis) metric, which understates diagonal
    and vertical gaps: a block one floor up looks 1 away but is 1.4, and
    "reachable" checks then send digs to cells the bot cannot touch.
    """
    if not (isinstance(a, list) and isinstance(b, list) and len(a) == 3 and len(b) == 3):
        return None
    return math.dist([float(v) for v in a], [float(v) for v in b])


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
    """True when no hostile is close enough to threaten the block.

    Each threat is judged by its own class radius, which widens while the bot
    has no iron kit: walking past a creeper to chop a tree is not worth it.
    """
    ranges = threat_range(world)
    home = _pos(world)
    for threat in threat_points(world):
        gap = _distance(pos, threat["pos"])
        reach = ranges.get(threat.get("class"), margin)
        if gap is None or gap > max(reach, margin):
            continue
        # The block sits near a mob, but that does not settle it: a wall
        # between us lets the bot mine it from the far side.  If the bot is
        # itself further from the mob than the block is, it is on the safe
        # side and the dig is acceptable.
        home_gap = _distance(home, threat["pos"]) if home is not None else None
        if home_gap is not None and home_gap > gap + 1:
            continue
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


def kill_judgement_needed(world, max_distance=32):
    """True when the hard rule cannot decide and the model should weigh in.

    The deterministic rule only authorises a fight against exactly one melee mob
    inside 32 blocks.  Three situations stay ambiguous, and the model is free of
    the token budget, so hand them over instead of guessing:
      * exactly one mob, but it is ranged or explosive,
      * two or three mobs, none of them close,
      * a mob whose type we could not identify.
    """
    found = [t for t in threat_points(world)
             if isinstance(t.get("dist"), (int, float)) and t["dist"] <= max_distance]
    if not found:
        return False
    if len(found) == 1:
        only = found[0]
        if only.get("class") not in ("melee",):
            return True
        if only.get("class") == "melee" and only.get("id") is None:
            return True
    if 2 <= len(found) <= 3 and all(t["dist"] > FLEE_SAFE_RADIUS for t in found):
        return True
    return False


def kill_candidate(world, max_distance=32, min_health=14):
    """The only mob worth fighting for a kill task.

    Requirements, all of them strict:
      * we are healthy (no danger of dying mid-fight),
      * exactly ONE hostile exists in range -- not "one is closest",
      * that mob is melee; a skeleton shoots back and a creeper explodes,
        so neither is a fair fight for this harness.
    """
    state = _status(world)
    if (_health(state) or 0) < min_health:
        return None
    found = [t for t in threat_points(world)
             if isinstance(t.get("dist"), (int, float)) and t["dist"] <= max_distance]
    if len(found) != 1:
        return None
    only = found[0]
    if only.get("class") != "melee":
        return None
    if only.get("id") is None:
        return None
    return only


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


def food_decision(world):
    """Critical health: eat what we carry, otherwise go find food.

    Sources, in order of reliability: food already carried, hay bales / crops,
    then animals.  Starving to death while holding a plan is the worst outcome.
    """
    counts = _counts(world)
    food = first_food(counts)
    if food:
        return {"reason": f"critical health, eat {food}",
                "action": "use_item", "args": {"item": food}}

    hay = pick_candidate(world, FOOD_BLOCKS, avoid_mobs=False)
    if hay:
        decision = gather_decision(world, hay)
        if decision:
            decision["reason"] = "critical health: harvest food " + decision["reason"]
            return decision

    animals = [e for e in (world or {}).get("entities") or []
               if isinstance(e, dict) and e.get("name") in FOOD_ANIMALS]
    if animals:
        nearest = min(animals, key=lambda e: e.get("dist") or 999)
        pos = nearest.get("pos")
        if nearest.get("dist") and nearest["dist"] <= 3 and nearest.get("id") is not None:
            return {"reason": f"critical health: kill {nearest.get('name')} for food",
                    "action": "attack", "args": {"entity_id": nearest["id"]}}
        if isinstance(pos, list):
            return {"reason": f"critical health: reach {nearest.get('name')} for food",
                    "action": "move_to", "args": {"pos": [round(v) for v in pos],
                                                  "range": 2}}

    # No food in sight.  Searching forever starves the bot on its feet; hand the
    # decision back to the caller: keep working when it is safe, move away when
    # a mob is near.
    return None


def shelter_material(counts):
    """A block we can stack to cap a 1x1 hole, or None."""
    for name in SHELTER_BLOCKS:
        if int(counts.get(name, 0) or 0) > 0:
            return name
    return None


BUNKER_MAX_ROUNDS = 8


def bunker_step(world):
    """Dig-three-fill-one: sink a 1x1 shaft and cap it.

    Used when running is not enough -- a skeleton keeps shooting no matter how
    far the bot sprints, so it has to break line of sight with a roof.

    Hiding is a delay, not a solution: a skeleton at night can stay in range
    forever, and a bot that keeps excavating its own shelter never does any
    work.  After a bounded number of rounds the strategy stops hiding and
    trusts the escort to keep running the task instead.
    """
    rounds = 0
    for entry in recent_actions(world):
        if "bunker:" in str(entry.get("reason") or ""):
            rounds += 1
    if rounds >= BUNKER_MAX_ROUNDS:
        return None
    pos = _pos(world)
    counts = _counts(world)
    if pos is None:
        return None
    floor = _neighbor_block(world, (0, -1, 0))
    if floor is None:
        return None  # no observed floor to dig into
    below = [int(v) for v in floor["pos"]]
    # Count consecutive digs rather than matching a fixed cell: every dig drops
    # the bot one block, so "the cell we are about to dig" is a different cell
    # each time and an equality check would never reach three.
    sunk = 0
    for entry in reversed(recent_actions(world)):
        action = entry.get("action")
        if action == "dig":
            sunk += 1
        elif action in ("move_to", "wait", "posture"):
            continue
        else:
            break
    if sunk >= 3:
        material = shelter_material(counts)
        if material:
            # The opening is the cell directly above the head, not two above:
            # capping elsewhere leaves the shaft open and mobs drop in.
            return {"reason": "bunker: cap the shaft and wait out the mob",
                    "action": "place", "args": {"item": material,
                                                "pos": [int(pos[0]), int(pos[1] + 1),
                                                        int(pos[2])]}}
        # No block to cap with: keep sinking so the mob cannot fall on the bot.
        return {"reason": "bunker: no cap block, dig one more",
                "action": "dig", "args": {"pos": below, "collect": True}}
    return {"reason": f"bunker: dig down {sunk + 1}/3",
            "action": "dig", "args": {"pos": below, "collect": True}}


def patrol_decision(world):
    """A short walk to a nearby observed cell.

    Standing still is never useful: it wastes time and lets mobs close in.  When
    no task is active, move a few blocks so the bot keeps observing the area.
    """
    home = _pos(world)
    if home is None:
        return None
    best = None
    best_gap = None
    for candidate in _candidates(world):
        if candidate.get("kind") != "block":
            continue
        pos = candidate.get("pos")
        if not isinstance(pos, list) or len(pos) != 3:
            continue
        gap = _distance(home, pos)
        if not isinstance(gap, (int, float)):
            continue
        if gap < 3 or gap > 10:
            continue
        if not in_zone([float(v) for v in pos]):
            continue
        if best_gap is None or gap < best_gap:
            best, best_gap = candidate, gap
    if best is None:
        return None
    return {"reason": f"patrol toward {best['name']} at {best['pos']}",
            "action": "move_to",
            "args": {"pos": [int(v) for v in best["pos"]], "range": 1}}


def flee_decision(world, threat, distance):
    """Move away from the threat using a target the executor will accept.

    The executor only lets ``move_to`` aim at coordinates that were actually
    observed (``ungrounded_target`` otherwise), so a freshly computed "run 16
    blocks that way" point is always rejected.  Pick the furthest *observed*
    block from the mob instead, and only fall back to escaping when there is
    nothing to walk toward.
    """
    threat_pos = threat.get("pos")
    home = _pos(world)
    # Only targets that are genuinely further from the mob than we are count as
    # fleeing: a tree standing next to the creeper is not an escape route.
    current_gap = (_distance(home, threat_pos)
                   if home is not None and isinstance(threat_pos, list) else 0)
    best = None
    best_gap = current_gap
    for candidate in _candidates(world):
        if candidate.get("kind") != "block":
            continue
        pos = candidate.get("pos")
        if not isinstance(pos, list):
            continue
        gap = _distance(pos, threat_pos) if isinstance(threat_pos, list) else 0
        if gap > best_gap:
            best, best_gap = candidate, gap
    if best is not None and best_gap > 0:
        return {"reason": f"flee {threat['name']} at {threat.get('dist')}m "
                          f"toward {best.get('name')}",
                "action": "move_to",
                "args": {"pos": [round(v) for v in best["pos"]], "range": 2}}
    # Nothing observed to run toward: dig out or climb instead.
    return unstick_decision(world)


# ---- chat ---------------------------------------------------------------
# The model is not allowed to emit `chat` (administrative), so replies are
# generated by rule here.  Chat must never cost us the task: it is answered
# only when nothing more urgent is pending, and only once per burst.
ADMIN_NAME = "AlsyaC"


def chat_messages(world):
    """Chat lines from the event stream, oldest first."""
    events = ((world or {}).get("events") or {}).get("events") or []
    out = []
    for entry in events:
        if isinstance(entry, dict) and entry.get("type") == "chat":
            out.append(entry)
    return out


def _chat_recently_sent(world):
    """True when the last few actions already contain a chat reply."""
    for entry in reversed(recent_actions(world)):
        action = entry.get("action")
        if action == "chat":
            return True
        if action in ("dig", "craft", "move_to", "place", "attack"):
            return False
    return False


def chat_reply(player, text):
    """One short line; the admin gets requests, everyone else gets a brush-off."""
    if player == ADMIN_NAME:
        return f"@{player} 收到。缺铁锭和食物，方便的话支援一点。"
    return f"@{player} 我在跑任务，先忙，回头聊。"


def chat_decision(world):
    """Answer the latest chat line, or None.

    Kept cheap and safe: only the newest message, never twice in a row, and
    never while a mob is close enough to matter.
    """
    if _chat_recently_sent(world):
        return None
    messages = chat_messages(world)
    if not messages:
        return None
    latest = messages[-1]
    player = str(latest.get("player") or latest.get("username") or latest.get("name") or "")
    text = str(latest.get("message") or latest.get("content") or "")
    if not player or player.lower() in ("test_bot", "system"):
        return None
    nearest = nearest_threat_distance(world)
    if isinstance(nearest, (int, float)) and nearest <= FLEE_TRIGGER_RADIUS:
        return None  # mid-fight, stay quiet
    return {"reason": f"reply to {player}: {text[:24]}",
            "action": "chat", "args": {"message": chat_reply(player, text)}}


TORCH_LIGHT_RADIUS = 8


def seal_shaft_decision(world):
    """Cap the shaft above the bot while mining underground.

    A vertical shaft is a mob elevator: anything on the surface walks to the
    hole and drops onto the miner.  With a spare block and an open column above,
    place a cap one cell over the head.
    """
    home = _pos(world)
    if home is None:
        return None
    # Any depth below the surface has a shaft problem; the old y>56 guard meant
    # the deep mines (y=80+) were never sealed at all.
    if home[1] > 100:
        return None
    above = _block_at(world, [float(home[0]), float(home[1] + 1), float(home[2])])
    if above is not None and above.get("name") not in AIR_BLOCKS:
        return None            # head is already covered
    over = _block_at(world, [float(home[0]), float(home[1] + 2), float(home[2])])
    if over is None or over.get("name") not in AIR_BLOCKS:
        return None            # nothing open to seal
    material = _stack_material(_counts(world))
    if material is None:
        return None
    return {"reason": "seal the shaft above so mobs cannot drop in",
            "action": "place",
            "args": {"item": material,
                     "pos": [int(home[0]), int(home[1] + 1), int(home[2])]}}


# Items with no crafting or survival use: carrying them only fills slots and
# makes the bag hard to read.
JUNK_ITEMS = {"oak_button", "birch_button", "spruce_button", "stone_button",
              "leaf_litter", "wheat_seeds", "beetroot_seeds", "melon_seeds",
              "pumpkin_seeds", "poisonous_potato", "rotten_flesh", "spider_eye",
              "fermented_spider_eye", "bone_meal", "string"}


def pickup_drop_decision(world):
    """Walk over a nearby dropped item before doing anything else.

    A dropped crafting table or a lost ore is real progress; the entity list
    reports it as a passive "item" entity within reach.
    """
    home = _pos(world)
    if home is None:
        return None
    drops = []
    for entity in (world or {}).get("entities") or []:
        if not isinstance(entity, dict) or entity.get("name") != "item":
            continue
        pos = entity.get("pos")
        gap = entity.get("dist")
        if isinstance(pos, list) and isinstance(gap, (int, float)) and gap <= 8:
            drops.append((gap, pos))
    if not drops:
        return None
    gap, pos = min(drops, key=lambda item: item[0])
    return {"reason": "pick up the dropped item nearby",
            "action": "move_to",
            "args": {"pos": [int(v) for v in pos], "range": 1}}


def junk_drop_decision(world):
    """Drop one kind of useless item when the bag is getting full."""
    counts = _counts(world)
    inv = (world or {}).get("inventory") or {}
    empty = inv.get("empty_slots")
    if isinstance(empty, int) and empty > 12:
        return None            # plenty of room; carry the junk for now
    for name in sorted(JUNK_ITEMS):
        amount = counts.get(name, 0)
        if amount > 0:
            return {"reason": f"drop useless {name} x{amount}",
                    "action": "drop", "args": {"item": name, "count": amount}}
    return None


def torch_decision(world):
    """Place a torch when mining somewhere dark.

    A branch mine without light is a mob farm: every corridor past the first
    eight blocks spawns.  When we carry torches and no torch is observed within
    TORCH_LIGHT_RADIUS, drop one at the feet.
    """
    counts = _counts(world)
    if counts.get("torch", 0) <= 0:
        return None
    home = _pos(world)
    if home is None:
        return None
    # Not underground (or not mining): leave the surface alone.
    if home[1] > 56:
        return None
    # A light reading outranks the depth heuristic when the bridge provides one:
    # light 0 is where mobs spawn regardless of y.
    light = _status(world).get("light")
    if isinstance(light, (int, float)) and light >= 8:
        return None
    for block in (world or {}).get("blocks") or []:
        if block.get("name") != "torch":
            continue
        gap = _distance(home, block.get("pos"))
        if gap is not None and gap <= TORCH_LIGHT_RADIUS:
            return None
    return {"reason": "mine is going dark; place a torch",
            "action": "place", "args": {"item": "torch"}}


def loot_decision(world):
    """Walk onto the drop of the dig we just made.

    ``dig`` never picks anything up: the item falls on the ground and has to be
    collected within about one block.  The dig result reports ``gained``, so an
    empty ``gained`` means the drop is still out there.
    """
    for entry in reversed(recent_actions(world)):
        if entry.get("action") != "dig":
            return None
        result = _entry_result(entry)
        if result is None:
            return None
        if result.get("gained"):
            return None  # already in the bag
        args = entry.get("args") or {}
        pos = args.get("pos")
        if not (isinstance(pos, list) and len(pos) == 3):
            return None
        home = _pos(world)
        if home is not None and _distance(home, pos) <= PICKUP_RADIUS:
            return None  # close enough, pickup happens automatically
        return {"reason": f"pick up the drop of {result.get('dug') or 'the block'}",
                "action": "move_to",
                "args": {"pos": [round(v) for v in pos], "range": 1}}
    return None


def climb_decision(world):
    """After the cell overhead was dug out, step up into it.

    The API has no jump action, so pillar-up is impossible; the only vertical
    move available is having the pathfinder hop one block into an opened cell.
    This converts "dug overhead" into "now stand there".
    """
    pos = _pos(world)
    if pos is None:
        return None
    below = [math.floor(pos[0]), math.floor(pos[1]), math.floor(pos[2])]
    for entry in reversed(recent_actions(world)):
        if entry.get("action") != "dig":
            return None
        result = _entry_result(entry)
        if result is None or result.get("error"):
            return None
        args = entry.get("args") or {}
        dig_pos = args.get("pos")
        if not (isinstance(dig_pos, list) and len(dig_pos) == 3):
            return None
        if [math.floor(v) for v in dig_pos] == [below[0], below[1] + 1, below[2]]:
            target = [below[0], below[1] + 1, below[2]]
            return {"reason": f"climb into the opened cell at {target}",
                    "action": "move_to", "args": {"pos": target, "range": 1}}
        return None
    return None


def death_loot_decision(world):
    """After a respawn, try once to walk back and pick up our own drops.

    Dying means mobs were near the corpse, so this is deliberately one attempt:
    abort if health is still low or more than one hostile is close, and never
    try twice for the same death.  The point is to save gear when it is cheap,
    not to feed a second death.
    """
    events = ((world or {}).get("events") or {}).get("events") or []
    death_pos = None
    for event in reversed(events):
        if isinstance(event, dict) and event.get("type") == "death":
            pos = event.get("pos")
            if isinstance(pos, list) and len(pos) == 3:
                death_pos = [round(v) for v in pos]
            break
    if death_pos is None:
        return None
    home = _pos(world)
    if home is None:
        return None
    if _health(_status(world)) < 14:
        return None
    # One attempt only: if we already moved toward that spot, stop.
    for entry in recent_actions(world):
        if entry.get("action") != "move_to":
            continue
        args = entry.get("args") or {}
        target = args.get("pos")
        if (isinstance(target, list) and len(target) == 3
                and _distance(target, death_pos) <= 3):
            return None
    hostiles = [t for t in threats(world) if t.get("class") != "animal"]
    if len(hostiles) > 1:
        return None
    return {"reason": f"recover drops at the death spot {death_pos}",
            "action": "move_to",
            "args": {"pos": death_pos, "range": 1}}


def _block_at(world, pos):
    """The observed block at exactly ``pos`` (floored), or None.

    Member C grounds every coordinate against member A's observation, so the
    strategy must never invent a cell: if this returns None the cell was not
    observed and digging it would be rejected downstream.
    """
    if not (isinstance(pos, list) and len(pos) == 3):
        return None
    target = [math.floor(v) for v in pos]
    for block in (world or {}).get("blocks") or []:
        block_pos = block.get("pos")
        if (isinstance(block_pos, list) and len(block_pos) == 3
                and [math.floor(v) for v in block_pos] == target):
            return block
    return None


def _neighbor_block(world, offset):
    """Observed block at ``current position + offset``, or None."""
    pos = _pos(world)
    if pos is None:
        return None
    target = [math.floor(pos[0]) + offset[0], math.floor(pos[1]) + offset[1],
              math.floor(pos[2]) + offset[2]]
    return _block_at(world, [float(v) for v in target])


def engagement_target(world, max_distance=24, min_health=10):
    """The mob worth starting a fight with, given gear and numbers.

    Without an iron kit the answer is always None: running is cheaper than any
    fight, and every mob class here punishes a bare-handed bot.  With kit, one
    or two melee mobs at good health is a fair trade; ranged and explosive mobs
    are still left alone until a shield changes the maths.
    """
    counts = _counts(world)
    if gear_stage(counts) < 2:
        return None
    state = _status(world)
    if (_health(state) or 0) < min_health:
        return None
    found = [t for t in threat_points(world)
             if isinstance(t.get("dist"), (int, float))
             and t["dist"] <= max_distance and t.get("id") is not None]
    if not found or len(found) > 2:
        return None
    if any(t.get("class") not in ("melee", "neutral") for t in found):
        return None
    found.sort(key=lambda t: t["dist"])
    return found[0]


def survival_decision(world, allow_fight=False):
    """Handles what cannot be routed around: crisis and close contact.

    Policy: mobs within 10 blocks break the task.  Sprint to 16 blocks; a
    ranged mob is never outrun so it gets the bunker treatment, melee mobs are
    simply left behind at 32 blocks.

    ``allow_fight`` is set only when the current objective is itself a kill
    task -- otherwise the bot would flee forever and never land a hit.
    """
    status = _status(world)
    health = _health(status)
    found = threats(world)
    closest = found[0] if found else None

    if health <= CRITICAL_HEALTH:
        # A mob in reach outranks eating: foraging at 3 HP next to a zombie is
        # how the bot died mid-plan.  Fight with a weapon, otherwise get under
        # cover.
        distance = closest.get("dist") if closest else None
        if (closest is not None and closest.get("class") == "melee"
                and isinstance(distance, (int, float)) and distance <= 3
                and closest.get("id") is not None):
            if gear_stage(_counts(world)) >= 1:
                return {"reason": "critical health, cornered: fight back",
                        "action": "attack", "args": {"entity_id": closest["id"]}}
            # Unarmed: get under cover, or at least break contact.
            bunker = bunker_step(world)
            if bunker is not None:
                return bunker
            flee = flee_decision(world, closest, FLEE_MAX_RADIUS)
            if flee is not None:
                return flee
            patrol = patrol_decision(world)
            if patrol is not None:
                patrol["reason"] = "critical health, cornered: break away"
                return patrol
            flees = flee_decision(world, closest, FLEE_MAX_RADIUS)
            if flees is not None:
                return flees
            here = _pos(world)
            if here is None:
                return None
            return {"reason": "critical health, cornered: keep moving",
                    "action": "move_to",
                    "args": {"pos": [int(here[0]) + 3, int(here[1]), int(here[2])],
                             "range": 1}}
        return food_decision(world)

    if not found:
        return None
    distance = closest.get("dist")
    ranges = threat_range(world)
    trigger = max(FLEE_TRIGGER_RADIUS,
                  ranges.get(closest.get("class"), FLEE_TRIGGER_RADIUS))
    if not isinstance(distance, (int, float)) or distance > trigger:
        return None

    if allow_fight and health > WARN_HEALTH:
        # A kill task may close in, but only on odds we can actually win.
        if (kill_candidate(world) is not None
                or engagement_target(world) is not None):
            return None

    # Ranged mobs chase and shoot: only a roof stops them.
    if closest["class"] == "ranged":
        return bunker_step(world)

    # Explosives are the opposite: a bunker is a coffin.  Get out of the blast
    # radius -- digging three blocks takes longer than the fuse.
    if closest["class"] == "explosive":
        flee = flee_decision(world, closest, FLEE_MAX_RADIUS)
        if flee is not None:
            flee["reason"] = f"run from the {closest['name']}: " + flee["reason"]
            return flee
        patrol = patrol_decision(world)
        if patrol is not None:
            patrol["reason"] = "creeper in reach: keep moving"
            return patrol
        here = _pos(world)
        if here is None:
            return None
        return {"reason": "creeper in reach: back away",
                "action": "move_to",
                "args": {"pos": [int(here[0]) + 4, int(here[1]), int(here[2])],
                         "range": 1}}

    # Melee: get to 16 blocks; if it is still coming, keep going to 32 and hide.
    if distance < FLEE_SAFE_RADIUS:
        return flee_decision(world, closest, FLEE_SAFE_RADIUS)
    return flee_decision(world, closest, FLEE_MAX_RADIUS) or bunker_step(world)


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
    for candidate in _candidates(world):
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
    for concrete, want in plan.get("gather", {}).items():
        abstract = _abstract_for_concrete(concrete)
        # `want` is already net of what we carry: the plan subtracted the bag
        # before writing this line, so any positive amount still has to be
        # gathered (and owning one of eight must not read as "done").
        if abstract and int(want or 0) > 0:
            wanted.append((abstract, concrete))
    # Kill drops are gathered too, just with a sword instead of a pickaxe.
    for item, _count in (plan.get("kill") or {}).items():
        if tg.count_of(counts, item) <= 0:
            wanted.append(("kill", item))
    return wanted


def _abstract_for_concrete(name):
    for abstract, names in GATHER_BLOCKS.items():
        if name == abstract:
            return abstract
        if name in names or (abstract == "log" and name.endswith("_log")):
            return abstract
    return None


def _candidates(world):
    """Ranked targets, built locally when member A's ranking is unavailable.

    ``rank_targets`` grounds every candidate against the raw observation ledger,
    which the Runner trims out of the snapshot handed to the planner -- so on
    the live path ``world["candidates"]`` can legitimately be empty even though
    ``world["blocks"]`` is full.  Falling back to a plain distance ranking keeps
    the strategy working; execution still validates the coordinates.
    """
    given = list((world or {}).get("candidates") or [])
    origin = _pos(world)
    out = []
    seen = set()
    for candidate in given:
        if isinstance(candidate, dict):
            if candidate.get("kind") == "block":
                seen.add((candidate.get("name"), tuple(candidate.get("pos") or [])))
            out.append(candidate)
    # Member A's ranking is capped at twenty targets, so a rare block (a lone
    # tree, an ore vein) can simply be absent from it.  Merge the observed
    # blocks in rather than letting a truncated view hide them.
    if origin is not None:
        for block in (world or {}).get("blocks") or []:
            if not isinstance(block, dict):
                continue
            pos = block.get("pos")
            name = block.get("name")
            if not (isinstance(pos, list) and len(pos) == 3 and isinstance(name, str)):
                continue
            key = (name, tuple(pos))
            if key in seen:
                continue
            seen.add(key)
            # True 3D distance, matching member A's ranking: a Chebyshev metric
            # understates a target one floor up and lets the bot dig out of reach.
            distance = _distance([pos[0], pos[1], pos[2]], origin)
            out.append({"kind": "block", "name": name, "pos": list(pos),
                        "distance": distance, "score": distance, "risk": 0,
                        "dig": {"pos": list(pos), "collect": True},
                        # Walk to the tree at the bot's own height: the visible
                        # logs are usually the canopy, and a pathfinder cannot
                        # climb seven blocks to reach them.
                        "move_to": {"pos": [int(pos[0]),
                                            int(origin[1]) if name.endswith("_log") else int(pos[1]),
                                            int(pos[2])],
                                    "range": 2}})
    # A tree's upper logs sit out of reach: prefer the lowest log of a trunk so
    # the bot chops from the ground up instead of failing to walk to the canopy.
    out.sort(key=lambda c: (0 if str(c.get("name", "")).endswith("_log") else 1,
                            c.get("pos", [0, 0, 0])[1] if c.get("pos") else 0,
                            c.get("score", c.get("distance", 1e9))))
    return out


def search_radius(world, names):
    """Next radius to try for ``names``: (radius, limit), or (None, None).

    Walks SEARCH_STAGES upward while the same query keeps coming back empty;
    (None, None) means even the widest stage found nothing and the caller
    should wander instead of asking again.
    """
    key = frozenset(names or ())
    stage = SEARCH_STAGES[0]
    for entry in reversed(recent_actions(world)):
        if entry.get("action") != "find_blocks":
            break
        args = entry.get("args") or {}
        if frozenset(args.get("types") or ()) != key:
            continue
        result = _entry_result(entry)
        if result is None:
            break
        total = result.get("total") or len(result.get("blocks") or [])
        previous = args.get("radius") or stage
        if total:
            return previous, SEARCH_LIMITS.get(previous, 12)
        index = SEARCH_STAGES.index(previous) if previous in SEARCH_STAGES else 0
        if index >= len(SEARCH_STAGES) - 1:
            return None, None   # already at the maximum and still nothing
        stage = SEARCH_STAGES[index + 1]
        break
    return stage, SEARCH_LIMITS.get(stage, 12)


# Wander far, and keep going: each step covers WANDER_STRIDE blocks outward
# from the origin.  Deriving the heading from the current position means the
# trip keeps extending instead of turning back, which is what "walk until you
# find something" has to look like when the bot has no memory between steps.
WANDER_STRIDE = 32


def _wander_failures(world, tries=3):
    """How many recent wanders made no progress."""
    failures = 0
    for entry in reversed(recent_actions(world)):
        if entry.get("action") == "find_blocks":
            continue        # searches sit between wanders; skip over them
        if entry.get("action") != "move_to":
            break
        result = _entry_result(entry)
        home = _pos(world)
        if result is None or home is None or not isinstance(result.get("pos"), list):
            break
        moved = _distance([math.floor(v) for v in result["pos"]], home)
        if moved < 1:
            failures += 1
        if failures >= tries:
            break
    return failures


def wander_decision(world):
    """Nothing within the widest search: head a long way in one direction."""
    pos = _pos(world)
    if pos is None:
        return None
    failures = _wander_failures(world)
    if failures >= 3:
        # Every heading is blocked.  Stop throwing moves at a world that is not
        # changing and let the runtime re-observe (the environment may be
        # loading, or the bot is physically wedged).
        ceiling = ceiling_dig_decision(world)
        if ceiling is not None:
            ceiling["reason"] = "wander blocked everywhere; break out upward"
            return ceiling
        here = _pos(world)
        if here is None:
            return None
        return {"reason": "wander blocked everywhere; dig forward",
                "action": "dig",
                "args": {"pos": [int(here[0]) + 1, int(here[1]), int(here[2])],
                         "collect": True}}
    # Keep heading away from where we started: the sign of the current cell
    # decides, so the trip grows instead of doubling back.  A blocked heading
    # swaps the axis or mirrors once, and only as a last resort before resting.
    step = WANDER_STRIDE
    ax = step if pos[0] >= 0 else -step     # outward along x
    az = step if pos[2] >= 0 else -step     # outward along z
    # Each failed heading tries a genuinely different one: diagonal, then pure
    # x, then pure z, before giving up and resting.
    candidates = ((ax, az), (ax, 0), (0, az))
    dx, dz = candidates[failures % len(candidates)]
    target = [pos[0] + dx, pos[1], pos[2] + dz]
    return {"reason": f"nothing found within {SEARCH_STAGES[-1]}; "
                      f"wander {dx:+d}/{dz:+d} toward {target}",
            "action": "move_to", "args": {"pos": target, "range": 2}}


def pick_candidate(world, names, max_risk=2, avoid_mobs=True):
    """Closest acceptable candidate whose block name is in ``names``.

    With ``avoid_mobs`` set, blocks inside a mob's danger radius are avoided --
    but only as a preference.  When every candidate is contested the closest one
    is returned anyway: standing still forever is worse than working near a mob.
    """
    best = None
    fallback = None
    abandoned = world.get("_abandoned") or set()
    home = _pos(world)
    for target in _candidates(world):
        if target.get("kind") != "block":
            continue
        if target.get("name") not in names:
            continue
        if abandoned:
            key = (target.get("name"), tuple(target.get("pos") or ()))
            if key in abandoned:
                continue
        # A target more than three blocks above needs a tower to reach.  Digging
        # a step block for every layer, stacking, and doing it again is a loop
        # that never gets the resource; a lower target is strictly cheaper.
        if home is not None and isinstance(target.get("pos"), list):
            if target["pos"][1] - home[1] > MAX_REACH_HEIGHT:
                continue
        risk = target.get("risk")
        if isinstance(risk, (int, float)) and risk > max_risk:
            continue
        if avoid_mobs and not block_is_safe(world, target.get("pos")):
            if fallback is None or target.get("score", 0) < fallback.get("score", 0):
                fallback = target
            continue
        if best is None or target.get("score", 0) < best.get("score", 0):
            best = target
    if best is not None:
        return best
    # Every candidate is contested.  With an iron kit the closest one is still
    # worth taking; unarmed, a wide berth is worth more than the wood, so the
    # caller searches or wanders on to another grove instead.
    if gear_stage(_counts(world)) < 2:
        return None
    return fallback


# Only stack when the target is far horizontally; nearby vertical targets are
# reached by walking and digging instead.
STACK_MIN_GAP = 6

# Anything higher than this needs a tower to reach; a lower target is cheaper.
MAX_REACH_HEIGHT = 3


def _horizontal_gap(a, b):
    if not (isinstance(a, list) and isinstance(b, list)):
        return 0
    return math.hypot(a[0] - b[0], a[2] - b[2])


def stair_up_decision(world, goal_pos):
    """Dig a one-block step toward a target above us.

    The API has no jump, so the only way up is to open a cell one block higher
    and let the pathfinder hop into it.  Without this the bot repeatedly walks
    at the base of a tree and never reaches the canopy.
    """
    home = _pos(world)
    if home is None or not (isinstance(goal_pos, list) and len(goal_pos) == 3):
        return None
    dx = (goal_pos[0] > home[0]) - (goal_pos[0] < home[0])
    dz = (goal_pos[2] > home[2]) - (goal_pos[2] < home[2])
    if not dx and not dz:
        # Target directly overhead (a canopy): break the ceiling instead of
        # walking to the spot we are already standing on.
        for offset in ((0, 2, 0), (0, 1, 0)):
            block = _neighbor_block(world, offset)
            if block is not None and block.get("name") not in DANGER_BLOCKS:
                return {"reason": f"climb straight up toward {goal_pos}",
                        "action": "dig",
                        "args": {"pos": [int(v) for v in block["pos"]],
                                 "collect": True}}
        return None
    # Break observed blocks one step toward the goal at head height, then the
    # one above, so the bot can step up with its head clear.  Neighbours are
    # read from the observation, not computed: a computed cell can miss by one
    # because the bot's fractional position floors to the neighbouring block.
    for offset in ((dx, 1, 0), (0, 1, dz), (dx, 2, 0), (0, 2, dz),
                   (dx, 1, dz), (0, 1, 0), (0, 2, 0)):
        block = _neighbor_block(world, offset)
        if block is None or block.get("name") in DANGER_BLOCKS:
            continue
        return {"reason": f"step up toward {goal_pos}: dig {block.get('name')}",
                "action": "dig",
                "args": {"pos": [int(v) for v in block["pos"]], "collect": True}}
    # Nothing to break at head height: just step forward one cell.
    return {"reason": f"step up toward {goal_pos}",
            "action": "move_to",
            "args": {"pos": [int(home[0]) + dx, int(home[1]) + 1, int(home[2]) + dz],
                     "range": 1}}


# ---------------------------------------------------------------------------
# Three resource rules from the live sessions
# ---------------------------------------------------------------------------

# A station left far behind is dead weight: retrieve it before leaving.
STATION_REACH = 8          # how close a station must be to reclaim it
STATION_ABANDON = 18       # the goal is this far away -> the station is stranded

# Materials that are cheap to gather now and painful to fetch mid-mission.
# Surplus is what the next two steps need, not a shopping list.  Large targets
# made model-driven runs grind for a number instead of advancing the ladder;
# each entry is deliberately the minimum plus a small buffer.
SURPLUS_TARGETS = {
    # A human run ran out of logs at 6 and had to climb back up mid-mine.
    # Underground work eats picks, sticks and torches, so keep a real buffer.
    "log": 16,             # a table, a pickaxe and sticks
    "cobblestone": 24,     # a furnace, a stone tool and spares
    "coal": 8,             # fuel for one smelt run and a couple of torches
}


def tool_material(counts):
    """The material tier the bot should be making tools from.

    Wooden only ever for the first pickaxe (everything else wooden is a waste
    of the scarce early logs); stone once cobble is in the bag; iron once there
    is enough to spare.
    """
    if counts.get("iron_ingot", 0) >= 4:
        return "iron"
    if counts.get("cobblestone", 0) >= 6:
        return "stone"
    return "wooden"


def reclaim_station_decision(world, goal_pos):
    """Dig up a carried station we have walked away from.

    Workbenches and furnaces are cheap to rebuild but expensive to walk back
    for; if the next objective is far and one is sitting behind us, take it.
    """
    home = _pos(world)
    if home is None or not (isinstance(goal_pos, list) and len(goal_pos) == 3):
        return None
    goal_gap = _distance(home, goal_pos)
    if not isinstance(goal_gap, (int, float)) or goal_gap < STATION_ABANDON:
        return None
    for name in ("crafting_table", "furnace"):
        block = pick_candidate(world, (name,), max_risk=3, avoid_mobs=False)
        if block is None:
            continue
        gap = block.get("distance")
        if isinstance(gap, (int, float)) and gap <= STATION_REACH:
            return {"reason": f"reclaim the {name} before leaving",
                    "action": "dig",
                    "args": {"pos": [int(v) for v in block["pos"]], "collect": True}}
    return None


def surplus_gather(counts):
    """Extra materials worth stockpiling while they are easy to get.

    Walking out of a forest with one log, or off a stone layer with eight
    cobble, is how a later step ends up backtracking for supplies.
    """
    extra = []
    for name, target in SURPLUS_TARGETS.items():
        have = tg.count_of(counts, name)
        if have < target:
            extra.append((name, target - have))
    return extra


def gather_decision(world, target):
    """Turn an A candidate into a dig or move_to decision."""
    if not target:
        return None
    distance = target.get("distance")
    dig = target.get("dig")
    move = target.get("move_to")
    name = target.get("name")
    if isinstance(distance, (int, float)) and distance <= DIG_REACH and dig:
        needed = tg.TOOL_FOR_BLOCK.get(name)
        if needed and not tg.has_tool(_counts(world), needed):
            return None
        # Member C reported nothing_to_dig repeatedly: the observation can be
        # older than the block.  If the cell is now air, do not dig it again --
        # re-observe instead.
        live = _block_at(world, target.get("pos"))
        if live is not None and live.get("name") in AIR_BLOCKS:
            return None
        return {"reason": f"dig nearby {name} at {target.get('pos')}",
                "action": "dig", "args": dict(dig)}
    # The way there is blocked: break the block in the direction of the target
    # instead of walking into a wall again.
    if _last_error_code(world) in TRAPPED_CODES:
        tunnel = approach_dig(world, target.get("pos"))
        if tunnel is not None:
            return tunnel
    if move:
        args = dict(move)
        if "pos" not in args and all(k in args for k in ("x", "y", "z")):
            args["pos"] = [args.pop("x"), args.pop("y"), args.pop("z")]
        if "pos" in args or all(k in args for k in ("x", "z")):
            # If we are already close enough to dig, dig: repeatedly walking to
            # a spot we stand beside is a livelock.
            home_now = _pos(world)
            target_pos = target.get("pos") or []
            if (home_now is not None and isinstance(target_pos, list)
                    and len(target_pos) == 3 and dig):
                gap_now = _distance(home_now, target_pos)
                if isinstance(gap_now, (int, float)) and gap_now <= DIG_REACH:
                    live = _block_at(world, target_pos)
                    if live is not None and live.get("name") in AIR_BLOCKS:
                        return None
                    return {"reason": f"dig nearby {name} at {target_pos}",
                            "action": "dig", "args": dict(dig)}
            # The climb check uses the BLOCK's real height, not the move
            # target's y: the walk target sits at the bot's own level, so
            # comparing against it would never notice a canopy seven blocks up.
            block_pos = target.get("pos") or []
            home = _pos(world)
            if home is not None and isinstance(block_pos, list) and len(block_pos) == 3:
                vertical = block_pos[1] - home[1]
                horizontal = _horizontal_gap(home, block_pos)
                # Standing under a canopy: walking horizontally cannot close a
                # vertical gap, so climb.  A failed path is also reason enough.
                must_climb = vertical > 1 and (horizontal <= 3.5 or path_failed(world))
                if must_climb:
                    bag = _counts(world)
                    # Plan the tower before building it: this many layers need
                    # this many blocks.  Dig the whole batch first; alternating
                    # dig/stack one block at a time is the loop we kept hitting.
                    need_layers = max(1, int(math.ceil(vertical)))
                    stackable = _placeable_blocks(bag)
                    material = _stack_material(bag)
                    if stackable >= need_layers and material is not None:
                        if headroom_ok(world):
                            return {"reason": f"stack up toward {block_pos}",
                                    "action": "pillar",
                                    "args": {"item": material}}
                        ceiling = ceiling_dig_decision(world)
                        if ceiling is not None:
                            return ceiling
                    # Short of the planned batch: dig a fresh same-level block.
                    step = pick_step_block(world)
                    if step is not None:
                        return {"reason": (f"dig {step['name']} toward {block_pos} "
                                           f"({stackable}/{need_layers} blocks)"),
                                "action": "dig",
                                "args": {"pos": [int(v) for v in step["pos"]],
                                         "collect": True}}
                    stair = stair_up_decision(world, block_pos)
                    if stair is not None:
                        return stair
            return {"reason": f"move toward {name} before digging", "action": "move_to",
                    "args": args}
    return None


SIDE_OFFSETS = ((1, 0, 0), (-1, 0, 0), (0, 0, 1), (0, 0, -1))


def floor_below(world, depth=3):
    """Depth of the first observed solid floor underfoot (1..depth), or None."""
    pos = _pos(world)
    if pos is None:
        return None
    for drop in range(1, depth + 1):
        block = _block_at(world, [float(pos[0]), float(pos[1] - drop),
                                  float(pos[2])])
        if block is not None and block.get("name") not in DANGER_BLOCKS:
            return drop
    return None


DANGEROUS_LIQUIDS = {"lava", "flowing_lava", "water", "flowing_water"}
DIAMOND_Y = 16          # diamonds live below this level
DIAMOND_PICKAXES = ("iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe")


def vertical_dig_decision(world, goal_item=None):
    """Dig straight down toward the diamond layer once an iron pickaxe exists.

    The strategy had lateral and ceiling digs but nothing that increases depth,
    so the bot kept farming surface stone at y=73 while the target layer was
    forty blocks below.
    """
    if goal_item not in (None, "diamond", "diamond_pickaxe"):
        return None
    home = _pos(world)
    if home is None or home[1] <= DIAMOND_Y:
        return None
    counts = _counts(world)
    if counts.get("diamond"):
        return None
    if not any(counts.get(tool) for tool in DIAMOND_PICKAXES):
        return None
    # A hostile mob in the shaft below makes a straight descent a trap.  Tunnels
    # the bot digs itself are safe; the cave it is about to break into is not.
    below_gap = None
    for entity in (world or {}).get("entities") or []:
        if not isinstance(entity, dict) or entity.get("type") != "hostile":
            continue
        pos = entity.get("pos")
        if not isinstance(pos, list):
            continue
        if abs(pos[0] - home[0]) <= 6 and abs(pos[2] - home[2]) <= 6 and pos[1] < home[1] + 1:
            below_gap = entity.get("dist")
            break
    if below_gap is not None:
        # Tunnel sideways away from the pocket before continuing down.
        return lateral_dig_decision(world)
    # Never dig into lava or water: the drop below is invisible from above and
    # killing the run for one ingot is never worth it.
    for cell in (world or {}).get("below") or []:
        name = str(cell.get("name") or "")
        if name in DANGEROUS_LIQUIDS or "lava" in name or "water" in name:
            # Step aside first; the lateral routine will pick a safer column.
            return lateral_dig_decision(world)
    # Never dig the block under the feet: one column down, then step into it.
    below = [int(home[0]), int(home[1] - 1), int(home[2])]
    return {"reason": f"dig down toward the diamond layer (y={DIAMOND_Y})",
            "action": "dig", "args": {"pos": below, "collect": True}}


def lateral_dig_decision(world):
    """Tunnel sideways when straight down is unsafe (a cave or a drop)."""
    pos = _pos(world)
    if pos is None:
        return None
    for offset in SIDE_OFFSETS:
        block = _neighbor_block(world, offset)
        if block is not None and block.get("name") not in DANGER_BLOCKS:
            return {"reason": f"no safe floor; tunnel through {block.get('name')}",
                    "action": "dig",
                    "args": {"pos": [int(v) for v in block["pos"]], "collect": True}}
    return None


def has_support(world, cell, depth=3):
    """True when a solid, non-dangerous block sits within ``depth`` below."""
    if not (isinstance(cell, list) and len(cell) == 3):
        return False
    for drop in range(1, depth + 1):
        block = _block_at(world, [float(cell[0]), float(cell[1] - drop),
                                  float(cell[2])])
        if block is not None and block.get("name") not in DANGER_BLOCKS:
            return True
    return False


def path_ahead_open(world, goal_pos):
    """True when no observed block blocks the first step toward the goal."""
    home = _pos(world)
    if home is None or not (isinstance(goal_pos, list) and len(goal_pos) == 3):
        return False
    dx = (goal_pos[0] > home[0]) - (goal_pos[0] < home[0])
    dz = (goal_pos[2] > home[2]) - (goal_pos[2] < home[2])
    steps = [[home[0] + dx, home[1], home[2]] if dx else None,
             [home[0], home[1], home[2] + dz] if dz else None]
    checked = 0
    for cell in steps:
        if cell is None:
            continue
        checked += 1
        if _block_at(world, [float(v) for v in cell]) is not None:
            return False
    return checked > 0


def counts_of(world):
    return ((world or {}).get("inventory") or {}).get("counts") or {}


# Anything placeable will do as a step: dirt is as good as cobble, and burning
# a log is cheaper than walking back to the mine for stone.
_STACK_PRIORITY = ("dirt", "gravel", "sand", "cobblestone", "cobbled_deepslate",
                   "andesite", "diorite", "granite", "netherrack")
_STACK_NEVER = {"oak_sapling", "birch_sapling", "spruce_sapling", "wheat_seeds"}

# Diggable ground blocks in order of acquisition cost (soft first, stone next);
# none of them compete with the mainline crafting chain.
_STACK_DIG_PREFERENCE = (
    "dirt", "grass_block", "coarse_dirt", "podzol", "sand", "red_sand",
    "gravel", "clay", "cobblestone", "stone", "cobbled_deepslate",
    "deepslate", "andesite", "diorite", "granite", "netherrack",
)


def _placeable_blocks(counts):
    """Count blocks that can be placed, excluding tools, food and seeds."""
    total = 0
    for name, amount in counts.items():
        if amount <= 0:
            continue
        if name in _STACK_NEVER:
            continue
        if name.endswith(("_pickaxe", "_axe", "_shovel", "_sword", "_hoe")):
            continue
        if name in {"stick", "coal", "charcoal", "raw_iron", "raw_gold"}:
            continue
        if name in _STACK_PRIORITY or name.endswith(("_planks", "_log", "_wood")):
            total += amount
        elif name in {"cobblestone", "cobbled_deepslate", "dirt", "gravel", "sand"}:
            total += amount
    return total


# Blocks the crafting chain still needs; spending past these hurts more than
# digging a fresh step block.
_STACK_RESERVED = {"oak_planks": 8, "birch_planks": 8, "spruce_planks": 8,
                   "jungle_planks": 8, "acacia_planks": 8, "dark_oak_planks": 8,
                   "oak_log": 6, "birch_log": 6, "spruce_log": 6,
                   "jungle_log": 6, "acacia_log": 6, "dark_oak_log": 6,
                   "stick": 4}


def pick_step_block(world):
    """A nearby cheap block to dig for a step.

    Never the block underfoot (digging it drops the bot) and never the cell it
    is standing in.
    """
    home = _pos(world)
    if home is None:
        return None
    for name in _STACK_DIG_PREFERENCE:
        for target in _candidates(world):
            if target.get("kind") != "block" or target.get("name") != name:
                continue
            pos = target.get("pos")
            if not isinstance(pos, list) or len(pos) != 3:
                continue
            # Strictly the same level.  The block one below looks close but
            # means stepping off the floor, which is how the bot kept climbing
            # down for a single step block.
            if pos[1] != home[1]:
                continue
            return target
    return None


# Stone feeds furnaces and tools even though it is not a surplus target.
_STACK_RESERVED_ALL = {"stone": 8, "cobblestone": 24, "cobbled_deepslate": 8,
                       "deepslate": 8}


def _stack_material(counts):
    """A step block only if we have more than the mainline needs.

    Dirt is free, so any amount works.  Stone and cobble are only spent above
    what the furnaces and tools will want.  Logs and planks are never a step.
    Returns None when everything is still needed -- dig a fresh block instead
    of eating into the crafting chain.
    """
    # Dirt is genuinely worthless; never reserve it.
    if counts.get("dirt", 0) > 0:
        return "dirt"
    # Everything is judged by the deficit, planks and logs included: keep what
    # the crafting chain needs, spend only the excess.  Planks reserve eight
    # (a table plus a pickaxe), logs reserve six.
    candidates = _STACK_PRIORITY + tuple(_STACK_DIG_PREFERENCE) + tuple(
        name for name in counts
        if name.endswith(("_planks", "_log", "_wood")))
    for name in candidates:
        have = counts.get(name, 0)
        if have <= 0:
            continue
        need = max(SURPLUS_TARGETS.get(name, 0),
                   _STACK_RESERVED_ALL.get(name, 0),
                   _STACK_RESERVED.get(name, 0))
        if have > need:
            return name
    return None


AIR_BLOCKS = {"air", "cave_air", "void_air"}


def headroom_ok(world):
    """True when the cell above the bot is open (jumping is possible)."""
    home = _pos(world)
    if home is None:
        return False
    above = _block_at(world, [float(home[0]), float(home[1] + 1), float(home[2])])
    if above is None:
        return True          # unobserved: assume open, the bridge verifies
    return above.get("name") in AIR_BLOCKS


def ceiling_dig_decision(world):
    """Break the ceiling so a stack can go up.

    Wanting height and having a ceiling are compatible: clear the ceiling
    instead of giving up on climbing.
    """
    home = _pos(world)
    if home is None:
        return None
    above = _block_at(world, [float(home[0]), float(home[1] + 1), float(home[2])])
    if above is None or above.get("name") in AIR_BLOCKS:
        return None
    return {"reason": f"clear the ceiling ({above.get('name')}) before stacking",
            "action": "dig",
            "args": {"pos": [int(v) for v in above["pos"]], "collect": True}}


def _pillar_ok(world):
    """Standing on solid ground is enough to stack upward."""
    return _neighbor_block(world, (0, -1, 0)) is not None


def approach_dig(world, goal_pos):
    """Dig one step toward ``goal_pos`` when walking there is blocked.

    Used after a failed pathfind: standing still or tunnelling at random never
    reaches the ore, so break the block that is actually in the way.
    """
    home = _pos(world)
    if home is None or not (isinstance(goal_pos, list) and len(goal_pos) == 3):
        return None
    dx = (goal_pos[0] > home[0]) - (goal_pos[0] < home[0])
    dz = (goal_pos[2] > home[2]) - (goal_pos[2] < home[2])
    # Work from observed neighbours instead of computed cells: the bot's
    # fractional position floors to one block while the observation may list
    # the block next to it, and a computed candidate then misses every time.
    if goal_pos[1] > home[1] + 1:
        # A stack of blocks is cheaper and safer than tunnelling up: jump, put
        # one underfoot, repeat.  Any placeable block counts, and one is
        # enough for a single step.
        stackable = _placeable_blocks(counts_of(world))
        if stackable >= 1 and _pillar_ok(world):
            return {"reason": f"stack up toward {goal_pos}",
                    "action": "pillar",
                    "args": {"item": _stack_material(counts_of(world))}}
        offsets = [(0, 2, 0), (0, 1, 0)]
    elif goal_pos[1] < home[1] - 1:
        offsets = [(0, -1, 0)]
    else:
        offsets = []
    if dx:
        offsets += [(dx, 0, 0), (dx, 1, 0)]
    if dz:
        offsets += [(0, 0, dz), (0, 1, dz)]
    if dx and dz:
        offsets.append((dx, 0, dz))
    candidates = []
    for offset in offsets:
        block = _neighbor_block(world, offset)
        if block is not None:
            candidates.append([int(v) for v in block["pos"]])
    if not candidates:
        return None
    ranges = threat_range(world)
    # Only a downward move can drop the bot, so the "is there a floor under me"
    # check matters when the goal is below.  Requiring it while climbing would
    # veto every upward dig, because the floor underfoot is rarely observed.
    if goal_pos[1] < home[1] and not has_support(world, home):
        return None
    for cell in candidates:
        if cell is None:
            continue
        block = _block_at(world, [float(v) for v in cell])
        if block is None or block.get("name") in DANGER_BLOCKS:
            continue
        # Only a downward dig can drop us: then the target cell needs a floor
        # within a short fall.  A side wall is safe to break from a ledge.
        if cell[1] < home[1] and not has_support(world, cell):
            continue
        # Do not tunnel toward a mob that is about to be able to hit us.
        unsafe = False
        for threat in threat_points(world):
            gap = _distance(cell, threat["pos"])
            if gap is not None and gap <= ranges.get(threat.get("class"), 6):
                unsafe = True
                break
        if unsafe:
            continue
        return {"reason": f"path blocked; dig toward the target through {block.get('name')}",
                "action": "dig",
                "args": {"pos": [int(v) for v in block["pos"]], "collect": True}}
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
    block = _neighbor_block(world, (0, -1, 0))
    if block is not None:
        return {"reason": f"descend toward y={target_y}, dig observed "
                          f"{block.get('name')} below",
                "action": "dig",
                "args": {"pos": [int(v) for v in block["pos"]], "collect": True}}
    # No observed floor: a cave mouth or a drop.  Step down only when a solid
    # floor is within a short fall; otherwise tunnel sideways, never straight
    # into the dark.
    floor = floor_below(world, depth=3)
    if floor is not None:
        return {"reason": f"cave mouth, floor {floor} down; step down carefully",
                "action": "move_to",
                "args": {"pos": [pos[0], pos[1] - floor, pos[2]], "range": 1}}
    return lateral_dig_decision(world)


# The scoring table prices every achievement alike.  Story progress is worth
# more than its points because it accumulates gear, and gear makes every later
# task (fighting, exploring, the nether) cheaper and safer.  So the bonus is
# staged rather than flat: with no iron kit the bot should beeline the main
# line; once it is equipped, side content competes on its own merits.
MAINLINE_WEIGHT = {"story": 1.2, "nether": 1.2, "end": 1.2}
GEARLESS_BONUS = 3.0
# A side quest this cheap is worth doing while still gearing up.
CHEAP_SIDE_COST = 12
IRON_KIT_BONUS = 1.6


def gear_stage(counts):
    """0 = pickaxe-less, 1 = stone only, 2 = iron kit, 3 = diamond, 4 = netherite."""
    counts = counts or {}
    if any(counts.get(item) for item in ("netherite_pickaxe", "netherite_sword",
                                         "netherite_axe", "netherite_chestplate",
                                         "netherite_helmet", "netherite_leggings",
                                         "netherite_boots")):
        return 4
    if any(counts.get(item) for item in ("diamond_pickaxe", "diamond_chestplate",
                                         "diamond_sword", "diamond_helmet")):
        return 3
    if any(counts.get(item) for item in ("iron_pickaxe", "iron_chestplate",
                                         "iron_sword", "iron_helmet")):
        return 2
    if any(counts.get(item) for item in ("stone_pickaxe", "stone_sword")):
        return 1
    return 0


def mainline_bonus(counts):
    """Extra multiplier applied to story achievements at the current stage."""
    stage = gear_stage(counts)
    if stage <= 1:
        return GEARLESS_BONUS   # beeline the line that produces equipment
    if stage == 2:
        return IRON_KIT_BONUS   # some gear: favour progress but not blindly
    return 1.0                  # endgame kit: play for points


def choose_objective(world, limit=10, exclude=None):
    """Pick the advancement worth doing next: points per action, best first.

    The scoring rule is explicit -- completed scored advancements are summed and
    divided by the best total -- so the objective is a value/cost ratio, not a
    fixed survival checklist.

    Only entries that have an executable plan take part: ranking the 100-point
    nether/end goals first would otherwise crowd out every reachable one, since
    those need content this harness cannot drive.

    ``exclude`` drops objectives that already proved stuck this round.
    """
    done = adv.completed_from_world(world)
    counts = _counts(world)
    skip = set(exclude or ())
    scored = []
    # Only entries with an executable plan can be chosen, so iterate that small
    # table instead of all 120 achievements -- the loop runs every step.
    for advancement_id in tg.ADVANCEMENT_PLANS:
        meta = adv.ADVANCEMENTS.get(advancement_id)
        if meta is None:
            continue
        if meta["points"] <= 0 or meta["scored"] == "no":
            continue
        if advancement_id in done or advancement_id in skip:
            continue
        if not adv.requirements_met(advancement_id, done):
            continue
        plan = tg.plan_for_advancement(advancement_id, counts)
        if plan is None:
            continue
        if plan.get("ready"):
            # Already satisfied: the only missing part is the triggering action,
            # so this is free points.  Rank it above everything else.
            scored.append({"ratio": 1e9, "id": advancement_id,
                           "points": meta["points"], "weight": 1.0,
                           "cost": 1, "contaminated": False, "plan": plan})
            continue
        cost = tg.estimate_cost(plan, counts)
        # Before an iron kit exists, every side quest competes at a lower cost
        # than the story chain and would win on ratio every time.  The chain is
        # what produces the gear that makes side quests cheap, so follow it
        # until the bot is equipped -- but still take a genuinely cheap detour
        # (a lone mob with a blade in hand).  Expensive side quests wait.
        if gear_stage(counts) < 2 and meta.get("category") != "story":
            if not (cost <= CHEAP_SIDE_COST and has_sword(counts)):
                continue
        # A target whose only accessible material sits next to a mob is a
        # detour, not a task: price it out of the running.
        penalty = 40 if objective_contaminated(world, {"plan": plan}) else 0
        weight = MAINLINE_WEIGHT.get(meta.get("category"), 1.0)
        if meta.get("category") == "story":
            # Gear compounds: without an iron kit, story progress is worth far
            # more than its raw points because it unlocks safer everything.
            weight *= mainline_bonus(counts)
        scored.append({"ratio": meta["points"] * weight / max(1, cost + penalty),
                       "id": advancement_id, "points": meta["points"],
                       "weight": weight,
                       "cost": cost, "contaminated": bool(penalty), "plan": plan})
    if not scored:
        return None
    scored.sort(key=lambda item: (-item["ratio"], item["cost"], item["id"]))
    best = scored[0]
    best["ratio"] = round(best["ratio"], 2)
    best["alternatives"] = [item["id"] for item in scored[1:limit]]
    return best


def _entry_result(entry):
    """The action result of a recent entry, whether stored as dict or JSON text."""
    result = entry.get("result")
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except (ValueError, TypeError):
            return None
    return result if isinstance(result, dict) else None


def _stuck_moves(world, threshold=2):
    """True when the last few moves all ended at the same position.

    The server answers a failed path with a normal result carrying the bot's
    unchanged position -- no error code at all -- so a trap can only be spotted
    by comparing where each move actually stopped.  The Runner stores results as
    compact JSON text, hence the parsing.
    """
    positions = []
    for entry in reversed(recent_actions(world)):
        if entry.get("action") != "move_to":
            break
        result = _entry_result(entry)
        pos = result.get("pos") if result else None
        if not (isinstance(pos, list) and len(pos) == 3):
            return False
        positions.append(tuple(round(v) for v in pos))
        if len(positions) >= threshold:
            break
    return len(positions) >= threshold and len(set(positions)) == 1


def _last_error_code(world):
    """Error code of the most recent action, or None."""
    for entry in reversed(recent_actions(world)):
        error = entry.get("error")
        if isinstance(error, dict) and error.get("code"):
            return str(error["code"])
        if entry.get("action"):
            return None
    return None


def recent_actions(world, limit=24):
    """The last few action records the Runner attached to the observation."""
    entries = (world or {}).get("recent") or []
    return [e for e in entries[-limit:] if isinstance(e, dict)]


def stuck_on(world, action, args, threshold=3):
    """True when the same action *and target* was just attempted repeatedly.

    ``decide`` is otherwise stateless, so without this it happily retries the
    exact call that the server keeps rejecting (the craft-pickaxe loop).
    Comparing ``args`` too matters for movement: the same walk to the same
    coordinate three times means the pathfinder is not making progress, even
    though every call reported success.
    """
    streak = 0
    for entry in reversed(recent_actions(world)):
        if entry.get("action") != action:
            break
        if args is not None and entry.get("args") is not None:
            if entry.get("args") != args:
                break
        streak += 1
        if streak >= threshold:
            return True
    return False


def completed_stations(world):
    """Milestones that are already satisfied, from the bag *and* the ground.

    A placed crafting table lives in the world, not in the inventory: after a
    death the bag is empty while the table is still standing next to the bot.
    Counting only the inventory makes the plan restart at "make a table" and
    loop there forever.
    """
    counts = _counts(world)
    done = set()
    # Tools imply the *capability*, not the station: a pickaxe survived a
    # cleared inventory while the table it was made on was gone.  Only an
    # observed station counts as built; otherwise the plan keeps trying to
    # craft at a table that is not there.
    if counts.get("stone_pickaxe"):
        done.add("wooden_pickaxe")
    if station_available(world, "crafting_table", max_distance=64):
        done.add("crafting_table")
    if station_available(world, "furnace", max_distance=64):
        done.add("furnace")
    return done


def completed_progress(world):
    """How far the current objective got, for the diagnostic line."""
    done = adv.completed_from_world(world)
    return {"completed": len(done), "points": adv.score(done),
            "points_left": adv.unclaimed_points(done)}


def path_clear_decision(world, max_distance=2.5):
    """Something is blocking the way: dig it out.

    Tried in order: an observed block in the way, then the block underfoot
    (sinking out of a pit), so a trapped bot always has an exit.
    """
    pos = _pos(world)
    for candidate in (world or {}).get("candidates") or []:
        if candidate.get("kind") != "block":
            continue
        distance = candidate.get("distance")
        if not isinstance(distance, (int, float)) or distance > max_distance:
            continue
        dig = candidate.get("dig")
        if not dig:
            continue
        return {"reason": f"blocked: dig through {candidate.get('name')}",
                "action": "dig", "args": dict(dig)}
    # Only observed cells are diggable; if neither neighbour was observed the
    # caller should pick another approach instead of sending an ungrounded dig.
    for offset, label in (((0, 1, 0), "above"), ((0, -1, 0), "below")):
        block = _neighbor_block(world, offset)
        if block is not None:
            return {"reason": f"blocked: dig out {label} through {block.get('name')}",
                    "action": "dig",
                    "args": {"pos": [int(v) for v in block["pos"]], "collect": True}}
    # Not observed: compute the cell anyway.  StrategyPlanner verifies it with
    # get_block and ships the proof, so the executor still gets a grounded cell.
    home = _pos(world)
    if home is not None:
        below = [home[0], home[1] - 1, home[2]]
        return {"reason": f"blocked: dig out downward at {below}",
                "action": "dig", "args": {"pos": below, "collect": True}}
    return None


def pillar_decision(world):
    """Stack a block on observed solid ground to climb out of a hole."""
    material = shelter_material(_counts(world))
    if material is None:
        return None
    # Aim at the top of a block we actually observed, never at a guessed cell.
    for block in (world or {}).get("blocks") or []:
        pos = block.get("pos")
        if isinstance(pos, list) and len(pos) == 3:
            above = [int(pos[0]), int(pos[1]) + 1, int(pos[2])]
            return {"reason": f"stuck: stack {material} on observed ground and climb",
                    "action": "place", "args": {"item": material, "pos": above}}
    return None


def path_failed(world):
    """True when the last navigation attempt failed, however it was reported."""
    return (_last_error_code(world) in TRAPPED_CODES
            or _stuck_moves(world))


def is_trapped(world):
    """True only when navigation *keeps* failing.

    Being trapped implies failed navigation, but failed navigation does not
    imply being trapped: a target can simply be far, the path complex, or the
    chunk briefly unloaded.  One failed move is a retry; several in a row is a
    trap.  ``_stuck_moves`` already fires on the second identical no-progress
    move, so repeating that signal is what promotes failure to trapped.
    """
    # Count consecutive move failures across the recent history (an explicit
    # error code and a silent no-progress move both count).
    streak = 0
    for entry in recent_actions(world):
        if entry.get("action") != "move_to":
            break
        result = _entry_result(entry)
        error = entry.get("error") or {}
        if error.get("code") in TRAPPED_CODES:
            streak += 1
        elif isinstance(result, dict) and isinstance(result.get("pos"), list):
            home = _pos(world)
            if home is not None and _distance(
                    [math.floor(v) for v in result["pos"]], home) < 1:
                streak += 1
            else:
                break
        else:
            break
    return streak >= 3


def last_move_target(world):
    """Where the last move was trying to go, as a cell, or None."""
    for entry in recent_actions(world):
        if entry.get("action") != "move_to":
            continue
        args = entry.get("args") or {}
        pos = args.get("pos")
        if isinstance(pos, list) and len(pos) == 3:
            return [int(v) for v in pos]
        if args.get("x") is not None and args.get("z") is not None:
            home = _pos(world) or [0, 0, 0]
            return [int(args["x"]), int(home[1]), int(args["z"])]
    return None


def is_actually_trapped(world):
    """True only when solid blocks are observed on all four sides.

    A slowdown inside a corridor the bot dug itself is not a trap: the sides are
    open, and breaking the ceiling "to escape" would wreck the mine and can open
    into something worse.  Requiring all four sides to be observed solid keeps
    the escape primitives for the closed-in case they were written for.
    """
    pos = _pos(world)
    if pos is None:
        return False
    solid = 0
    for offset in SIDE_OFFSETS:
        if _neighbor_block(world, offset) is not None:
            solid += 1
    return solid == len(SIDE_OFFSETS)


def unstick_decision(world):
    """Escape a trap, alternating between the three things that work.

    A bot can be trapped in more than one way, and the previous attempt tells
    us which one is still failing:
      * digging down failed with ``nothing_to_dig`` -> the floor is air, so the
        trap is a roofed pit: dig *upward* instead,
      * stacking failed -> no blocks to stack, dig again,
      * otherwise start with digging down.
    """
    pos = _pos(world)
    if pos is None:
        return None
    last_action = None
    for entry in reversed(recent_actions(world)):
        if entry.get("action") in ("dig", "place"):
            last_action = entry["action"]
            break
    up = _neighbor_block(world, (0, 1, 0))
    down = _neighbor_block(world, (0, -1, 0))
    if last_action == "dig" and up is not None:
        return {"reason": "trapped: floor is open, dig upward out of the pit",
                "action": "dig",
                "args": {"pos": [int(v) for v in up["pos"]], "collect": True}}
    if last_action == "place" and down is not None:
        return {"reason": "trapped: no material to stack, dig downward",
                "action": "dig",
                "args": {"pos": [int(v) for v in down["pos"]], "collect": True}}
    forward = path_clear_decision(world)
    if forward is not None:
        return forward
    if pos is not None:
        # Nothing observed: compute and let the planner prove it live.
        cell = [pos[0], pos[1] + 1, pos[2]] if last_action == "dig" else [pos[0], pos[1] - 1, pos[2]]
        return {"reason": "trapped: dig the computed neighbour out",
                "action": "dig", "args": {"pos": cell, "collect": True}}
    return None


# ---------------------------------------------------------------------------
# Stage machine
# ---------------------------------------------------------------------------
# The old flow was a tower of ifs: every new rule fought the previous one and
# the agent kept re-deciding the same thing.  This replaces the "what next"
# question with an explicit ladder, so progress is monotone and each stage has
# one job.
STAGES = ("wood", "tools", "stock", "station", "mine", "smelt", "done")

_GEAR_TARGETS = {
    "wooden": ("wooden_pickaxe",),
    "stone": ("stone_pickaxe",),
    "iron": ("iron_pickaxe",),
}


WOOD_SEARCH_LIMIT = 4


def _wood_search_exhausted(world):
    """True when several wood searches in a row found nothing.

    Stockpiling eight logs is a nicety; blocking the whole mainline because the
    area is treeless is not.  After a few empty searches the stage advances and
    the bot works with what it has.
    """
    misses = 0
    for entry in reversed(recent_actions(world)):
        if entry.get("action") != "find_blocks":
            break
        args = entry.get("args") or {}
        types = args.get("types") or []
        if not any(str(t).endswith("_log") for t in types):
            continue
        result = _entry_result(entry)
        if result is None:
            break
        total = result.get("total") or len(result.get("blocks") or [])
        if total:
            return False
        misses += 1
        if misses >= WOOD_SEARCH_LIMIT:
            return True
    return False


def _reachable_wood(world):
    """A tree the bot could actually walk to and chop right now."""
    return pick_candidate(world, tuple(GATHER_BLOCKS["log"])) is not None


def current_stage(world, goal_item=None):
    """Which rung of the ladder the bot is on."""
    counts = _counts(world)
    if goal_item in (None, ""):
        # No pinned goal: leave the objective ranking (and the model) alone.
        return "done"
    if goal_item == "iron_ingot":
        # Wood gates everything: no wood -> no table -> no stone tools, and
        # descending first is how the bot ends up back at the surface for
        # sticks.  Stock the full target before touching stone.
        if (tg.count_of(counts, "log") < SURPLUS_TARGETS.get("log", 8)
                and not _wood_search_exhausted(world)
                and _reachable_wood(world)):
            return "wood"
        # Tools first: nothing else can be mined bare-handed.
        if not any(counts.get(tool) for tool in
                   ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe", "diamond_pickaxe")):
            return "tools"   # no pickaxe at all: stone cannot be mined
        if (not any(counts.get(tool) for tool in
                    ("stone_pickaxe", "iron_pickaxe", "diamond_pickaxe"))):
            return "tools"   # upgrade to stone next
        if tool_material(counts) == "iron" and not counts.get("iron_pickaxe"):
            return "tools"
        # With ore in the bag, smelting outranks any remaining stockpiling:
        # the goal is one ingot, not a full pantry.
        if (tg.count_of(counts, "raw_iron") or counts.get("iron_ore")
                or counts.get("iron_ingot")):
            if not counts.get("iron_ingot"):
                return "smelt"
            return "done"
        # Then supplies, so the mine trip is not interrupted for wood.
        if any(tg.count_of(counts, name) < target
               for name, target in SURPLUS_TARGETS.items()):
            return "stock"
        # Then the furnace, which needs a table plus eight cobble.
        if not counts.get("furnace") and not station_available(world, "furnace"):
            return "station"
        if not counts.get("iron_ingot"):
            ore = tg.count_of(counts, "raw_iron")
            if ore or counts.get("iron_ore"):
                return "smelt"
            return "mine"
        return "done"
    return "mine"


def stage_decision(world, stage, goal_item=None):
    """One concrete action for the current stage, or None to fall through."""
    counts = _counts(world)
    prefix = ""
    if stage == "wood":
        names = tuple(GATHER_BLOCKS["log"])
        tree = pick_candidate(world, names)
        if tree:
            decision = gather_decision(world, tree)
            if decision:
                return decision
        # Trees exist but all sit above reach height: the bot is underground.
        # Climb instead of searching again -- find_blocks cannot conjure a tree
        # at the current depth.
        home = _pos(world)
        above_tree = None
        for candidate in _candidates(world):
            if candidate.get("kind") != "block" or candidate.get("name") not in names:
                continue
            pos = candidate.get("pos")
            if not isinstance(pos, list):
                continue
            if home is not None and pos[1] > home[1] + 1:
                above_tree = candidate
                break
        if above_tree is not None:
            stair = stair_up_decision(world, above_tree["pos"])
            if stair is not None:
                stair["reason"] = f"{prefix}climb toward wood: " + stair["reason"]
                return stair
            ceiling = ceiling_dig_decision(world)
            if ceiling is not None:
                ceiling["reason"] = f"{prefix}climb toward wood: " + ceiling["reason"]
                return ceiling
        radius, limit = search_radius(world, names)
        if radius is not None:
            return {"reason": f"{prefix}need wood; search nearby",
                    "action": "find_blocks",
                    "args": {"types": list(names), "radius": radius, "limit": limit}}
        wander = wander_decision(world)
        if wander is not None:
            wander["reason"] = f"{prefix}need wood; wander further"
            return wander
        return {"reason": f"{prefix}need wood; explore",
                "action": "find_blocks",
                "args": {"types": list(names), "radius": SEARCH_RADIUS, "limit": 8}}

    if stage == "tools":
        material = tool_material(counts)
        want = _GEAR_TARGETS.get(material, ("stone_pickaxe",))[0]
        # Can't skip the wooden tier: stone needs a wooden pickaxe first.
        if not counts.get("wooden_pickaxe") and material != "wooden":
            want = "wooden_pickaxe"
        if not counts.get(want):
            craft = ready_craft({"craft": [{"abstract": want, "item": want,
                                            "count": 1, "kind": "craft"}]},
                                counts, world)
            if craft:
                return {"reason": f"{prefix}make the {want}",
                        "action": "craft", "args": {"item": want, "count": 1}}
            # Materials missing: gather what the recipe needs.
            recipe = tg.RECIPES.get(want) or {}
            for ingredient in (recipe.get("inputs") or {}):
                abstract = _abstract_for_concrete(ingredient)
                if abstract is None:
                    continue
                if tg.count_of(counts, abstract) > 0:
                    continue
                target = pick_candidate(world, GATHER_BLOCKS.get(abstract, (ingredient,)))
                if target:
                    decision = gather_decision(world, target)
                    if decision:
                        return decision
                radius, limit = search_radius(world, GATHER_BLOCKS.get(abstract, (ingredient,)))
                if radius is not None:
                    return {"reason": f"{prefix}need {ingredient} for the {want}",
                            "action": "find_blocks",
                            "args": {"types": list(GATHER_BLOCKS.get(abstract, (ingredient,))),
                                     "radius": radius, "limit": limit}}
        return None

    if stage == "stock":
        for name, target in SURPLUS_TARGETS.items():
            if tg.count_of(counts, name) >= target:
                continue
            if name == "log" and not _reachable_wood(world):
                continue
            names = GATHER_BLOCKS.get(name, (name,))
            # No pickaxe means no mining: gathering stone bare-handed is
            # refused downstream and would loop here.
            needed = next((tg.TOOL_FOR_BLOCK[b] for b in names
                           if b in tg.TOOL_FOR_BLOCK), None)
            if needed and not tg.has_tool(counts, needed):
                continue
            target_block = pick_candidate(world, names)
            if target_block:
                decision = gather_decision(world, target_block)
                if decision:
                    decision["reason"] = f"{prefix}stock up on {name}: " + decision["reason"]
                    return decision
            radius, limit = search_radius(world, names)
            if radius is not None:
                return {"reason": f"{prefix}stock up on {name}",
                        "action": "find_blocks",
                        "args": {"types": list(names), "radius": radius, "limit": limit}}
        return None

    if stage == "station":
        # Need a table in reach (or in hand) and eight cobble for the furnace.
        if counts.get("crafting_table") and not station_available(world, "crafting_table"):
            return {"reason": f"{prefix}place the crafting table",
                    "action": "place", "args": {"item": "crafting_table"}}
        if not station_available(world, "crafting_table"):
            target_block = pick_candidate(world, ("crafting_table",), max_risk=3,
                                          avoid_mobs=False)
            if target_block:
                return {"reason": f"{prefix}walk to the crafting table",
                        "action": "move_to",
                        "args": {"pos": [int(v) for v in target_block["pos"]], "range": 2}}
            if tg.count_of(counts, "plank") + tg.count_of(counts, "planks") >= 4:
                return {"reason": f"{prefix}make a crafting table",
                        "action": "craft", "args": {"item": "crafting_table", "count": 1}}
            return None
        if counts.get("cobblestone", 0) < 8:
            target_block = pick_candidate(world, GATHER_BLOCKS["cobblestone"])
            if target_block:
                return gather_decision(world, target_block)
            return {"reason": f"{prefix}need cobblestone for a furnace",
                    "action": "find_blocks",
                    "args": {"types": list(GATHER_BLOCKS["cobblestone"]),
                             "radius": SEARCH_RADIUS, "limit": 16}}
        if not counts.get("furnace"):
            return {"reason": f"{prefix}craft the furnace",
                    "action": "craft", "args": {"item": "furnace", "count": 1}}
        return None

    if stage == "mine":
        # What to mine depends on the pinned goal: the smelt milestones want
        # iron, diamond wants the deep layer.  The old code always searched for
        # iron, which is why a diamond run kept farming iron at y=73.
        goal = (world.get("goal_item") or "") if isinstance(world, dict) else ""
        if goal in ("diamond", "diamond_pickaxe"):
            names = ("diamond_ore", "deepslate_diamond_ore")
            target_y = DIAMOND_Y
            label = "diamond"
        else:
            names = GATHER_BLOCKS.get("raw_iron", ("iron_ore", "deepslate_iron_ore"))
            target_y = 16
            label = "iron"
        ore = pick_candidate(world, names)
        if ore:
            decision = gather_decision(world, ore)
            if decision:
                return decision
            return {"reason": f"{prefix}dig the {label} ore at {ore.get('pos')}",
                    "action": "find_blocks",
                    "args": {"types": list(names), "radius": SEARCH_RADIUS, "limit": 8}}
        home = _pos(world)
        if home is not None and home[1] > target_y:
            descend = vertical_dig_decision(world, goal) or descend_decision(
                world, target_y=target_y)
            if descend:
                return descend
        return {"reason": f"{prefix}look for {label} ore",
                "action": "find_blocks",
                "args": {"types": list(names), "radius": SEARCH_RADIUS, "limit": 8}}

    if stage == "smelt":
        furnace = pick_candidate(world, ("furnace",), max_risk=3, avoid_mobs=False)
        if furnace:
            home = _pos(world)
            pos = furnace.get("pos")
            gap = _distance(home, pos) if home is not None else None
            if isinstance(gap, (int, float)) and gap > REACH:
                return {"reason": f"{prefix}walk to the furnace",
                        "action": "move_to",
                        "args": {"pos": [int(v) for v in pos], "range": 2}}
            recipe = tg.RECIPES.get("iron_ingot") or {}
            ingredients = [{"op": "put", "from": "inventory", "item": name,
                            "count": amount}
                           for name, amount in (recipe.get("inputs") or {}).items()]
            return {"reason": f"{prefix}smelt the iron",
                    "action": "window/act",
                    "args": {"target": {"pos": [int(v) for v in pos]},
                             "ops": ingredients + [{"op": "take", "from": "output",
                                                    "item": "iron_ingot", "count": 1}]}}
        # The furnace may still be in the bag: put it down before searching
        # for one that does not exist.
        if counts.get("furnace"):
            return {"reason": f"{prefix}place the furnace to smelt",
                    "action": "place",
                    "args": {"item": "furnace", "evidence": None}}
        if counts.get("cobblestone", 0) >= 8 and counts.get("crafting_table"):
            return {"reason": f"{prefix}make a furnace to smelt",
                    "action": "craft", "args": {"item": "furnace", "count": 1}}
        return {"reason": f"{prefix}need a furnace to smelt",
                "action": "find_blocks",
                "args": {"types": ["furnace"], "radius": SEARCH_RADIUS, "limit": 4}}

    return None


def decide(world, *, goal=None, goal_item=None):
    """Deterministic decision for a routine step, or None to defer to the LLM.

    Order: non-negotiable survival, then the best-value advancement, then the
    tooling it needs.  If the chosen objective keeps producing the same rejected
    call, it is dropped and the next-best objective takes over.
    """
    status = _status(world)
    # Survival mode: no resource goal.  Judge the scene and act on it --
    # engage, retreat, bunker, or hold position.
    if goal_item == "survival":
        # Soft judgement: the model decides what this scene calls for, with the
        # deterministic rules only as a safety net for the urgent cases (a
        # cornered bot must not wait for a model round-trip).
        status = _status(world)
        health = _health(status)
        closest = (threats(world) or [None])[0]
        cornered = (health <= CRITICAL_HEALTH and closest is not None
                    and isinstance(closest.get("dist"), (int, float))
                    and closest["dist"] <= 3)
        # Only an *unarmed* cornered bot needs the reflex: with a real weapon
        # the model can judge the fight, and the old rule kept running away
        # from mobs the bot could simply kill.
        if cornered and gear_stage(_counts(world)) < 1:
            urgent = survival_decision(world)
            if urgent is not None:
                return urgent
        # Everything else: hand the scene to the model.
        raise RuntimeError("survival scene belongs to the model judge")

    if status.get("ready") is False:
        return {"reason": "bot is not ready; wait locally", "action": "wait",
                "args": {"seconds": 2}}
    if status.get("busy"):
        return {"reason": f"bot busy with {status['busy']}; wait", "action": "wait",
                "args": {"seconds": 1}}

    # The current best objective decides whether closing in is allowed: only a
    # kill task may approach a mob, everything else breaks contact.
    preview = choose_objective(world)
    kill_task = (bool(preview and (preview.get("plan") or {}).get("action") == "attack")
                 or engagement_target(world) is not None)
    urgent = survival_decision(world, allow_fight=kill_task)
    if urgent is not None:
        return urgent

    # Everything past the safety net is a judgement call, and a call this code
    # gets hard-coded wrong in every new scene (frozen towers, refused fights,
    # grinding a number).  With the switch on, the model judges the scene.
    if _MODEL_JUDGE:
        raise RuntimeError("routine step belongs to the model judge")

    # The last move failed to find a path: we are boxed in, so dig out before
    # trying anything else (a task that needs walking is unreachable).
    # A silent no-op move (same position twice) counts as trapped as well.
    # `target_attempt_exhausted` is the wrapper the runtime reports once the
    # per-target recovery budget runs out; its cause is still path_not_found.
    # Navigation failing *is* being trapped: there is no separate "stuck"
    # concept, whether the cause is a wall, a drop or a corridor the pathfinder
    # refuses.  The response is the same -- dig toward where we were going.
    if path_failed(world):
        if not is_trapped(world):
            # A failed move means the straight line is blocked.  Do not idle:
            # fall through so the task layer can stack up or dig toward the
            # target instead of retrying the same path.
            world = dict(world)
            world["_path_blocked"] = True
        goal = last_move_target(world) or _pos(world)
        tunnel = approach_dig(world, goal)
        if tunnel is not None:
            tunnel["reason"] = "[trapped] " + tunnel["reason"]
            return tunnel
        # Never idle here: if we cannot walk to the goal, break toward it or
        # pick a different heading.  Waiting just burns the budget in place.
        escape = unstick_decision(world)
        if escape is not None:
            escape["reason"] = "[trapped] " + escape["reason"]
            return escape
        wander = wander_decision(world)
        if wander is not None:
            wander["reason"] = "[trapped] " + wander["reason"]
            return wander
        return {"reason": "trapped: turn and move elsewhere",
                "action": "move_to",
                "args": {"pos": [int(v + (3 if i == 0 else 2)) for i, v in
                                 enumerate(_pos(world) or [0, 64, 0])],
                         "range": 1}}

    # A station behind us is worth more in the bag than in the ground: rebuild
    # cost is small, but walking back from a new mine is not.  Trigger when the
    # current objective's target sits well past a nearby station.
    objective = choose_objective(world)
    if objective is not None:
        plan = objective.get("plan") or {}
        far_target = None
        home = _pos(world)
        if home is not None:
            for candidate in _candidates(world):
                name = candidate.get("name")
                pos = candidate.get("pos")
                if not isinstance(pos, list) or name is None:
                    continue
                if name in ("crafting_table", "furnace"):
                    continue
                gap = _distance(home, pos)
                if isinstance(gap, (int, float)) and gap > STATION_ABANDON:
                    far_target = pos
                    break
        if far_target is not None:
            # Do not pack up a station the current plan still needs: packing it
            # mid-craft is how a table got dug up and immediately rebuilt.
            plan_now = tg.plan_next(_counts(world))
            still_needed = False
            if plan_now:
                blocked = plan_now.get("blocked") or []
                named = plan_now.get("craft") or plan_now.get("needs") or []
                text = str(blocked) + str(named) + str(plan_now.get("needs_table"))
                still_needed = "crafting_table" in text or "table" in str(blocked)
            if not still_needed:
                reclaim = reclaim_station_decision(world, far_target)
                if reclaim is not None:
                    return reclaim

    # Being inside a block breaks placement and movement: clear the cell at the
    # body and above the head before doing anything else.
    home = _pos(world)
    if home is not None:
        for offset in ((0, 0, 0), (0, 1, 0)):
            cell = [float(home[0] + offset[0]), float(home[1] + offset[1]),
                    float(home[2] + offset[2])]
            block = _block_at(world, cell)
            if block is not None and block.get("name") not in AIR_BLOCKS:
                return {"reason": f"stuck inside {block.get('name')}; clear the cell",
                        "action": "dig",
                        "args": {"pos": [int(v) for v in block["pos"]], "collect": True}}

    # Keep the mine lit: a torch in reach is worth more than three more metres
    # of tunnel, because unlit corridors spawn mobs behind us.
    pickup = pickup_drop_decision(world)
    if pickup is not None:
        return pickup
    junk = junk_drop_decision(world)
    if junk is not None:
        return junk
    seal = seal_shaft_decision(world)
    if seal is not None:
        return seal
    torch = torch_decision(world)
    if torch is not None:
        return torch

    # A fight we are confident of winning takes priority: clearing the mob is
    # what unblocks the mining that comes next, and letting it stand there just
    # costs health later.
    winnable = engagement_target(world)
    if winnable is not None and winnable.get("id") is not None:
        return {"reason": f"clear the {winnable['name']} before working here",
                "action": "attack", "args": {"entity_id": winnable["id"]}}

    # We just broke a block and its drop is still on the floor.
    loot = loot_decision(world)
    if loot is not None:
        return loot

    # We just opened the cell overhead: step up into it (no jump action exists).
    climb = climb_decision(world)
    if climb is not None:
        return climb

    # Just respawned: one cheap attempt to recover our own drops.
    respawn_loot = death_loot_decision(world)
    if respawn_loot is not None:
        return respawn_loot

    # Someone is talking: answer briefly, then get back to work.
    greeting = chat_decision(world)
    if greeting is not None:
        return greeting

    # The stage ladder decides what this session is working on.  It answers
    # first so the agent stops re-deriving the whole plan every step; only when
    # the stage has nothing concrete to say does the older plan machinery run.
    stage = current_stage(world, goal_item)
    if stage != "done":
        staged = stage_decision(world, stage, goal_item)
        if staged is not None:
            return staged

    # Known-good next steps run first; anything unusual falls through to the
    # full plan derivation below.
    quick = quick_actions.quick_action(world, goal_item=goal_item)
    if quick is not None:
        return quick

    # A pinned goal item overrides the value ranking: follow exactly that chain
    # and ignore tempting achievements off to the side.
    if goal_item is not None:
        counts = _counts(world)
        if counts.get(goal_item):
            return None  # already crafted; nothing left to drive
        plan = tg.plan_materials(goal_item, 1, counts,
                                 wood=tg.wood_prefix(counts),
                                 stations_placed=completed_stations(world))
        if plan is not None:
            return _decide_for(world, {"id": goal_item, "points": 5,
                                       "plan": plan})
        return None

    skip = set()
    for _ in range(3):
        objective = choose_objective(world, exclude=skip)
        if objective is None:
            # No scored objective is reachable yet (or the server reported no
            # advancements at all): fall back to the plain tooling route so the
            # bot still builds the basics instead of idling.
            counts = _counts(world)
            plan = tg.plan_next(counts, completed=completed_stations(world),
                                 wood=tg.wood_prefix(counts),
                                 stations_placed=completed_stations(world))
            if plan is None:
                return None
            return _decide_for(world, {"id": "tooling", "points": 0, "plan": plan})
        decision = _decide_for(world, objective)
        if decision is None:
            return None
        if not stuck_on(world, decision["action"], decision.get("args")):
            return decision
        # Repeating the same rejected call: try an escape primitive before
        # giving up on this objective entirely.
        escape = unstick_decision(world)
        if escape is not None:
            return escape
        # Same call rejected three times: this objective is not working out.
        skip.add(objective["id"])
    patrol = patrol_decision(world)
    if patrol is not None:
        patrol["reason"] = "every objective is stuck; move and re-observe"
        return patrol
    return {"reason": "every objective is stuck; dig out and re-observe",
            "action": "dig",
            "args": {"pos": [int((_pos(world) or [0, 64, 0])[0]) + 1,
                             int((_pos(world) or [0, 64, 0])[1]),
                             int((_pos(world) or [0, 64, 0])[2])],
                     "collect": True}}


def _decide_for(world, objective):
    """Turn one chosen objective into a concrete action."""
    counts = _counts(world)
    wood = tg.wood_prefix(counts)
    plan = objective["plan"]
    # The first rule of vertical movement: if the target is far above us and we
    # carry blocks, stack up.  Checked before any plan branch so a craft plan
    # that is merely missing wood cannot send the bot tunnelling downward.
    home = _pos(world)
    if home is not None:
        wanted = set()
        for abstract, names in GATHER_BLOCKS.items():
            wanted.update(names)
        # Stacking is for targets that are both high AND far.  A tree two
        # blocks to the side is a two-step walk plus a dig, not a tower.
        above = [c for c in _candidates(world)
                 if c.get("name") in wanted
                 and isinstance(c.get("pos"), list)
                 and c["pos"][1] > home[1] + 2
                 and _horizontal_gap(home, c["pos"]) > STACK_MIN_GAP] if path_failed(world) else []
        if above:
            stackable = _placeable_blocks(counts)
            if stackable >= 1:
                if headroom_ok(world):
                    return {"reason": f"stack up toward {above[0]['pos']}",
                            "action": "pillar",
                            "args": {"item": _stack_material(_counts(world))}}
                ceiling = ceiling_dig_decision(world)
                if ceiling is not None:
                    return ceiling

    if plan is None or plan.get("blocked"):
        plan = tg.plan_next(counts, completed=completed_stations(world), wood=wood,
                                 stations_placed=completed_stations(world))
        if plan is None:
            return None
    prefix = f"[{objective['id'].split('/')[-1]} {objective['points']}分] "

    if plan.get("ready"):
        wanted_action = plan.get("action")
        if wanted_action == "attack":
            victim = kill_candidate(world)
            if victim and victim.get("id") is not None:
                return {"reason": f"{prefix}attack a lone {victim['name']} "
                                  f"at {victim.get('dist')}m",
                        "action": "attack", "args": {"entity_id": victim["id"]}}
            if kill_judgement_needed(world):
                # The hard rule abstains; the model costs nothing to ask.
                return None
            patrol = patrol_decision(world)
            if patrol is not None:
                patrol["reason"] = f"{prefix}no lone mob yet; scout around"
                return patrol
            return {"reason": f"{prefix}no lone mob yet; keep clear of the pack",
                    "action": "move_to",
                    "args": {"pos": [int(home[0]) + 5, int(home[1]), int(home[2])],
                             "range": 1}}
        if wanted_action in ("use_item", "interact", "equip"):
            # The requirement is in the bag; the trigger is an item use (sleep
            # in the bed, breed with wheat, fill the bucket at lava).  The item
            # list lives in the achievement table, not in the ready plan.
            spec = tg.ADVANCEMENT_PLANS.get(plan.get("goal")) or {}
            for name in (spec.get("items") or {}):
                if tg.count_of(counts, name) > 0:
                    return {"reason": f"{prefix}trigger {wanted_action}: {name}",
                            "action": wanted_action, "args": {"item": name}}
        patrol = patrol_decision(world)
        if patrol is not None:
            patrol["reason"] = f"{prefix}requirement met; round while it awards"
            return patrol
        return {"reason": f"{prefix}requirement met, re-observe",
                "action": "find_blocks",
                "args": {"types": ["stone"], "radius": 16, "limit": 8}}

    station = first_station(plan)
    if station and counts.get(station) and not station_available(world, station):
        # A placement that failed for lack of ground means we are on a treetop
        # or a ledge: walk to solid ground first instead of retrying the place.
        if _last_error_code(world) in ("no_support", "blocked_by_self", "occupied"):
            solid = pick_candidate(world, ("cobblestone", "stone", "dirt",
                                           "grass_block", "andesite", "diorite"))
            if solid:
                # Aim the placement at a known solid block instead of letting the
                # server guess a spot on a treetop.
                pos = solid["pos"]
                above = [round(pos[0]), round(pos[1]) + 1, round(pos[2])]
                return {"reason": f"{prefix}place {station} on solid ground",
                        "action": "place",
                        "args": {"item": station, "pos": above}}
            # Nothing solid in sight either: look for ground explicitly rather
            # than hammering the same rejected placement.
            return {"reason": f"{prefix}no ground here for {station}; find some",
                    "action": "find_blocks",
                    "args": {"types": ["grass_block", "dirt", "stone", "cobblestone"],
                             "radius": SEARCH_RADIUS, "limit": 8}}
        return {"reason": f"{prefix}place {station} before crafting",
                "action": "place", "args": {"item": station}}

    # A station the current craft needs may have been left behind (or never
    # placed).  Without this the plan looks complete while ready_craft answers
    # "no", and _decide_for falls through to None: the agent stops dead.
    required = tg.RECIPES.get((plan.get("craft") or [{}])[0].get("abstract", ""), {}).get("station")
    if required and not station_available(world, required):
        if counts.get(required):
            return {"reason": f"{prefix}place {required} before crafting",
                    "action": "place", "args": {"item": required}}
        if tg.count_of(counts, "plank") >= 4 or tg.count_of(counts, "planks") >= 4:
            return {"reason": f"{prefix}craft a {required} to work at",
                    "action": "craft", "args": {"item": required, "count": 1}}
        # Chop whatever wood is already in sight instead of re-querying for it
        # forever: a search that keeps succeeding but never digs is a loop.
        wood_names = tuple(GATHER_BLOCKS["log"])
        tree = pick_candidate(world, wood_names)
        if tree:
            decision = gather_decision(world, tree)
            if decision:
                decision["reason"] = prefix + decision["reason"]
                return decision
        return {"reason": f"{prefix}need wood for a {required}",
                "action": "find_blocks",
                "args": {"types": list(wood_names),
                         "radius": SEARCH_RADIUS, "limit": 8}}

    craft = ready_craft(plan, counts, world)
    if craft:
        if craft.get("kind") == "smelt":
            # Smelting runs through the furnace window, not a craft call.
            furnace = pick_candidate(world, ("furnace",), max_risk=3, avoid_mobs=False)
            if furnace is None:
                return {"reason": f"{prefix}need a furnace in reach to smelt {craft['item']}",
                        "action": "find_blocks",
                        "args": {"types": ["furnace"], "radius": SEARCH_RADIUS, "limit": 4}}
            # Use true 3D distance: the candidate list ranks by a cheap
            # Chebyshev metric, which understates gaps across floors.
            home = _pos(world)
            furnace_pos = furnace.get("pos")
            if home is not None and isinstance(furnace_pos, list):
                gap = _distance(home, furnace_pos)
            else:
                gap = furnace.get("distance")
            if isinstance(gap, (int, float)) and gap > REACH:
                # The furnace was left behind while we mined; walk back to it,
                # the window can only be opened from arm's length.
                return {"reason": f"{prefix}walk back to the furnace to smelt {craft['item']}",
                        "action": "move_to",
                        "args": {"pos": [round(v) for v in furnace["pos"]], "range": 2}}
            recipe = tg.RECIPES.get(craft["abstract"]) or {}
            ingredients = [{"op": "put", "from": "inventory", "item": name, "count": amount}
                           for name, amount in (recipe.get("inputs") or {}).items()]
            return {"reason": f"{prefix}smelt {craft['item']} in the furnace",
                    "action": "window/act",
                    "args": {"target": {"pos": [round(v) for v in furnace["pos"]]},
                             "ops": ingredients + [{"op": "take", "from": "output",
                                                    "item": craft["item"], "count": 1}]}}
        return {"reason": f"{prefix}craft {craft['item']} for {plan['goal']}",
                "action": "craft",
                "args": {"item": craft["item"], "count": craft.get("count", 1)}}

    for abstract, concrete in needed_gather(plan, counts):
        if abstract == "kill":
            # A kill drop: hunt the mob that yields it, or wait for a sighting.
            spec = tg.KILL_DROPS.get(concrete) or {}
            mob = spec.get("target")
            prey = None
            for candidate in _candidates(world):
                if (candidate.get("kind") == "entity"
                        and candidate.get("name") == mob
                        and candidate.get("id") is not None):
                    if prey is None or candidate.get("score", 0) < prey.get("score", 0):
                        prey = candidate
            if prey is not None:
                return {"reason": f"{prefix}hunt {mob} for {concrete}",
                        "action": "attack",
                        "args": {"entity_id": prey["id"]}}
            patrol = patrol_decision(world)
            if patrol is not None:
                patrol["reason"] = f"{prefix}need {concrete}; scout for a {mob}"
                return patrol
            return {"reason": f"{prefix}need {concrete}; no {mob} in sight yet",
                    "action": "find_blocks",
                    "args": {"types": list(names), "radius": 32, "limit": 8}}
        names = GATHER_BLOCKS.get(abstract, (concrete,))
        # Stockpile cheap materials past the plan's need: one log in the bag
        # becomes a second trip out of the mine later.
        if abstract in ("log", "cobblestone", "coal", "stone"):
            wanted_total = SURPLUS_TARGETS.get(abstract, 0)
            if tg.count_of(counts, abstract) >= wanted_total:
                continue
        target = pick_candidate(world, names)
        if target:
            decision = gather_decision(world, target)
            if decision:
                decision["reason"] = prefix + decision["reason"]
                return decision
        radius, limit = search_radius(world, names)
        if radius is None:
            wander = wander_decision(world)
            if wander is not None:
                wander["reason"] = prefix + wander["reason"]
                return wander
            radius, limit = SEARCH_RADIUS, 12
        return {"reason": f"{prefix}need {concrete}; search a quieter area",
                "action": "find_blocks",
                "args": {"types": list(names), "radius": radius, "limit": limit}}

    return None


def describe(world):
    """Compact strategy context for prompts and JSONL diagnostics."""
    counts = _counts(world)
    objective = choose_objective(world)
    plan = (objective["plan"] if objective
            else tg.plan_next(counts, completed=completed_stations(world),
                                stations_placed=completed_stations(world)))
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
