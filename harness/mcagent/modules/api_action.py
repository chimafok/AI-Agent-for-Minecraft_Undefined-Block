"""API action module: the single serial executor for state-changing calls.

Wraps member B's DirectExecutor (validation disabled per the decision) and adds
the pre-check / post-check hooks.  Every call goes through the shared action
lock so mine/combat/navigate never overlap on the server.

Extra composite actions:
- ``bunker``: dig three down, step in, cap the hole (挖三填一).
- ``attack`` with a ``then`` payload: run an attack, then the follow-up control.
"""
from __future__ import annotations

import time

from ..direct_executor import DirectExecutor
from ..api import MinecraftError, TransportError


class ActionRunner:
    def __init__(self, api, *, sleep=time.sleep, clock=time.monotonic):
        self.api = api
        self.sleep = sleep
        self.clock = clock
        self._executor = DirectExecutor(api, sleep=sleep, clock=clock)
        self.last_result = None
        self.last_error = None

    # ---- public ----------------------------------------------------------

    def _tool_ok(self, args) -> dict | None:
        """Make sure the right pickaxe is in hand before a dig.

        Bare hands on stone produce no drop at all, so this checks the bag for
        a good-enough pickaxe and equips the best one first; when the bag has
        none the dig is refused with wrong_tool so the planner crafts one.
        """
        if args.get("force"):
            return None
        pos = args.get("pos")
        if not pos:
            return None
        try:
            inv = self.api.observe("inventory") or {}
            counts = inv.get("counts") or {}
            block = self.api.observe("get_block", {"pos": pos})
        except Exception:
            return None
        name = str((block or {}).get("name") or "")
        if not name:
            return None
        from . import resource
        need = resource.required_tool(name)
        if need is None:
            return None
        if not resource.can_mine(name, counts):
            return {"status": "failed", "error": {"code": "wrong_tool",
                    "message": f"digging {name} needs {need}", "needed": need}}
        held = str((inv.get("held") or {}).get("name") or "")
        if held == need or held in ("iron_pickaxe", "diamond_pickaxe",
                                    "netherite_pickaxe"):
            return None
        try:
            self.api.act("equip", {"item": need})
        except Exception:
            return None
        return None

    def execute(self, action: str, args: dict) -> dict:
        """Run one action and return {status, result, error}."""
        if action == "dig":
            refusal = self._tool_ok(args)
            if refusal is not None:
                return refusal
        if action == "bunker":
            return self._bunker(args)
        if action == "attack" and isinstance(args.get("then"), dict):
            first = self._call("attack", {k: v for k, v in args.items()
                                          if k != "then"})
            then = args["then"]
            for follow_action, follow_args in then.items():
                self._call(follow_action, follow_args)
            return first
        return self._call(action, args)

    def _call(self, action: str, args: dict) -> dict:
        outcome = self._executor.execute({"action": action, "args": args},
                                         {}, deadline=None)
        self.last_result = outcome.get("result")
        self.last_error = outcome.get("error")
        return outcome

    # ---- composite: bunker ----------------------------------------------

    def _bunker(self, args: dict) -> dict:
        """Dig a 1x1 shaft three deep, drop in, cap the ceiling.

        Safety order: look at the three cells first; refuse if any is a liquid
        or open air (a drop into lava is how a run ends), then dig them from
        the top down and place the cap block.
        """
        pos = args.get("pos")
        depth = int(args.get("depth") or 3)
        if not isinstance(pos, list) or len(pos) != 3:
            return _failed("invalid_decision", "bunker needs a position")
        cells = [[int(pos[0]), int(pos[1]) - d, int(pos[2])]
                 for d in range(1, depth + 1)]
        for cell in cells:
            block = self._safe_probe(cell)
            name = str(block.get("name") or "unknown")
            if name in ("lava", "water", "flowing_lava", "flowing_water"):
                return _failed("hazard_below", f"{name} under the bot at {cell}")
            if name in ("air", "cave_air"):
                return _failed("open_shaft", f"open air at {cell}")
        dug = 0
        for cell in cells:
            outcome = self._call("dig", {"pos": cell, "collect": True})
            if outcome.get("status") != "success":
                return outcome
            dug += 1
        # Step into the hole, then seal the ceiling.
        self._call("move_to", {"pos": cells[-1], "range": 0})
        cap = self._cap_block()
        if cap is not None:
            self._call("place", {"item": cap,
                                 "pos": [cells[0][0], cells[0][1] + 1, cells[0][2]]})
        return {"status": "success", "result": {"bunkered": dug, "cap": cap},
                "error": None}

    def _safe_probe(self, cell) -> dict:
        try:
            return self.api.observe("get_block", {"pos": cell}) or {}
        except (MinecraftError, TransportError, ValueError):
            return {"name": "unknown"}

    def _cap_block(self) -> str | None:
        try:
            counts = (self.api.observe("inventory", None) or {}).get("counts") or {}
        except (MinecraftError, TransportError, ValueError):
            return None
        for name in ("dirt", "cobblestone", "cobbled_deepslate", "stone",
                     "andesite", "gravel", "sand", "netherrack"):
            if counts.get(name, 0) > 0:
                return name
        return None


def _failed(code: str, message: str) -> dict:
    return {"status": "failed", "result": None,
            "error": {"code": code, "message": message}}
