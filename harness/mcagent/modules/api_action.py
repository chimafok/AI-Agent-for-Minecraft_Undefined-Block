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
from . import probe


class ActionRunner:
    def __init__(self, api, *, sleep=time.sleep, clock=time.monotonic):
        self.api = api
        # shared environment model (re-synced by the engine every tick); a
        # module must never silently skip work just because env is missing.
        self.env = getattr(api, "env", None)
        self.sleep = sleep
        self.clock = clock
        self._executor = DirectExecutor(api, sleep=sleep, clock=clock)
        self.last_result = None
        self.last_error = None

    # ---- public ----------------------------------------------------------

    def _live_counts(self) -> dict:
        """Item counts straight from the server.

        The API returns ``inventory.counts`` as null on this build, so every
        caller that read counts alone saw an empty bag (this is what made the
        agent think it had no pickaxe while carrying two).
        """
        try:
            inv = self.api.observe("inventory", None) or {}
        except (MinecraftError, TransportError, ValueError):
            return {}
        counts = inv.get("counts") or {}
        if counts:
            return dict(counts)
        rebuilt = {}
        for item in inv.get("items") or []:
            if isinstance(item, dict) and item.get("name"):
                key = str(item["name"])
                rebuilt[key] = rebuilt.get(key, 0) + int(item.get("count") or 0)
        return rebuilt

    # Blocks whose dig is supposed to yield an item; a successful dig with an
    # empty gained map means the drop was lost or never happened.
    _VALUABLE_BLOCKS = (
        "stone", "cobblestone", "deepslate", "cobbled_deepslate",
        "iron_ore", "deepslate_iron_ore", "diamond_ore", "deepslate_diamond_ore",
        "coal_ore", "deepslate_coal_ore", "gold_ore", "deepslate_gold_ore",
        "copper_ore", "deepslate_copper_ore", "redstone_ore",
        "deepslate_redstone_ore", "lapis_ore", "deepslate_lapis_ore",
        "oak_log", "birch_log", "spruce_log", "jungle_log", "acacia_log",
        "dark_oak_log", "mangrove_log", "cherry_log", "pale_oak_log",
    )

    # ---- contract --------------------------------------------------------

    _PROGRESS_KEYS = ("dug", "reached", "stuck", "done", "placed")

    def _ensure_envelope(self, action: str, out) -> dict:
        """Force {status, result, error} and treat no-progress as failure."""
        if not isinstance(out, dict):
            return _failed("no_result", f"{action} produced no result")
        if "status" in out:
            if out.get("status") not in ("success", "failed"):
                return _failed("bad_status",
                               f"{action} returned status={out.get('status')!r}")
            if out.get("status") == "failed" and not isinstance(
                    out.get("error"), dict):
                return _failed("bad_error", f"{action} failed without an error")
            if out.get("status") == "success":
                result = out.get("result")
                if isinstance(result, dict):
                    # Review #2: "progress" (something changed) and "done"
                    # (the subtask finished) are different facts.  A dig that
                    # removed a block is progress until we picked the drop up;
                    # a tunnel that moved two blocks has not reached the end.
                    result.setdefault("progress", True)
                    if "done" not in result:
                        result["done"] = bool(
                            result.get("gained") or result.get("reached")
                            or action not in ("dig", "tunnel", "descend"))
            return out
        # bare payload from a composite: progress decides success
        dug = out.get("dug")
        reached = out.get("reached")
        if out.get("stuck") or (dug == 0 and reached is False):
            return _failed("no_progress", f"{action} made no progress: {out}")
        result = dict(out)
        result.setdefault("progress", True)
        result.setdefault("done", bool(reached) if reached is not None else True)
        return {"status": "success", "result": result, "error": None}

    def _post_check(self, action: str, args: dict, out: dict) -> dict:
        """Verify that a "successful" action actually changed something.

        The server can answer ok while nothing happened (a dig on a block that
        vanished, a craft whose output never entered the bag).  Reporting that
        as success hid real failures from the failure handler.
        """
        # Composite actions (tunnel/descend/bunker) return a bare payload
        # ("{dug: 2}"), not the {status,result,error} envelope.  Wrap it here
        # so every caller sees one contract - the missing status was what
        # showed up as "status: null" and made failures mysterious.
        if not isinstance(out, dict):
            return _failed("no_result", "action produced no result")
        if "status" not in out:
            # Composite payload: it is only a success if it made progress.
            # "dug: 0 / reached: false" used to come back as success and the
            # planner kept issuing the same empty action (85 descend steps
            # without moving Y).
            if isinstance(out, dict):
                dug = out.get("dug")
                reached = out.get("reached")
                stuck = out.get("stuck")
                if stuck or (dug == 0 and reached is False):
                    return _failed("no_progress",
                                   f"action made no progress: {out}")
            return {"status": "success", "result": out, "error": None}
        if out.get("status") != "success":
            return out
        result = out.get("result") or {}
        if action == "dig":
            dug = str(result.get("dug") or "")
            gained = result.get("gained") or {}
            warning = str(result.get("warning") or "")
            if warning:
                # The server tells us the tool is about to break.  Surface it
                # as a soft signal so the tool chain can prepare a replacement.
                self.last_warning = warning
            if dug in self._VALUABLE_BLOCKS and not gained:
                # Not necessarily a failure: the drop lands on the ground and
                # the engine walks onto it right after this call.  Keep the
                # signal for the log but do not blacklist a good block.
                self.last_warning = f"no_drop:{dug} (will walk onto it)"
        if action == "craft":
            if int(result.get("gained") or 0) <= 0:
                return _failed("craft_no_result",
                               f"crafted {result.get('crafted')} but gained 0")
        if action == "craft_manual":
            # Walk to the remembered table when it is far away; the craft call
            # itself needs the bot next to it (this helper was dead code).
            self._ensure_table_reach()
            done = result.get("done") or []
            took = [step for step in done
                    if isinstance(step, dict) and step.get("took")]
            if not took:
                return _failed("craft_no_result",
                               "manual craft took nothing from the output")
        if action == "place":
            if not result.get("placed"):
                return _failed("place_no_result", "place reported nothing placed")
        if action == "smelt":
            window = (result.get("window") or {})
            sections = window.get("sections") or {}
            output = sections.get("output") or []
            if not output:
                return _failed("smelt_no_result",
                               "furnace output is still empty")
        return out

    def _precheck(self, action: str, args: dict) -> dict | None:
        """Universal pre-flight: validate the parameters of ANY action.

        This is the 3.10 module from the design, not a dig-only guard.  Every
        action is checked against the live world before a request is sent, so
        the loop never burns a step on something that cannot possibly work
        (digging air, placing into a wall, crafting without a table...).
        Returns None when the action may proceed, else a failure dict.
        """
        handlers = {
            "dig": self._check_dig,
            "place": self._check_place,
            "craft": self._check_craft,
            "craft_manual": self._check_craft_manual,
            "smelt": self._check_smelt,
            "eat": self._check_eat,
            "attack": self._check_attack,
            "interact": self._check_interact,
            "equip": self._check_item,
            "use_item": self._check_item,
            "move_to": self._check_move,
            "tunnel": self._check_tunnel,
            "descend": self._check_descend,
        }
        handler = handlers.get(action)
        if handler is None:
            return None
        try:
            return handler(args)
        except (MinecraftError, TransportError, ValueError):
            return None          # a broken check must never block the action

    # ---- per-action checks -------------------------------------------------

    def _check_dig(self, args: dict) -> dict | None:
        pos = args.get("pos")
        if not isinstance(pos, list) or len(pos) != 3:
            return _failed("bad_args", "dig needs a position")
        block = self._safe_probe(pos)
        name = str(block.get("name") or "")
        if not name or name == "unknown":
            # The cell could not be read (chunk still loading / probe failed).
            # Proceeding used to burn a dig on nothing; retarget instead.
            return _failed("probe_unknown", f"cannot read the block at {pos}")
        if name in ("air", "cave_air", "void_air"):
            return _failed("nothing_to_dig", f"air at {pos}")
        if name in self._LIQUIDS:
            return _failed("bad_target", f"{name} is a liquid")
        counts = self._live_counts()
        from . import resource
        need = resource.required_tool(name)
        if need and not resource.can_mine(name, counts):
            return _failed("wrong_tool", f"digging {name} needs {need}",
                           {"needed": need})
        lava = None
        try:
            lava = probe.lava_nearby(self.api, radius=5)
        except (MinecraftError, TransportError, ValueError):
            lava = None
        if lava and (lava.get("dist") or 99) <= 3:
            return _failed("lava_nearby",
                           f"lava {lava.get('dist')} blocks away")

        # Floor safety: digging through into liquid is how a run ends.  Check
        # the cells under the target first; for a dig right under our feet the
        # whole fall path matters, not just the next cell.
        try:
            status = self.api.observe("status", None) or {}
            feet = status.get("pos")
            under_target = probe.floor_check(self.api, pos, depth=3)
        except (MinecraftError, TransportError, ValueError):
            under_target = {"safe": True, "hazard": None}
            feet = None
        hazard = under_target.get("hazard")
        if hazard in self._LIQUIDS:
            return _failed("unsafe_floor",
                           f"digging {pos} opens into {hazard}")
        # Void guard: nobody survives a fall through thin skyblock islands.
        # If the target is under our feet and the next 6 cells are all air,
        # the dig would drop us out of the world.
        try:
            fell = []
            for dy in range(1, 7):
                cell = [int(pos[0]), int(pos[1]) - dy, int(pos[2])]
                name_d = str((self._safe_probe(cell)).get("name") or "")
                fell.append(name_d)
            under_us = (
                isinstance((self.api.observe("status", None) or {}).get("pos"),
                           list)
                and int(pos[1]) == int(round(
                    (self.api.observe("status", None) or {}).get("pos")[1]))
                - 1)
            if under_us and all(n in ("air", "cave_air", "void_air")
                                for n in fell):
                return _failed("void_below",
                               f"digging {pos} drops us into the void")
        except (MinecraftError, TransportError, ValueError):
            pass
        if isinstance(feet, list) and len(feet) == 3:
            at_feet = (int(pos[0]) == int(round(feet[0]))
                       and int(pos[2]) == int(round(feet[2]))
                       and int(pos[1]) == int(round(feet[1])) - 1)
            if at_feet:
                fall = probe.floor_check(self.api, pos, depth=4)
                fall_hazard = fall.get("hazard")
                if fall_hazard in self._LIQUIDS:
                    return _failed("unsafe_floor",
                                   f"digging under the feet drops into "
                                   f"{fall_hazard}")
                if fall_hazard == "air":
                    # Count how far the drop goes before something solid.
                    drop = 0
                    for entry in fall.get("below") or []:
                        name = str(entry.get("name") or "")
                        if name in ("air", "cave_air", "void_air"):
                            drop += 1
                        else:
                            break
                    if drop >= 3:
                        return _failed("unsafe_floor",
                                       f"digging under the feet is a {drop}-block "
                                       f"fall")
        return None

    def _check_place(self, args: dict) -> dict | None:
        # Minecraft placement rule: one face touching a solid block (any of the
        # six neighbours, not just the floor).
        pos = (args or {}).get("pos")
        if isinstance(pos, list) and len(pos) == 3:
            from . import resource as _res

            def _probe(cell):
                try:
                    return str((self._safe_probe(cell) or {}).get("name") or "")
                except (MinecraftError, TransportError, ValueError):
                    return ""

            if not _res.has_placement_support(_probe, pos):
                return _failed("no_support", f"no solid neighbour for {pos}")
        return self._check_place_basic(args)

    def _check_place_basic(self, args: dict) -> dict | None:
        item = args.get("item")
        if not item:
            return _failed("bad_args", "place needs an item")
        counts = self._live_counts()
        if int(counts.get(str(item), 0) or 0) <= 0:
            return _failed("missing_ingredients", f"no {item} to place")
        pos = args.get("pos")
        if pos is not None:
            if not isinstance(pos, list) or len(pos) != 3:
                return _failed("bad_args", "place position must be [x, y, z]")
            here = self._safe_probe(pos)
            here_name = str(here.get("name") or "")
            if here_name and here_name not in ("air", "cave_air", "void_air",
                                               "short_grass", "grass", "fern"):
                return _failed("occupied", f"{here_name} already at {pos}")
            below = self._safe_probe([pos[0], pos[1] - 1, pos[2]])
            below_name = str(below.get("name") or "")
            if below_name in ("air", "cave_air", "void_air", "unknown", ""):
                return _failed("no_support", f"nothing under {pos}")
        return None

    def _ensure_table_reach(self) -> None:
        """Walk to a far crafting table before crafting on it."""
        try:
            found = self.api.observe("find_blocks",
                                     {"types": ["crafting_table"],
                                      "radius": 32, "limit": 1}) or {}
            blocks = found.get("blocks") or []
            if not blocks or not blocks[0].get("pos"):
                return
            pos = blocks[0]["pos"]
            dist = blocks[0].get("dist")
            if isinstance(dist, (int, float)) and dist > 4:
                self._call("move_to", {"pos": pos, "range": 2})
        except (MinecraftError, TransportError, ValueError):
            return

    def _check_craft(self, args: dict) -> dict | None:
        item = str(args.get("item") or "")
        if not item:
            return _failed("bad_args", "craft needs an item")
        counts = self._live_counts()
        from . import resource
        # 3x3 recipes need to stand at the table.  Walking there is part of the
        # check: if we still cannot reach it, refuse the craft instead of
        # sending a click the server ignores ("no_window").
        if item in ("wooden_pickaxe", "stone_pickaxe", "iron_pickaxe",
                    "furnace", "stone_axe", "wooden_axe", "stone_sword"):
            try:
                found = self.api.observe("find_blocks",
                                         {"types": ["crafting_table"],
                                          "radius": 32, "limit": 1}) or {}
                tables = found.get("blocks") or []
            except (MinecraftError, TransportError, ValueError):
                tables = []
            if tables and tables[0].get("pos"):
                table = tables[0]["pos"]
                dist = tables[0].get("dist")
                if isinstance(dist, (int, float)) and dist > 4:
                    walked = self._call("move_to",
                                        {"pos": table, "range": 2})
                    if walked.get("status") != "success":
                        return _failed("need_move",
                                       f"cannot reach the table at {table}")
                    # re-read the distance after walking
                    try:
                        again = self.api.observe("find_blocks",
                                                 {"types": ["crafting_table"],
                                                  "radius": 32,
                                                  "limit": 1}) or {}
                        left = (again.get("blocks") or [{}])[0].get("dist")
                    except (MinecraftError, TransportError, ValueError):
                        left = None
                    if isinstance(left, (int, float)) and left > 4.5:
                        return _failed("need_move",
                                       f"table still {left:.1f} blocks away")
            else:
                return _failed("need_crafting_table",
                               "no crafting table within 32 blocks")
            counts = self._live_counts()
        need = resource.RECIPES.get(item)
        if need and not resource.affordable(counts, item):
            return _failed("missing_ingredients",
                           f"cannot pay for {item}: {need}; bag="
                           f"{ {k: v for k, v in counts.items() if v} }")
        if item not in ("crafting_table", "stick") and not need:
            pass                 # unknown recipe: let the server decide
        return None

    def _check_craft_manual(self, args: dict) -> dict | None:
        item = str(args.get("item") or "")
        layout = self.MANUAL_GRID.get(item)
        if not layout:
            return _failed("no_recipe", f"no manual grid for {item}")
        counts = self._live_counts()
        for material, slots in layout.items():
            if material == "planks":
                have = sum(int(counts.get(n, 0) or 0) for n in self._PLANKS)
            else:
                have = int(counts.get(material, 0) or 0)
            if have < len(slots):
                return _failed("missing_ingredients",
                               f"need {len(slots)} {material} for {item}")
        table = args.get("table_pos")
        if isinstance(table, list) and len(table) == 3:
            probe = self._safe_probe(table)
            if str(probe.get("name") or "") != "crafting_table":
                return _failed("need_crafting_table",
                               f"no crafting table at {table}")
        return None

    def _check_smelt(self, args: dict) -> dict | None:
        item = str(args.get("item") or "raw_iron")
        counts = self._live_counts()
        if int(counts.get(item, 0) or 0) <= 0:
            return _failed("missing_ingredients", f"no {item} to smelt")
        fuels = getattr(self, "_FUELS", ())
        if not any(int(counts.get(f, 0) or 0) > 0 for f in fuels):
            return _failed("no_fuel", "nothing to burn")
        if int(counts.get("furnace", 0) or 0) <= 0:
            try:
                found = self.api.observe("find_blocks",
                                         {"types": ["furnace"], "radius": 16,
                                          "limit": 1}) or {}
                if not (found.get("blocks") or []):
                    return _failed("no_furnace", "no furnace within reach")
            except (MinecraftError, TransportError, ValueError):
                return None
        return None

    def _check_eat(self, args: dict) -> dict | None:
        counts = self._live_counts()
        item = str((args or {}).get("item") or "")
        if item:
            if int(counts.get(item, 0) or 0) <= 0:
                return _failed("missing_ingredients", f"no {item}")
            return None
        foods = getattr(self, "_FOODS", ())
        if not any(int(counts.get(f, 0) or 0) > 0 for f in foods):
            return _failed("no_food", "no food in the bag")
        return None

    def _check_attack(self, args: dict) -> dict | None:
        target = args.get("entity_id") or args.get("id")
        if not target:
            return _failed("bad_args", "attack needs an entity_id")
        try:
            result = self.api.observe("get_entities", {"radius": 32}) or {}
        except (MinecraftError, TransportError, ValueError):
            return None
        ids = {e.get("id") for e in (result.get("entities") or [])
               if isinstance(e, dict)}
        if target not in ids:
            return _failed("no_target", f"entity {target} is not around")
        return None

    def _check_interact(self, args: dict) -> dict | None:
        pos = args.get("pos")
        entity = args.get("entity_id")
        if entity:
            return self._check_attack({"entity_id": entity})
        if not pos:
            return _failed("bad_args", "interact needs pos or entity_id")
        if not isinstance(pos, list) or len(pos) != 3:
            return _failed("bad_args", "interact position must be [x, y, z]")
        block = self._safe_probe(pos)
        name = str(block.get("name") or "")
        if name in ("air", "cave_air", "void_air"):
            return _failed("nothing_there", f"air at {pos}")
        return None

    def _check_item(self, args: dict) -> dict | None:
        item = args.get("item")
        if not item:
            return _failed("bad_args", "item is required")
        counts = self._live_counts()
        if int(counts.get(str(item), 0) or 0) <= 0:
            return _failed("missing_ingredients", f"no {item} in the bag")
        return None

    def _check_move(self, args: dict) -> dict | None:
        pos = args.get("pos")
        if pos is None:
            target = args.get("target")
            if isinstance(target, dict):
                pos = [target.get(k) for k in ("x", "y", "z")]
        if pos is None:
            return None          # move_to may also accept a block name/entity
        if not isinstance(pos, (list, tuple)) or len(pos) != 3:
            return _failed("bad_args", "move_to position must be [x, y, z]")
        # A tolerance of 2 stalls when the server parks the bot 3-4 blocks shy
        # of the goal; 3 keeps it inside the reach it then needs for a dig.
        if "range" not in args:
            args["range"] = 3
        return None

    def _check_tunnel(self, args: dict) -> dict | None:
        length = args.get("length", 4)
        if not isinstance(length, int) or length < 1:
            return _failed("bad_args", "tunnel length must be a positive int")
        counts = self._live_counts()
        from . import resource
        if not resource.can_mine("stone", counts):
            return _failed("wrong_tool", "tunnelling needs a pickaxe")
        return None

    def _check_descend(self, args: dict) -> dict | None:
        target_y = args.get("target_y", 0)
        if not isinstance(target_y, int):
            return _failed("bad_args", "descend needs an integer target_y")
        counts = self._live_counts()
        from . import resource
        if not resource.can_mine("stone", counts):
            return _failed("wrong_tool", "descending needs a pickaxe")
        return None

    def execute(self, action: str, args: dict) -> dict:
        """Run one action and return {status, result, error}.

        This is the ONLY public exit: every internal branch may return a bare
        payload (descend/tunnel composites do), but the envelope is forced
        here, so a caller can never see {status: None}.  Fixing the contract in
        one place is what keeps this class of bug from coming back branch by
        branch.
        """
        return self._ensure_envelope(action, self._execute_raw(action, args))

    def _execute_raw(self, action: str, args: dict) -> dict:
        refusal = self._precheck(action, args)
        if refusal is not None:
            return refusal
        if action == "move_to":
            out = self._call(action, args)
            if (out.get("status") != "success"
                    and (out.get("error") or {}).get("code") == "stalled"):
                # The pathfinder stalled.  navigation._detour is the module
                # that exists for exactly this: diagnose the obstacle (or just
                # nudge forward when we are within 4 blocks) and try once.
                # It used to be dead code - move_to failures went straight to
                # the failure policy and nothing corrected the path.
                try:
                    from . import navigation
                    status = self.api.observe("status", None) or {}
                    detour = navigation._detour(
                        self.api, status, (args or {}).get("pos"),
                        status.get("yaw") or 0.0)
                    if detour:
                        d_action, d_args = detour
                        self.record = getattr(self, "record", None)
                        self._call(d_action, d_args)
                        out = self._call(action, args)
                        if out.get("status") == "success":
                            self.last_warning = "move_to recovered by detour"
                except (MinecraftError, TransportError, ValueError):
                    pass
            return out
        if action == "dig":
            pos = args.get("pos")
            dist = None
            if isinstance(pos, list) and len(pos) == 3:
                try:
                    status = self.api.observe("status", None) or {}
                    here = status.get("pos")
                except (MinecraftError, TransportError, ValueError):
                    here = None
                if isinstance(here, list) and len(here) == 3:
                    dist = ((pos[0] - here[0]) ** 2
                            + (pos[1] - here[1]) ** 2
                            + (pos[2] - here[2]) ** 2) ** 0.5
            # Target is far below us: the pathfinder cannot climb down a
            # 7-block shaft and stalls.  Dig down to its level first.
            try:
                _here = (self.api.observe("status", None) or {}).get("pos")
            except (MinecraftError, TransportError, ValueError):
                _here = None
            if (isinstance(_here, list) and len(_here) == 3
                    and isinstance(pos, list)
                    and int(pos[1]) <= int(_here[1]) - 3):
                down = self._descend({"target_y": int(pos[1]),
                                      "max_steps": 4})
                if down.get("status") != "success":
                    return down

            if dist is not None and dist > 2:
                # Walk CLOSE before digging (not just within reach): the drop
                # lands where the block was and pickup radius is tiny, so a
                # dig from 4 blocks away is a guaranteed lost cobblestone.
                walked = self._call("move_to", {"pos": pos, "range": 1})
                # The server lets us dig anything within ~4.5 blocks.  Walking
                # closer is nice (drops land near) but the pathfinder very
                # often stalls on this map; failing the whole dig because of a
                # stalled approach is what made "dig" fail 15 times in a row.
                walked_ok = walked.get("status") == "success"
                try:
                    close = self.api.observe("status", None) or {}
                    here2 = close.get("pos")
                except (MinecraftError, TransportError, ValueError):
                    here2 = None
                gap = None
                if isinstance(here2, list) and len(here2) == 3:
                    gap = ((pos[0] - here2[0]) ** 2
                           + (pos[1] - here2[1]) ** 2
                           + (pos[2] - here2[2]) ** 2) ** 0.5
                if not walked_ok:
                    if gap is None or gap > 4.2:
                        return walked          # genuinely out of reach
                    # fall through: dig from where we stand
            out = self._call(action, args)
            # The drop does not teleport into the bag: walking onto the block
            # it came from is what actually collects it.
            if (out.get("status") == "success"
                    and (out.get("result") or {}).get("gained")
                    and args.get("collect") is not False):
                pos = args.get("pos")
                if isinstance(pos, list) and len(pos) == 3:
                    self._call("move_to", {"pos": pos, "range": 0})
            return self._post_check(action, args, out)
        if action == "bunker":
            return self._post_check(action, args, self._bunker(args))
        if action == "smelt":
            return self._post_check(action, args, self._smelt(args))
        if action == "descend":
            return self._post_check(action, args, self._descend(args))
        if action == "eat":
            return self._post_check(action, args, self._eat(args or {}))
        if action == "tunnel":
            # Generic digger: shape comes from args (straight/stair/fishbone);
            # the old fixed 1x2 corridor is just one of its strategies.
            from .tunneling import dig_tunnel
            return self._post_check(action, args,
                                    dig_tunnel(self, args or {}))
        if action == "craft_manual":
            return self._post_check(action, args, self._craft_manual(args))
        if action == "attack" and isinstance(args.get("then"), dict):
            first = self._call("attack", {k: v for k, v in args.items()
                                          if k != "then"})
            then = args["then"]
            for follow_action, follow_args in then.items():
                self._call(follow_action, follow_args)
            return first
        return self._post_check(action, args, self._call(action, args))

    def _call(self, action: str, args: dict) -> dict:
        if action == "move_to":
            # Cap the server pathfinder budget: holding the action lock for its
            # full 8s default is what made turning on the fly feel locked up.
            args = dict(args or {})
            args.setdefault("timeout_ms", 4000)
        outcome = self._executor.execute({"action": action, "args": args},
                                         {}, deadline=None)
        self.last_result = outcome.get("result")
        self.last_error = outcome.get("error")
        return outcome

    def _eat(self, args: dict) -> dict:
        """Eat a food item: equip it and use it.

        ``use_item`` is the server primitive (right-click with the item in
        hand); the engine's success signal is the hunger bar going up, which
        the next status tick reports.
        """
        item = str(args.get("item") or "")
        counts = self._live_counts()
        if item and int(counts.get(item, 0) or 0) <= 0:
            return _failed("missing_ingredients", f"no {item} to eat")
        foods = [name for name in self._FOODS
                 if int(counts.get(name, 0) or 0) > 0]
        if not item:
            if not foods:
                return _failed("no_food", "no food in the bag")
            item = foods[0]
        self._call("equip", {"item": item})
        return self._call("use_item", {"item": item})

    # ---- composite: tunnel ------------------------------------------------

    def _tunnel(self, args: dict) -> dict:
        """Dig a 1x2 corridor forward (真男人挖法, no cave diving).

        Every step probes the next cell and the one above it; a liquid or a
        natural cave stops the run so the bot never opens into a mob den.
        """
        length = max(1, int(args.get("length") or 4))
        dug = 0
        for _ in range(length):
            try:
                status = self.api.observe("status", None) or {}
            except (MinecraftError, TransportError, ValueError):
                return _failed("observe_failed", "cannot read the position")
            here = status.get("pos")
            yaw = status.get("yaw") or 0.0
            if not isinstance(here, list) or len(here) != 3:
                return _failed("no_position", "status has no position")
            import math
            dx = int(round(-math.sin(yaw)))
            dz = int(round(math.cos(yaw)))
            if dx == 0 and dz == 0:
                dz = 1
            x, y, z = (int(v) for v in here)
            for dy in (0, 1):
                cell = [x + dx, y + dy, z + dz]
                block = self._safe_probe(cell)
                name = str(block.get("name") or "unknown")
                if name in self._LIQUIDS:
                    return _failed("hazard_ahead", f"{name} in tunnel at {cell}")
                if name in ("air", "cave_air", "void_air"):
                    # Break into open space is exactly the cave diving we avoid.
                    return _failed("cave_ahead", f"natural cave at {cell}")
            for dy in (1, 0):
                cell = [x + dx, y + dy, z + dz]
                outcome = self._call("dig", {"pos": cell, "collect": True})
                if outcome.get("status") != "success":
                    return outcome
                dug += 1
            # If we just opened into a hole above head height, seal it with a
            # block from the bag: that is where mobs drop in from.
            cap = self._cap_block()
            if cap is not None:
                above = [x + dx, y + 2, z + dz]
                probe_cell = self._safe_probe(above)
                if str(probe_cell.get("name") or "") in (
                        "air", "cave_air", "void_air"):
                    self._call("place", {"item": cap, "pos": above})
            self._call("move_to", {"pos": [x + dx, y, z + dz], "range": 0})
            self.sleep(0.2)
        return {"status": "success", "result": {"tunnel": dug}, "error": None}

    # ---- composite: craft_manual ------------------------------------------

    # Grid layouts in the 3x3 crafting table (slot = row*3 + col).  The server
    # craft endpoint always picks the FIRST recipe among the wood variants
    # (mineflayer recipesFor()[0]), which on this world is cherry, so crafting
    # a table with acacia planks failed forever.  Placing the ingredients by
    # hand through window/act sidesteps that entirely.
    MANUAL_GRID = {
        "crafting_table": {"planks": [0, 1, 3, 4]},
        "stick": {"planks": [0, 3]},
        "wooden_pickaxe": {"planks": [0, 1, 2], "stick": [4, 7]},
        "stone_pickaxe": {"cobblestone": [0, 1, 2], "stick": [4, 7]},
        "iron_pickaxe": {"iron_ingot": [0, 1, 2], "stick": [4, 7]},
        "furnace": {"cobblestone": list(range(9))},
    }
    _PLANKS = ("oak_planks", "birch_planks", "spruce_planks", "jungle_planks",
               "acacia_planks", "dark_oak_planks", "mangrove_planks",
               "cherry_planks", "pale_oak_planks")

    def _craft_manual(self, args: dict) -> dict:
        """Craft inside a real crafting table by placing the grid by hand."""
        item = str(args.get("item") or "")
        layout = self.MANUAL_GRID.get(item)
        if not layout:
            return _failed("no_recipe", f"no manual grid for {item}")
        counts = self._live_counts()
        if not counts:
            return _failed("observe_failed", "cannot read the inventory")

        table = args.get("table_pos")
        if not isinstance(table, list) or len(table) != 3:
            try:
                found = self.api.observe("find_blocks",
                                         {"types": ["crafting_table"],
                                          "radius": 24, "limit": 1}) or {}
                blocks = found.get("blocks") or []
            except (MinecraftError, TransportError, ValueError):
                blocks = []
            if not blocks or not blocks[0].get("pos"):
                return _failed("need_crafting_table",
                               "no crafting table within reach")
            table = blocks[0]["pos"]

        # A previous failed attempt may have left items on the grid (they are
        # then missing from the bag, which looked like a phantom inventory).
        # Sweep the table clean before placing anything.
        cleanup = [{"op": "take", "from": "grid"},
                   {"op": "take", "from": "output"}]
        try:
            self._call("window/act", {"target": {"pos": table},
                                      "ops": cleanup})
        except (MinecraftError, TransportError, ValueError):
            pass

        def concrete(material: str):
            if material == "planks":
                return next((n for n in self._PLANKS if counts.get(n, 0) > 0),
                            None)
            if counts.get(material, 0) > 0:
                return material
            return None

        # Load the grid FIRST; taking from an empty output slot fails the whole
        # act call before a single item is placed.
        ops = []
        for material, slots in layout.items():
            name = concrete(material)
            if name is None or counts.get(name, 0) < len(slots):
                pretty = {k: v for k, v in counts.items() if v}
                return _failed("missing_ingredients",
                               f"need {len(slots)} {material} for {item}; "
                               f"bag={pretty}")
            for slot in slots:
                ops.append({"op": "put", "item": name, "count": 1,
                            "to": "grid", "slot": slot})
        ops.append({"op": "take", "from": "output"})
        out = self._call("window/act", {"target": {"pos": table}, "ops": ops})
        if out.get("status") != "success":
            # Do not leave ingredients on the table: put them back first.
            try:
                self._call("window/act", {"target": {"pos": table},
                                          "ops": cleanup})
            except (MinecraftError, TransportError, ValueError):
                pass
            return out
        result = out.get("result") or {}
        return {"status": "success",
                "result": {"crafted": item, "method": "manual",
                           "done": result.get("done")},
                "error": None}

    # ---- composite: descend -----------------------------------------------

    _LIQUIDS = ("lava", "water", "flowing_lava", "flowing_water")

    def _descend(self, args: dict) -> dict:
        out = self._descend_inner(args)
        if not isinstance(out, dict):
            return _failed("descend_no_result", "descend produced no result")
        return out

    def _descend_inner(self, args: dict) -> dict:
        if (args or {}).get("drop"):
            # "jump" method: digging down has stalled, so fall to the land
            # below.  Water is a safe landing (no fall damage); lava never is.
            try:
                here = (self.api.observe("status", None) or {}).get("pos")
            except (MinecraftError, TransportError, ValueError):
                here = None
            if not (isinstance(here, list) and len(here) == 3):
                return _failed("no_position", "cannot read the position")
            from . import probe
            try:
                floor = probe.floor_check(self.api, here, depth=64)
            except (MinecraftError, TransportError, ValueError):
                return _failed("probe_unknown", "cannot probe below")
            if floor.get("hazard") in ("lava", "flowing_lava"):
                return _failed("hazard_below",
                               f"cannot drop: {floor.get('hazard')} below")
            depth = 0
            for entry in (floor.get("below") or []):
                if str(entry.get("name") or "") in ("air", "cave_air",
                                                    "void_air"):
                    depth += 1
                else:
                    break
            if depth < 3:
                return _failed("no_progress",
                               f"nothing to drop through (air depth {depth})")
            self._call("control", {"forward": True, "jump": True,
                                   "ms": 700, "wait": True})
            try:
                after = (self.api.observe("status", None) or {}).get("pos")
            except (MinecraftError, TransportError, ValueError):
                after = None
            if not (isinstance(after, list) and after[1] < here[1] - 1):
                return _failed("no_progress",
                               f"drop did not move us (y={here[1]})")
            return {"status": "success",
                    "result": {"dropped": True, "from": here, "to": after},
                    "error": None}
        # Unified path: descend is just "dig toward a lower Y at our own
        # column".  dig_toward handles the vertical/horizontal choice, cave
        # and liquid stops.
        target_y = args.get("target_y")
        if isinstance(target_y, int):
            try:
                here = (self.api.observe("status", None) or {}).get("pos")
            except (MinecraftError, TransportError, ValueError):
                here = None
            if isinstance(here, list) and len(here) == 3:
                from .tunneling import dig_toward
                return dig_toward(self,
                                  [int(here[0]), int(target_y),
                                   int(here[2])])
        return self._descend_legacy(args)

    def _descend_legacy(self, args: dict) -> dict:
        """Dig a shaft straight down, one probe-checked cell per step.

        The ore layer is 50+ blocks below the surface, but digging blindly is
        how a run ends in lava: every step first looks at the three cells under
        the bot and refuses as soon as one is liquid.
        """
        target_y = int(args.get("target_y") or 0)
        max_steps = max(1, int(args.get("max_steps") or 8))
        dug = 0
        for _ in range(max_steps):
            try:
                status = self.api.observe("status", None) or {}
            except (MinecraftError, TransportError, ValueError):
                return _failed("observe_failed", "cannot read the position")
            here = status.get("pos")
            if not isinstance(here, list) or len(here) != 3:
                return _failed("no_position", "status has no position")
            x, y, z = (int(v) for v in here)
            if y <= target_y:
                break
            # Confirm the cell under the feet is diggable before digging: an air
            # gap (standing on a ledge) is what produced nothing_to_dig loops.
            under = self._safe_probe([x, y - 1, z])
            under_name = str(under.get("name") or "")
            if under_name in ("air", "cave_air", "void_air", "unknown", ""):
                side = None
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    probe_cell = self._safe_probe([x + dx, y, z + dz])
                    if str(probe_cell.get("name") or "") in (
                            "air", "cave_air", "void_air"):
                        continue
                    side = [x + dx, y, z + dz]
                    break
                if side is None:
                    return _failed("blocked", "no ground to dig under the feet")
                stepped = self._call("move_to", {"pos": side, "range": 0})
                if stepped.get("status") != "success":
                    return stepped
                continue
            for depth in range(1, 4):
                cell = [x, y - depth, z]
                block = self._safe_probe(cell)
                name = str(block.get("name") or "unknown")
                if name in self._LIQUIDS:
                    return _failed("hazard_below",
                                   f"{name} {depth} below at {cell}")
            outcome = self._call("dig", {"pos": [x, y - 1, z], "collect": True})
            if outcome.get("status") != "success":
                return outcome
            dug += 1
            self.sleep(0.25)
        return {"status": "success", "result": {"dug_down": dug}, "error": None}

    # ---- composite: smelt -------------------------------------------------

    # Food items, best first: eat cooked before raw.
    _FOODS = ("cooked_beef", "cooked_porkchop", "cooked_chicken",
              "cooked_mutton", "cooked_salmon", "cooked_cod", "bread",
              "baked_potato", "apple", "golden_apple", "carrot", "potato",
              "beef", "porkchop", "chicken", "mutton", "salmon", "cod",
              "melon_slice", "sweet_berries")
    _FUELS = ("coal", "charcoal", "oak_planks", "birch_planks",
              "spruce_planks", "jungle_planks", "acacia_planks",
              "dark_oak_planks", "oak_log", "birch_log", "spruce_log",
              "jungle_log", "acacia_log", "dark_oak_log", "stick")

    def _smelt(self, args: dict) -> dict:
        """Furnace round trip: place, load, wait, take.

        The API has no smelt action, only window ops; without this composite the
        iron_ingot route step produced an action nobody implemented, so the
        agent retried it forever.  One call smelts ``count`` items.
        """
        item = str(args.get("item") or "raw_iron")
        count = max(1, int(args.get("count") or 1))
        try:
            inv = self.api.observe("inventory", None) or {}
        except (MinecraftError, TransportError, ValueError):
            return _failed("observe_failed", "cannot read the inventory")
        counts = inv.get("counts") or {}
        if counts.get(item, 0) <= 0:
            return _failed("missing_ingredients", f"no {item} to smelt")
        count = min(count, int(counts.get(item, 0)))
        fuel = next((f for f in self._FUELS if counts.get(f, 0) > 0), None)
        if fuel is None:
            return _failed("no_fuel", "nothing to burn in the furnace")

        # Locate a nearby furnace, or place one from the bag.
        target = None
        try:
            found = self.api.observe("find_blocks",
                                     {"types": ["furnace"], "radius": 16,
                                      "limit": 1}) or {}
            blocks = found.get("blocks") or []
            if blocks and blocks[0].get("pos"):
                target = {"pos": blocks[0]["pos"]}
        except (MinecraftError, TransportError, ValueError):
            blocks = []
        if target is None:
            if not counts.get("furnace"):
                return _failed("no_furnace",
                               "no furnace nearby and none in the bag")
            try:
                status = self.api.observe("status", None) or {}
                here = status.get("pos") or [0, 64, 0]
            except (MinecraftError, TransportError, ValueError):
                here = [0, 64, 0]
            spot = [int(here[0]) + 1, int(here[1]), int(here[2])]
            placed = self._call("place", {"item": "furnace", "pos": spot})
            if placed.get("status") != "success":
                return placed
            target = {"pos": spot}
            self.sleep(0.6)

        # Load input + fuel, wait for the furnace, then collect the output.
        # Vanilla burns one item per 10 s; one coal covers eight items.
        fuel_count = max(1, (count + 7) // 8)
        loaded = self._call("window/act", {
            "target": target,
            "ops": [{"op": "put", "item": item, "count": count, "to": "input"},
                    {"op": "put", "item": fuel, "count": fuel_count,
                     "to": "fuel"}]})
        if loaded.get("status") != "success":
            return loaded
        self.sleep(min(70.0, count * 10.0 + 3.0))
        taken = self._call("window/act", {
            "target": target,
            "ops": [{"op": "take", "from": "output"}]})
        if taken.get("status") != "success":
            return taken
        result = taken.get("result") or {}
        return {"status": "success",
                "result": {"smelted": item, "count": count, "fuel": fuel,
                           "window": result.get("window")},
                "error": None}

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
        counts = self._live_counts()
        for name in ("dirt", "cobblestone", "cobbled_deepslate", "stone",
                     "andesite", "gravel", "sand", "netherrack"):
            if counts.get(name, 0) > 0:
                return name
        return None

    def _tool_ok(self, args) -> dict | None:
        """Backwards-compatible alias for the dig pre-check."""
        return self._check_dig(args)

    def _tool_ok_legacy(self, args) -> dict | None:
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
            counts = self._live_counts()
            block = self.api.observe("get_block", {"pos": pos})
        except Exception:
            return None
        name = str((block or {}).get("name") or "")
        if not name:
            return None
        # Air is the classic nothing_to_dig loop: the tool check passed, the
        # dig was sent, the server answered "no block there".  Refuse it here.
        if name in ("air", "cave_air", "void_air"):
            return _failed("nothing_to_dig", f"air at {pos}")
        # Standing next to lava while digging is how the first run burned to
        # death; refuse the dig and let the planner pick another spot.
        try:
            from . import probe
            lava = probe.lava_nearby(self.api, radius=5)
        except (MinecraftError, TransportError, ValueError):
            lava = None
        if lava and (lava.get("dist") or 99) <= 3:
            return _failed("lava_nearby",
                           f"lava {lava.get('dist')} blocks away at "
                           f"{lava.get('pos')}")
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




def _failed(code: str, message: str) -> dict:
    return {"status": "failed", "result": None,
            "error": {"code": code, "message": message}}
