"""Choose one furnace operation from an observed window and the current bag."""
import json

from ..task_graph import FURNACE_FUELS, RECIPES


def _last_window(recent, pos):
    for row in reversed(recent):
        action = row.get("action")
        target = (row.get("args") or {}).get("target") or {}
        if action not in {"window/view", "window/act"} or target.get("pos") != pos:
            continue
        if row.get("error"):
            return None
        result = row.get("result")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                return None
        if isinstance(result, dict):
            return result.get("window") if action == "window/act" else result
    return None


def furnace_is_empty(window):
    if not isinstance(window, dict):
        return False
    sections, info = window.get("sections") or {}, window.get("info") or {}
    return (sections.get("input") == [] and sections.get("output") == []
            and info.get("burning") is False)


def smelt(product, pos, counts, recent, *, known_empty=False):
    """Return the next decision, or None when the planner must get materials."""
    inputs = RECIPES[product]["inputs"]
    raw = next(item for item in inputs if item != "coal")
    if known_empty and counts.get(raw, 0) < inputs[raw]:
        return None
    target = {"pos": pos}
    inspect = {"reason": f"inspect the furnace for {product}", "action": "window/view",
               "args": {"target": target}}
    window = _last_window(recent, pos)
    if not window:
        return inspect

    sections = window.get("sections") or {}
    input_slot, fuel_slot = sections.get("input") or [], sections.get("fuel") or []
    burning = bool((window.get("info") or {}).get("burning"))
    matching_input = any(item.get("name") == raw for item in input_slot)
    if any(item.get("name") == product for item in sections.get("output") or []):
        ops = [{"op": "take", "from": "output", "item": product, "count": 1}]
    elif burning and matching_input:
        if recent and recent[-1].get("action") == "window/view":
            return {"reason": f"wait for {product} to smelt", "action": "wait", "args": {"seconds": 1}}
        return inspect
    else:
        needs_fuel = not fuel_slot and not burning
        if (input_slot and not matching_input) or (not matching_input and counts.get(raw, 0) < inputs[raw]):
            return None
        fuel = next((name for name in FURNACE_FUELS if counts.get(name, 0) >= inputs["coal"]), None)
        if needs_fuel and not fuel:
            return None
        ops = []
        if not matching_input:
            ops.append({"op": "put", "item": raw, "count": inputs[raw], "to": "input"})
        if needs_fuel:
            ops.append({"op": "put", "item": fuel, "count": inputs["coal"], "to": "fuel"})
        if not ops:
            return inspect
    return {"reason": f"operate the furnace for {product}", "action": "window/act",
            "args": {"target": target, "ops": ops}}
