"""Offline simulation: drive the strategy against a fake world and look for loops.

No network, no server.  The goal is to catch the failure mode we kept hitting
live: the same decision returned forever because nothing in the world changed.
Each scenario feeds the strategy a state, applies a *plausible* outcome, and
flags any decision repeated more than a few times in a row.
"""
from __future__ import annotations

import json
import math
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcagent import quick_actions, strategy, task_graph as tg

LOGS = tuple(w + "_log" for w in tg.WOOD_PREFIXES)


def make_world(counts=None, blocks=None, entities=None, pos=(0, 64, 0)):
    return {
        "status": {"pos": list(pos), "health": 20, "food": 20,
                   "alive": True, "ready": True, "busy": None},
        "inventory": {"counts": dict(counts or {}), "items": [], "empty_slots": 30},
        "candidates": [],
        "blocks": list(blocks or []),
        "entities": list(entities or []),
        "advancements": ["minecraft:story/root"],
        "events": {"events": [], "last_seq": 0},
        "recent": [],
    }


def note(world, action, args, result=None, error=None):
    world["recent"].append({"action": action, "args": args,
                            "result": json.dumps(result) if result is not None else None,
                            "error": error})
    world["recent"] = world["recent"][-24:]


def refresh_distances(world):
    """Recompute entity distances after the bot moved."""
    home = world["status"]["pos"]
    for entity in world.get("entities") or []:
        pos = entity.get("pos")
        if isinstance(pos, list) and len(pos) == 3:
            entity["dist"] = round(math.dist(home, pos), 2)


def apply(world, decision, *, rng, stuck=False):
    """Apply a plausible outcome for the decision and return the new world."""
    action = decision.get("action")
    args = decision.get("args") or {}
    counts = world["inventory"]["counts"]

    if action == "find_blocks":
        types = args.get("types") or []
        if stuck:
            result = {"total": 0, "blocks": []}
            world["blocks"] = []
        else:
            found = [{"name": names[0], "pos": [4, 64, 0]}
                     for names in [(t,) for t in types[:1]]]
            if found:
                found[0]["pos"] = [rng.randint(-8, 8), 64, rng.randint(-8, 8)]
            result = {"total": len(found), "blocks": found}
            # Merge rather than replace: previously placed stations must stay
            # observed, exactly like the real ledgers.
            seen = {(b.get("name"), tuple(b.get("pos") or []))
                    for b in world["blocks"]}
            for block in found:
                key = (block["name"], tuple(block["pos"]))
                if key not in seen:
                    world["blocks"].append({"name": block["name"],
                                            "pos": block["pos"]})
                    seen.add(key)
        note(world, action, args, result=result)
        return world

    if action == "move_to":
        if stuck:
            note(world, action, args, result={"pos": world["status"]["pos"]})
        else:
            target = args.get("pos")
            if target is None:
                home = world["status"]["pos"]
                target = [args.get("x", home[0]), args.get("y", home[1]),
                          args.get("z", home[2])]
            world["status"]["pos"] = [float(v) for v in target]
            note(world, action, args, result={"pos": world["status"]["pos"]})
        return world

    if action == "dig":
        pos = args.get("pos") or [0, 63, 0]
        block = next((b for b in world["blocks"] if b.get("pos") == list(pos)), None)
        if block is None and not stuck:
            # The strategy computed the cell; the planner would prove it live.
            block = {"name": "stone", "pos": list(pos)}
        if block is None:
            note(world, action, args, error={"code": "nothing_to_dig"})
            return world
        name = block["name"]
        world["blocks"] = [b for b in world["blocks"] if b.get("pos") != list(pos)]
        gain = {"stone": "cobblestone", "grass_block": "dirt",
                "dirt": "dirt", "birch_log": "birch_log",
                "oak_log": "oak_log", "iron_ore": "raw_iron",
                "deepslate_iron_ore": "raw_iron", "coal_ore": "coal",
                "deepslate_coal_ore": "coal",
                "gold_ore": "raw_gold"}.get(name, name)
        # Digging the cell underfoot makes the bot fall into it.
        home = [math.floor(v) for v in world["status"]["pos"]]
        if [math.floor(v) for v in pos] == [home[0], home[1] - 1, home[2]]:
            world["status"]["pos"] = [home[0] + 0.5, home[1] - 1, home[2] + 0.5]
        if not stuck:
            counts[gain] = counts.get(gain, 0) + 1
            note(world, action, args, result={"dug": name, "gained": {gain: 1}})
        else:
            note(world, action, args, result={"dug": name, "gained": {}})
        return world

    if action == "craft":
        item = args.get("item") or "oak_planks"
        if stuck:
            note(world, action, args, error={"code": "missing_ingredients"})
            return world
        # Give the craft a plausible cost so the bag actually evolves.
        if item.endswith("_planks"):
            counts["birch_log"] = max(0, counts.get("birch_log", 0) - 1)
            counts[item] = counts.get(item, 0) + 4
        elif item == "stick":
            counts["oak_planks"] = max(0, counts.get("oak_planks", 0) - 2)
            counts["stick"] = counts.get("stick", 0) + 4
        elif item == "crafting_table":
            counts["oak_planks"] = max(0, counts.get("oak_planks", 0) - 4)
            counts[item] = counts.get(item, 0) + 1
        elif item in ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe"):
            counts[item] = counts.get(item, 0) + 1
        else:
            counts[item] = counts.get(item, 0) + 1
        note(world, action, args, result={"crafted": item, "gained": 1})
        return world

    if action == "place":
        item = args.get("item") or "crafting_table"
        counts[item] = max(0, counts.get(item, 0) - 1)
        if not stuck:
            # Place it right next to the bot, the way the server does.
            home = [math.floor(v) for v in world["status"]["pos"]]
            world["blocks"].append({"name": item,
                                    "pos": [home[0] + 1, home[1], home[2]]})
        note(world, action, args, result={"placed": item},
             error=None if not stuck else {"code": "no_support"})
        return world

    if action == "window/act":
        ops = args.get("ops") or []
        inputs = [(op.get("item"), op.get("count", 1))
                  for op in ops if op.get("op") == "put"]
        produced = False
        for item, count in inputs:
            if counts.get(item, 0) >= count:
                counts[item] -= count
                produced = True
        if produced and not stuck:
            out = next((op.get("item") for op in ops if op.get("op") == "take"), None)
            if out is None and inputs:
                out = {"raw_iron": "iron_ingot",
                       "raw_gold": "gold_ingot"}.get(inputs[0][0])
            if out:
                counts[out] = counts.get(out, 0) + 1
            note(world, action, args, result={"window": "furnace"})
        elif produced:
            note(world, action, args, error={"code": "window_failed"})
        else:
            note(world, action, args, error={"code": "missing_ingredients"})
        return world

    if action == "wait":
        note(world, action, args)
        return world

    if action == "attack":
        note(world, action, args, result={"hit": True})
        return world

    if action == "use_item":
        note(world, action, args, result={"used": args.get("item")})
        return world

    note(world, action, args)
    refresh_distances(world)
    return world


def _cycle(trail, min_period=2, max_period=10, repeats=3):
    """Return the period of a repeating tail, or None.

    A real loop is any tail that is the same block of decisions repeated; the
    window is derived from the period, so a period of 5 is detected just as
    well as a period of 4.
    """
    for period in range(min_period, max_period + 1):
        span = period * repeats
        if len(trail) < span:
            continue
        tail = trail[-span:]
        blocks = [tail[i:i + period] for i in range(0, span, period)]
        if all(block == blocks[0] for block in blocks):
            return period
    return None


def run(name, world, *, steps=60, stuck=False, seed=0, verbose=False):
    rng = random.Random(seed)
    trail = []
    repeated = 0
    last_key = None
    for step in range(steps):
        decision = strategy.decide(world, goal_item=world.pop("_goal_item", None))
        if decision is None:
            return name, "abstain", trail, None
        key = json.dumps({"a": decision.get("action"), "args": decision.get("args")},
                         sort_keys=True, ensure_ascii=False)
        trail.append(key)
        repeated = repeated + 1 if key == last_key else 1
        last_key = key
        if repeated >= 6:
            return name, "LOOP", trail, decision
        # Periodic loops (dig/wait/dig/wait, find/wander/find/wander) never
        # repeat the same decision consecutively, so also look for a cycle.
        cycle = _cycle(trail)
        if cycle:
            return name, f"LOOP(cycle={cycle})", trail, decision
        apply(world, decision, rng=rng, stuck=stuck)
        refresh_distances(world)
        if verbose:
            print(f"  {step:03d} {decision.get('action')} {str(decision.get('args'))[:90]}")
    return name, "ok", trail, None


def main():
    scenarios = []

    # 1) empty bag, nothing anywhere -> wander chain
    scenarios.append(("empty/nothing", make_world(), dict(stuck=False, seed=1)))

    # 2) empty bag but a tree nearby
    scenarios.append(("empty/tree", make_world(blocks=[{"name": "birch_log", "pos": [3, 64, 1]}]),
                      dict(seed=2)))

    # 3) planks + table already placed -> craft pickaxe
    scenarios.append(("planks+table",
                      make_world({"oak_planks": 4, "stick": 4},
                                 blocks=[{"name": "crafting_table", "pos": [1, 64, 0]}]),
                      dict(seed=3)))

    # 4) everything stuck: moves do not move, digs miss
    scenarios.append(("all-stuck", make_world(), dict(stuck=True, seed=4)))

    # 5) goal pinned, nothing found -> wander loop check
    w5 = make_world()
    w5["_goal_item"] = "iron_ingot"
    scenarios.append(("goal/nothing", w5, dict(seed=5)))

    # 6) have an iron pickaxe already -> should not restart the chain
    scenarios.append(("has-iron-pick",
                      make_world({"iron_pickaxe": 1, "stone_pickaxe": 1, "oak_planks": 4},
                                 blocks=[{"name": "crafting_table", "pos": [1, 64, 0]}]),
                      dict(seed=6)))

    # 7) the only tree has a creeper sitting next to it
    w7 = make_world(
        blocks=[{"name": "birch_log", "pos": [6, 64, 0]}],
        entities=[{"id": 7, "type": "hostile", "name": "creeper",
                   "pos": [7, 64, 0], "dist": 5.0}],
    )
    scenarios.append(("tree+guard", w7, dict(seed=7)))

    # 8) one guarded tree, one safe tree further away -> take the safe one
    w8 = make_world(
        blocks=[{"name": "birch_log", "pos": [6, 64, 0]},
                {"name": "oak_log", "pos": [20, 64, 4]}],
        entities=[{"id": 8, "type": "hostile", "name": "creeper",
                   "pos": [7, 64, 0], "dist": 5.0}],
    )
    scenarios.append(("tree+safe-tree", w8, dict(seed=8)))

    # 9) trapped: two identical failed moves
    w7 = make_world()
    note(w7, "move_to", {"pos": [9, 64, 0]}, result={"pos": [0, 64, 0]})
    note(w7, "move_to", {"pos": [9, 64, 0]}, result={"pos": [0, 64, 0]})
    scenarios.append(("trapped", w7, dict(seed=7)))

    failures = 0
    for name, world, opts in scenarios:
        result, status, trail, decision = run(name, world, **opts)
        mark = "OK " if status in ("ok", "abstain") else "!! "
        print(f"{mark}{name:20s} -> {status}")
        if status == "LOOP":
            failures += 1
            print("    repeated:", decision)
            print("    last decisions:", [json.loads(t)["a"] for t in trail[-8:]])
    print()
    print(f"{failures} loop(s) detected" if failures else "no loops detected")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
