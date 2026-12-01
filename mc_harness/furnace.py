import time

from .actions import Action

FURNACE_VIEW_SECONDS = 3
FURNACE_COOK_SECONDS = 10


def remember_view(views, point, receipt):
    if not isinstance(receipt, dict) or not isinstance(receipt.get("sections"), dict):
        return False
    views[point] = time.monotonic(), receipt
    return True


def view_is_current(view):
    return bool(view) and time.monotonic() - view[0] <= FURNACE_VIEW_SECONDS


def view_sections(view):
    return (view[1].get("sections") or {}) if view else {}


def view_action(point, summary):
    return Action("window/view", {"target": {"pos": list(point)}}, summary, "window", evidence=point)


def take_action(point, slot, item, summary, *, purpose=""):
    args = {"target": {"pos": list(point)}, "ops": [{"op": "take", "from": slot}]}
    return Action("window/act", args, summary, "gain", item, evidence=point, purpose=purpose)
