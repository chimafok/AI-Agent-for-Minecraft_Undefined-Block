"""Select a task from server progress, then execute one step of a registered skill."""
from __future__ import annotations

import time
from dataclasses import dataclass
from functools import cached_property
from math import dist, floor

from . import advancements, task_graph
from .api import valid_position
from .exploration import rank_targets
from .recovery import local_route, spatial_attempt
from .skills.combat import DEFENSE_REACH, defense_attack, has_weapon, nearby_hostiles, nearby_threat, weapon_recipe
from .skills.memory import SkillMemory
from .skills.mining import MINED_MATERIALS, ORE_APPROACH_TIMEOUT_MS, ORE_MATERIALS, drop_item, failed_ore_route, in_blocked_vein
from .skills.navigation import (MAX_DESCENT, MAX_ORE_DESCENT, WALK_SUPPORT, WATER_BLOCKS, can_descend, chunk_at, crosses_water, descent_step,
                                enemy_gap, escape_route, escape_runs, local_exits, mining_floor, mining_stance, pickup_step, return_step,
                                scout_destinations)
from .skills.smelting import smelt
from .skills.swimming import in_water, shore_probe, swim_control, swim_obstruction
from .skills.workstations import WORKSTATION_REACH, failed_crafting_table, placement, stations, within_reach


class PlanBlocked(RuntimeError):
    """The current observations contain no actionable next step."""


@dataclass(frozen=True)
class SkillStep:
    skill: str
    target: str
    action: str
    args: dict
    ore: tuple | None = None

    def decision(self):
        return {"reason": f"{self.skill} {self.target}", "action": self.action, "args": self.args}


@dataclass(frozen=True)
class Task:
    objective: str
    subtask: str
    steps: list[SkillStep]
    priority: float = 0


TABLE = "crafting_table"
FURNACE = "furnace"
RESOURCES = {**task_graph.GATHER_BLOCKS, "cobblestone": ("stone", "cobblestone")}
SEARCH_RADII = (24, 48, 64)
RESOURCE_REACH = 3
NAVIGATION_FAILURE_LIMIT = 3
ROUTE_FAILURES = {"path_not_found", "stalled", "timeout", "postcondition_failed", "out_of_reach",
                  "out_of_range", "no_such_entity", "nothing_to_dig", "dig_unconfirmed",
                  "undiggable", "protected_region", "invalid_target", "interrupted", "target_attempt_exhausted"}
PLACEMENT_FAILURES = {"no_support", "occupied", "blocked_by_self", "place_failed", "ungrounded_target"}
CRAFT_FAILURES = {"missing_ingredients", "no_recipe"}


class SkillLibrary:
    """Expand dependencies and offer only steps grounded in current observations."""

    def __init__(self, observation):
        snapshot = observation["world"]
        self.world = {**snapshot, "observations": snapshot.get("ledger", snapshot.get("observations", {}))}
        self.counts = snapshot["inventory"]["counts"]
        pos = snapshot["status"].get("pos")
        self.feet = tuple(map(floor, pos)) if valid_position(pos) else None
        self.recent = observation.get("recent", [])
        self.access_parent = observation.get("access_parent")
        self.reserved_supports = {tuple(cell) for cell in observation.get("reserved_supports", [])}
        self.wet_ores = observation.get("wet_ores", {})
        self.navigation_failures = observation.get("navigation_failures", 0)
        self.navigation_cycle = observation.get("navigation_cycle", False)
        self.deferred_targets = {(kind, tuple(location)) for kind, location in observation.get("deferred_targets", [])}
        self.surveyed_chunks = {tuple(cell) for cell in observation.get("surveyed_chunks", [])}
        self.wet_scouts = {tuple(cell) for cell in observation.get("wet_scouts", [])}
        self.dry_retreat = observation.get("dry_retreat")
        self.gathering = observation.get("gathering") or {}
        self.survey_chunk = chunk_at(pos) if self.feet else None
        self.blocked = {(action, tuple(pos), reach)
                        for action, pos, reach in observation.get("exhausted_targets", [])}
        self.blocked.update(attempt for row in self.recent
                            if row.get("action") in {"dig", "move_to", "control"}
                            and (not local_route(row)
                                 or tuple(row.get("route_origin") or self.feet or ()) == self.feet)
                            and (error := row.get("error")) and error.get("code") in ROUTE_FAILURES
                            and error.get("details", {}).get("cause") != "hurt"
                            and (attempt := spatial_attempt(row)) is not None)
        self.workstations = {name: stations(self.world, name) for name in (TABLE, FURNACE)}
        self.failed_tables = {tuple(pos) for pos in observation.get("failed_workstations", [])}
        self.failed_ore_routes = {item: {tuple(pos) for pos in positions}
                                  for item, positions in observation.get("failed_ore_routes", {}).items()}
        for row in self.recent:
            if failed := failed_ore_route(row, row.get("error") or {}):
                item, pos = failed
                self.failed_ore_routes.setdefault(item, set()).add(pos)
            if row.get("action") == "craft":
                pos = failed_crafting_table(row, row.get("error") or {})
                if pos:
                    self.failed_tables.add(pos)

    def allowed(self, step):
        key = spatial_attempt(step.decision())
        if key in self.blocked:
            return False
        return not any(row.get("action") == step.action and row.get("args") == step.args
                       and (row.get("error") or {}).get("code") in PLACEMENT_FAILURES
                       for row in self.recent)

    def craft_rejected(self, step):
        for row in reversed(self.recent):
            action, error = row.get("action"), row.get("error") or {}
            if not error and action in {"craft", "move_to", "dig", "place"}:
                return False
            if action == "craft" and row.get("args") == step.args and error.get("code") in CRAFT_FAILURES:
                return True
        return False

    def nearby_station(self, name):
        targets = self.workstations.get(name, ())
        if name == TABLE:
            # The API chooses the closest table even if it failed earlier.
            return (targets[0] if targets and within_reach(targets[0])
                    and tuple(targets[0]["pos"]) not in self.failed_tables else None)
        return next((target for target in targets if within_reach(target)), None)

    def approaches(self, name):
        targets = self.workstations[name]
        switching_table = name == TABLE and targets and tuple(targets[0]["pos"]) in self.failed_tables
        reach = 1.5 if switching_table else WORKSTATION_REACH
        steps = [SkillStep("approach_station", name, "move_to",
                           {"pos": target["pos"], "range": 1 if switching_table else 3,
                            "arrive_within": reach})
                 for target in targets if target["distance"] > reach
                 and (name != TABLE or tuple(target["pos"]) not in self.failed_tables)]
        return [step for step in steps if self.allowed(step)]

    def ensure_station(self, name):
        if self.counts.get(name):
            action = placement(self.world, name, self.recent,
                               lambda action, args: self.allowed(SkillStep("prepare_station", name, action, args)))
            if action:
                return [SkillStep("prepare_station", name, *action)]
        return self.approaches(name)

    def plan(self, objective, *, advancement=False, count=1):
        placed = {name for name in self.workstations if self.nearby_station(name) or self.approaches(name)}
        if advancement:
            plan = task_graph.plan_for_advancement(objective, self.counts, stations_placed=placed)
        else:
            plan = task_graph.plan_materials(objective, count, self.counts, stations_placed=placed)
        return task_graph.next_prerequisite_plan(plan, self.counts, placed)

    def options(self, plan):
        if plan.get("ready"):
            if not plan.get("action"):
                return [SkillStep("confirm_advancement", plan["goal"], "wait", {"seconds": 1})]
            return []
        for job in plan["craft"]:
            recipe = task_graph.RECIPES[job["abstract"]]
            station = recipe["station"]
            nearby = self.nearby_station(station)
            if job["kind"] == "smelt" and nearby:
                action = smelt(job["item"], nearby["pos"], self.counts, self.recent)
                if action:
                    step = SkillStep("smelt", job["item"], action["action"], action["args"])
                    if self.allowed(step):
                        return [step]
            # A planned batch can include resources still missing. Do one full
            # recipe with the inventory we actually have and then replan.
            if not all((any(self.counts.get(fuel, 0) >= amount for fuel in task_graph.FURNACE_FUELS)
                        if job["kind"] == "smelt" and item == "coal" else
                        task_graph.count_of(self.counts, item) >= amount)
                       for item, amount in recipe["inputs"].items()):
                continue
            if station and nearby is None:
                preparation = self.ensure_station(station)
                if preparation:
                    return preparation
                continue
            if job["kind"] == "craft":
                args = {"item": job["item"], "count": recipe["output"]}
                if station == TABLE:
                    args["station_pos"] = nearby["pos"]
                step = SkillStep("craft", job["item"], "craft", args)
                if not self.craft_rejected(step):
                    return [step]
                if station and (preparation := self.ensure_station(station)):
                    return preparation
        for item in plan["gather"]:
            steps = self.collect(item)
            if steps:
                return steps
        for item in plan.get("kill", {}):
            options = self.hunt(item)
            if options:
                return options
        return []

    def collect(self, item):
        resource = "log" if any(item == prefix + "_log" for prefix in task_graph.WOOD_PREFIXES) else item
        types = RESOURCES.get(resource, (item,))
        pickup, reachable, approaches, lower_drops, blocked_ores, floors, distant = [], [], [], [], [], [], []
        failed = self.failed_ore_routes.get(item, ())
        wet = self.wet_ores.get(item, ())
        liquids = self.liquids
        targets = rank_targets(self.world, [*types, "item"], limit=40)
        if self.feet:
            x, y, z = self.feet
            targets.sort(key=lambda t: t["kind"] == "block" and t["pos"][0] == x
                         and t["pos"][2] == z and t["pos"][1] < y)
        for target in targets:
            if target["kind"] == "entity":
                cell = tuple(map(floor, target["pos"]))
                if cell in liquids or ("entity", (target["id"],)) in self.deferred_targets:
                    continue
                label = drop_item(target) or target.get("item")
                if label not in (types if resource == "log" else (item,)):
                    continue
                step = SkillStep("pick_up", label, "move_to", {"entity_id": target["id"]})
                if self.feet and self.feet[1] - target["pos"][1] > MAX_DESCENT:
                    continue
                low = self.feet and cell[1] < self.feet[1]
                close = target["distance"] <= 4
                if (low and (close or can_descend(self.feet, target["pos"]))) or (close and not self.allowed(step)):
                    lower_drops.append(target["pos"])
                    continue
                if low and not close:
                    continue
                if crosses_water(self.world["status"]["pos"], target["pos"], liquids):
                    continue
                choices = pickup if target["distance"] <= 6 else approaches
            elif "dig" not in target:
                continue
            elif ("block", tuple(target["pos"])) in self.deferred_targets:
                continue
            elif tuple(target["pos"]) in self.reserved_supports:
                continue
            elif item in MINED_MATERIALS and (in_blocked_vein(target["pos"], wet)
                                             or self.wet_mining_face(target, liquids)):
                continue
            elif target["distance"] <= RESOURCE_REACH:
                expected = target["name"] if resource == "log" else item
                if item in MINED_MATERIALS and self.feet and target["pos"][1] <= self.feet[1]:
                    if target["pos"] == [self.feet[0], self.feet[1] - 1, self.feet[2]]:
                        blocked_ores.append(target["pos"])
                        continue
                    if self.world["status"].get("on_ground") is True:
                        floor_action = mining_floor(target["pos"], self.terrain_blocks, self.counts, expected,
                                                    lambda action, args: self.terrain_allowed("prepare_mining", item, action, args))
                        if floor_action is not True:
                            if floor_action:
                                floors.append(SkillStep("prepare_mining", item, *floor_action, ore=tuple(target["pos"])))
                            else:
                                blocked_ores.append(target["pos"])
                            continue
                if item in MINED_MATERIALS and self.feet and self.world["status"].get("on_ground") is True:
                    stance = self.ore_stance(item, target["pos"])
                    if stance:
                        floors.append(stance)
                        continue
                step = SkillStep("collect", expected, "dig", {**target["dig"], "expected_item": expected},
                                 ore=tuple(target["pos"]) if item in MINED_MATERIALS else None)
                choices = reachable
            elif item in MINED_MATERIALS and self.feet and (in_blocked_vein(target["pos"], failed)
                    or self.feet[1] - target["pos"][1] > 8):
                failed_vein = in_blocked_vein(target["pos"], failed)
                depth_limit = MAX_DESCENT if failed_vein else MAX_ORE_DESCENT
                if can_descend(self.feet, target["pos"], max_depth=depth_limit):
                    blocked_ores.append(target["pos"])
                elif not failed_vein:
                    distant.append(target["pos"])
                continue
            else:
                if crosses_water(self.world["status"]["pos"], target["pos"], liquids):
                    continue
                if item in MINED_MATERIALS and self.feet and self.world["status"].get("on_ground") is True:
                    stance = self.ore_stance(item, target["pos"])
                    if stance:
                        approaches.append(stance)
                        continue
                args = {"pos": target["pos"], "range": 1, "arrive_within": RESOURCE_REACH}
                if item in ORE_MATERIALS:
                    args["timeout"] = ORE_APPROACH_TIMEOUT_MS
                step = SkillStep("approach_resource", item, "move_to", args,
                                 ore=tuple(target["pos"]) if item in MINED_MATERIALS else None)
                choices = approaches
            if self.allowed(step):
                choices.append(step)
        if pickup:
            return pickup[:6]
        if lower_drops and (step := self.terrain_route("open_item_access", item, lower_drops)):
            return [step]
        if reachable:
            active_pos = tuple(self.gathering.get("pos", ()))
            chosen = next((step for step in reachable if step.ore == active_pos), None)
            return [chosen] if chosen else reachable[:6]
        if self.gathering.get("phase") == "ore" and self.gathering.get("item") == item:
            ore = tuple(self.gathering["pos"])
            active = next((step for step in (*floors, *approaches) if step.ore == ore), None)
            if active or (ore in map(tuple, blocked_ores)
                          and (active := self.terrain_route("open_ore_access", item, [ore]))):
                return [active]
        if floors:
            return floors[:1]
        if blocked_ores and (step := self.terrain_route("open_ore_access", item, blocked_ores)):
            return [step]
        if blocked_ores and self.access_parent and (step := self.terrain_route("backtrack", item, [self.access_parent])):
            return [step]
        if approaches:
            return approaches[:6]
        attempted = {row["args"].get("radius") for row in self.recent if row.get("action") == "find_blocks"
                     and row["args"].get("types") == list(types)
                     and tuple(row.get("survey_chunk") or self.survey_chunk or ()) == (self.survey_chunk or ())}
        for radius in SEARCH_RADII:
            if radius not in attempted:
                return [SkillStep("survey", item, "find_blocks", {"types": list(types), "radius": radius, "limit": 24})]
        if self.access_parent and (step := self.terrain_route("backtrack", item, [self.access_parent])):
            return [step]
        return self.scout(item, distant)

    @staticmethod
    def wet_mining_face(target, liquids):
        x, y, z = target["pos"]
        adjacent = ((x + 1, y, z), (x - 1, y, z), (x, y, z + 1), (x, y, z - 1),
                    (x, y + 1, z), (x, y - 1, z))
        return (target.get("properties") or {}).get("waterlogged") in (True, "true") or any(a in liquids for a in adjacent)

    @cached_property
    def terrain_blocks(self):
        return {tuple(block["pos"]): block for block in rank_targets(
            self.world, radius=5, include_open_cells=True, limit=256) if block["kind"] == "block"}

    @cached_property
    def liquids(self):
        return {tuple(block["pos"]) for block in rank_targets(self.world, list(WATER_BLOCKS), limit=256)
                if block["kind"] == "block"}

    def terrain_allowed(self, skill, item, action, args):
        if action == "get_block" and any(row.get("action") == action and row.get("args") == args
                                         and row.get("error") for row in self.recent):
            return False
        return self.allowed(SkillStep(skill, item, action, args))

    def ore_stance(self, item, pos):
        action = mining_stance(self.feet, pos, self.terrain_blocks, self.counts,
                               lambda action, args: self.terrain_allowed("open_ore_access", item, action, args),
                               reserved=self.reserved_supports)
        return SkillStep("open_ore_access", item, *action, ore=tuple(pos)) if action else None

    def recover_drop(self):
        if self.gathering.get("phase") != "drop":
            return None
        item, entity_id = self.gathering["item"], self.gathering.get("id")
        if self.gathering.get("missing"):
            return SkillStep("track_drop", item, "wait", {"seconds": 0.2})
        pos = self.gathering["drop_pos"]
        if tuple(map(floor, pos)) in self.liquids:
            return None
        direct = SkillStep("pick_up", item, "move_to", {"entity_id": entity_id})
        below = self.feet and floor(pos[1]) < self.feet[1]
        if below or self.gathering.get("direct_failed") or not self.allowed(direct):
            if step := self.terrain_route("open_item_access", item, [pos]):
                return step
        if (not self.gathering.get("direct_failed") and self.allowed(direct)
                and not crosses_water(self.world["status"]["pos"], pos, self.liquids)):
            return direct
        return None

    def terrain_options(self, skill, item, destinations=()):
        if not self.feet or self.world["status"].get("on_ground") is False:
            return []
        blocks = self.terrain_blocks
        def allowed(action, args):
            return self.terrain_allowed(skill, item, action, args)
        if skill in {"escape_terrain", "evade"}:
            if not any(block["distance"] <= 2 and block["name"] in WALK_SUPPORT for block in blocks.values()):
                return []
            choices = []
            away = destinations[0] if skill == "evade" else None
            for action in local_exits(self.feet, blocks, self.counts, allowed, self.reserved_supports, away=away):
                step = SkillStep(skill, item, *action)
                if step not in choices:
                    choices.append(step)
            return sorted(choices, key=lambda step: step.action == "get_block") if away is not None else choices
        for destination in destinations:
            if skill == "backtrack":
                action = return_step(self.feet, destination, blocks, self.counts, allowed)
            elif skill == "open_item_access":
                action = pickup_step(self.feet, destination, blocks, self.counts, allowed, reserved=self.reserved_supports)
            else:
                if stance := self.ore_stance(item, destination):
                    return [stance]
                action = descent_step(self.feet, destination, blocks, self.counts, allowed,
                                      reserved=self.reserved_supports, max_depth=MAX_ORE_DESCENT, repair=True)
            if action:
                return [SkillStep(skill, item, *action, ore=tuple(destination) if skill == "open_ore_access" else None)]
        return []

    def terrain_route(self, skill, item, destinations):
        steps = self.terrain_options(skill, item, destinations)
        return steps[0] if steps else None

    def navigation_recovery(self, goal):
        if self.navigation_failures < NAVIGATION_FAILURE_LIMIT and not self.navigation_cycle:
            return []
        if self.navigation_cycle and self.gathering.get("phase") == "ore":
            # A revisited cell can be a useful junction. Try an available mining
            # step here before committing to another climb toward the surface.
            options = self.collect(self.gathering["item"])
            mining = [step for step in options if step.skill in {"collect", "prepare_mining", "open_ore_access"}]
            if mining:
                return mining
        returning = self.terrain_options("backtrack", goal, [self.access_parent]) if self.access_parent else []
        return returning or self.terrain_options("escape_terrain", goal)

    def defend(self, target, hostiles):
        continuing = any(row.get("reason", "").startswith("evade ") for row in self.recent[-3:])
        if target is None and continuing:
            target = min(hostiles, key=lambda mob: mob["distance"], default=None)
        if not target:
            return []
        missed = any(row.get("action") == "attack" and row.get("error")
                     and row["args"].get("entity_id") == target["id"] for row in self.recent[-3:])
        attacks = [row for row in self.recent[-3:] if row.get("action") == "attack"
                   and row.get("args", {}).get("entity_id") == target["id"]]
        health = self.world["status"].get("health") or 0
        crowded = sum(mob["distance"] <= 5 for mob in hostiles) >= 2
        retreat = continuing or not has_weapon(self.counts) or health <= 10 or crowded or len(attacks) >= 2
        if missed or retreat or target["name"] == "creeper":
            current = self.world["status"].get("pos")
            enemies = [mob["pos"] for mob in hostiles]
            if valid_position(current):
                linked = escape_route(current, self.terrain_blocks, enemies,
                                      lambda a, args: self.terrain_allowed("evade", target["name"], a, args))
                if linked:
                    run = SkillStep("evade", target["name"], "control", linked)
                    if self.allowed(run):
                        return [run]
                for args in escape_runs(current, self.terrain_blocks, enemies):
                    run = SkillStep("evade", target["name"], "control", args)
                    if self.allowed(run):
                        return [run]
            evasion = self.terrain_options("evade", target["name"], [target["pos"]])
            moving = []
            for step in evasion:
                landing = step.args.get("land_at")
                if landing and enemy_gap([landing[0] + 0.5, landing[1], landing[2] + 0.5], enemies) >= enemy_gap(current, enemies) + 0.25:
                    moving.append(SkillStep("evade", target["name"], "control", {**step.args, "escape_from": enemies}))
            if moving:
                return moving
            if (valid_position(current) and valid_position(self.dry_retreat)
                    and 0.5 <= dist(current, self.dry_retreat) <= 4
                    and enemy_gap(self.dry_retreat, enemies) >= enemy_gap(current, enemies) + 0.5):
                x, y, z = self.dry_retreat
                move = SkillStep("evade", target["name"], "move_to",
                                 {"x": x, "y": y, "z": z, "range": 0.5, "retreat": True,
                                  "timeout": 2000, "escape_from": enemies})
                if self.allowed(move):
                    return [move]
            probe = next((step for step in evasion if step.action == "get_block"
                          and not any(row.get("action") == "get_block" and row.get("args") == step.args
                                      for row in self.recent[-3:])), None)
            if probe and (target["distance"] > DEFENSE_REACH or not continuing):
                return [probe]
            if missed or target["distance"] > DEFENSE_REACH:
                return []
        return [SkillStep("defend", target["name"], "attack", defense_attack(target))]

    def arm(self):
        if has_weapon(self.counts) or not any(t["kind"] == "entity" for t in rank_targets(
                self.world, ["hostile"], radius=12, limit=1)):
            return None
        table = self.nearby_station(TABLE)
        item = weapon_recipe(self.counts)
        if table and item:
            step = SkillStep("craft", item, "craft", {"item": item, "count": 1, "station_pos": table["pos"]})
            if not self.craft_rejected(step):
                return step
        return None

    def scout(self, item, towards=()):
        pos = self.world["status"].get("pos")
        if not valid_position(pos):
            return []
        destinations = scout_destinations(pos)
        if towards:
            destinations.sort(key=lambda point: min(dist(point, (p[0], p[2])) for p in towards))
        steps = [SkillStep("scout", item, "move_to", {"x": x, "z": z, "range": 2,
                                                    "arrive_within": 3, "scout": True})
                 for x, z in destinations if chunk_at((x, 0, z)) not in self.surveyed_chunks | self.wet_scouts
                 and not crosses_water(pos, (x, pos[1], z), self.liquids)]
        return [step for step in steps if self.allowed(step)]

    def hunt(self, item):
        target = task_graph.KILL_DROPS[item]["target"]
        return [SkillStep("hunt", target, "attack", {"entity_id": mob["id"]})
                for mob in rank_targets(self.world, [target], radius=24, limit=3)
                if mob["kind"] == "entity"]


class CurriculumPlanner:
    """Select an objective, resolve its prerequisites and bind a verified skill."""

    def __init__(self, model=None, *, goal_item=None, goal_count=1, mode="hybrid", model_timeout=None,
                 memory=None, clock=time.monotonic):
        self.model_client = model
        self.api_key = getattr(model, "api_key", None)
        self.goal_item, self.goal_count = goal_item, goal_count
        self.mode, self.model_timeout, self.clock = mode, model_timeout, clock
        self.memory = memory if memory is not None else SkillMemory()
        self.active_objective = None
        self.last_recovery_origin = None
        self.deadline, self.model_calls, self.last_info = None, 0, {}

    @property
    def model(self):
        return getattr(self.model_client, "model", None)

    def set_deadline(self, deadline):
        self.deadline = deadline

    def decide(self, observation, *, request_model=False):
        skills = SkillLibrary(observation)
        goal = observation.get("goal_advancement") or self.goal_item
        hostiles = nearby_hostiles(skills.world)
        threat = nearby_threat(skills.world, hostiles)
        if in_water(skills.world["status"]) or observation.get("leaving_water"):
            objective = goal or self.active_objective or "exploration"
            route = observation.get("swim_route", {})
            status = skills.world["status"]
            low_air = status.get("submerged") is True and type(status.get("oxygen")) is int and status["oxygen"] <= 3
            check_roof = status.get("submerged") is True and (route.get("stalled") or low_air)
            obstruction = swim_obstruction(skills.world, skills.recent) if check_roof else None
            swim = None if obstruction else swim_control(skills.world, skills.recent, observation.get("last_dry_pos"),
                                                         route, threat["pos"] if threat else None)
            if swim:
                target, args = swim
                probe = (shore_probe(skills.world, skills.recent, route, threat["pos"] if threat else None)
                         if args.get("swim_search") else None)
                step = (SkillStep("leave_water_check", "shore", "get_block", probe) if probe else
                        SkillStep("leave_water", target, "control", args))
                return self._choose(goal, [(Task(objective, "leave_water", [step]), step)], False, skills.recent)
            if obstruction := obstruction or swim_obstruction(skills.world, skills.recent):
                step = SkillStep("leave_water_clear", "obstruction", *obstruction)
                return self._choose(goal, [(Task(objective, "leave_water", [step]), step)], False, skills.recent)
            self.last_info = {"source": "skill", "objective": objective, "subtask": "leave_water",
                              "model_calls": self.model_calls}
            raise PlanBlocked("No direction made progress out of the water")
        objective = goal or self.active_objective or "exploration"
        if defense := skills.defend(threat, hostiles):
            task = Task(objective, "defend", defense)
            return self._choose(goal, [(task, step) for step in defense], False, skills.recent)
        if step := skills.recover_drop():
            return self._choose(goal, [(Task(objective, "recover_drop", [step]), step)], False, skills.recent)
        if recovery := skills.navigation_recovery(objective):
            task = Task(objective, "recover_navigation", recovery)
            origin = (skills.world["status"].get("dimension"), skills.feet)
            consult = self.mode == "llm" or request_model or origin != self.last_recovery_origin
            if consult and len(recovery) > 1 and self.model_client is not None:
                self.last_recovery_origin = origin
            context = {"position": skills.world["status"].get("pos"), "failed_routes": skills.navigation_failures,
                       "recovering": True, "revisited_location": skills.navigation_cycle}
            return self._choose(goal, [(task, step) for step in recovery], consult, skills.recent, context=context)
        if weapon := skills.arm():
            return self._choose(goal, [(Task(objective, "prepare_weapon", [weapon]), weapon)], False, skills.recent)
        if goal:
            plan = skills.plan(goal, advancement=bool(observation.get("goal_advancement")), count=self.goal_count)
            tasks = [self._task(goal, skills, plan)] if plan else []
        else:
            tasks = self._frontier(skills)
            active = next((task for task in tasks if task.objective == self.active_objective), None)
            if active and not request_model:
                tasks = [active]
        candidates = [(task, step) for task in tasks[:5] for step in task.steps]
        if not candidates:
            self.last_info = {"source": "skill", "objective": goal, "model_calls": self.model_calls}
            raise PlanBlocked(f"No executable skill for {goal or 'scored advancements'}")
        return self._choose(goal, candidates, request_model or self.mode == "llm", skills.recent)

    def _task(self, objective, skills, plan, priority=0):
        subtask = plan.get("requirement") or plan["goal"]
        steps = skills.options(plan)
        steps.sort(key=lambda s: self.memory.count(s.skill, s.target, s.action), reverse=True)
        return Task(objective, subtask, steps, priority)

    def _frontier(self, skills):
        completed = advancements.completed_from_world(skills.world)
        tasks = []
        for objective in task_graph.ADVANCEMENT_PLANS:
            meta = advancements.get(objective) or {}
            if (objective in completed or meta.get("scored") != "yes" or not meta.get("points")
                    or not advancements.requirements_met(objective, completed)):
                continue
            plan = skills.plan(objective, advancement=True)
            if plan:
                cost = max(1, task_graph.estimate_cost(plan, skills.counts))
                task = self._task(objective, skills, plan, meta["points"] / cost)
                if task.steps:
                    tasks.append(task)
        first = "minecraft:story/mine_stone"
        if not tasks and first not in completed:
            plan = skills.plan(first, advancement=True)
            if plan:
                tasks.append(self._task(first, skills, plan))
        return sorted(tasks, key=lambda task: task.priority, reverse=True)

    def force_model(self, observation):
        return self.decide(observation, request_model=True)

    def _choose(self, goal, candidates, consult, recent, *, context=None):
        started = self.clock()
        selected = 0
        source = "skill"
        if consult and self.model_client is not None and len(candidates) > 1:
            remaining = self.deadline - started if self.deadline is not None else float("inf")
            if remaining > 0:
                timeout = min(self.model_client.timeout, self.model_timeout or float("inf"), remaining)
                self.model_calls += 1
                try:
                    feedback = []
                    for row in recent[-4:]:
                        error = row.get("error") or {}
                        entry = {"action": row.get("action"), "error": error.get("code")}
                        if reason := row.get("reason"):
                            entry["target"] = reason
                        if "target_pos" in (details := error.get("details", {})):
                            entry["position"] = details["target_pos"]
                        if details.get("block_verified"):
                            entry["block_broken"] = True
                        feedback.append(entry)
                    options = [{"id": i, "objective": task.objective, "subtask": task.subtask,
                                "skill": step.skill, "target": step.target,
                                "position": ([step.args["x"], step.args["z"]] if step.args.get("scout")
                                             else step.args.get("pos")),
                                "verified_uses": self.memory.count(step.skill, step.target, step.action)}
                               for i, (task, step) in enumerate(candidates)]
                    index = self.model_client.choose_skill(
                        {"objective": goal, "recent": feedback, **(context or {})}, options, timeout=timeout)
                    if type(index) is int and 0 <= index < len(candidates):
                        selected, source = index, "model_skill"
                    else:
                        source = "skill_fallback"
                except (RuntimeError, ValueError, TimeoutError):
                    source = "skill_fallback"
        task, step = candidates[selected]
        self.active_objective = task.objective
        self.last_info = {"source": source, "objective": task.objective, "subtask": task.subtask,
                          "skill": step.skill, "target": step.target,
                          "verified_uses": self.memory.count(step.skill, step.target, step.action),
                          "model_calls": self.model_calls,
                          "elapsed_ms": round((self.clock() - started) * 1000, 3)}
        if step.ore is not None:
            self.last_info["ore"] = step.ore
        return step.decision()

    def record_effect(self, decision, execution):
        verification = execution.get("verification", {})
        if (execution["status"] == "success" and verification.get("verified")
                and verification.get("kind") in {"dig", "inventory_gain", "block_placed", "window_ops"}
                and self.last_info.get("skill") and self.last_info.get("target")):
            self.memory.add(self.last_info["skill"], self.last_info["target"], decision["action"])
