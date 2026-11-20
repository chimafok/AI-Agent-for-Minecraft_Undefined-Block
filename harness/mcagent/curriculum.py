"""Select a task from server progress, then execute one step of a registered skill."""
from __future__ import annotations

import time
from dataclasses import dataclass
from functools import cached_property
from math import dist, floor

from . import advancements, task_graph
from .api import valid_position
from .exploration import rank_targets
from .recovery import local_route, movement_cell, spatial_attempt
from .skills.combat import (DEFENSE_REACH, PROJECTILE_RANGE, defense_attack, has_weapon, nearby_hostiles,
                            nearby_threat, projectile_attacker, weapon_recipe)
from .skills.memory import SkillMemory
from .skills.mining import MINED_MATERIALS, ORE_APPROACH_TIMEOUT_MS, ORE_MATERIALS, drop_item, failed_ore_route, in_blocked_vein
from .skills.navigation import (HAZARD_BLOCKS, MAX_DESCENT, MAX_LOCAL_DROP, MAX_ORE_DESCENT, SCOUT_RETURN_RADIUS,
                                WALK_SUPPORT, WATER_BLOCKS,
                                WAYPOINT_RADIUS, block_in_reach, can_descend, chunk_at, crosses_water, descent_step,
                                enemy_gap, escape_route, escape_runs, frontier_distance, has_cover, local_exits,
                                mining_floor, mining_route_step, mining_stance, ore_approach_cost, pickup_step, return_step,
                                scout_destinations, terrain_damage, waypoint_cells, waypoint_walk)
from .skills.smelting import smelt
from .skills.survival import (CRITICAL_HEALTH, FOOD_ANIMALS, FOOD_CROPS, FOODS,
                             RECOVERED_HEALTH, REGENERATION_FOOD, food_crop_drop, food_to_eat)
from .skills.swimming import in_water, shore_probe, swim_control, swim_obstruction
from .skills.workstations import WORKSTATION_REACH, failed_crafting_table, placement, stations, within_reach


class PlanBlocked(RuntimeError):
    """The current observations contain no actionable next step."""

    def __init__(self, message, *, details=None):
        super().__init__(message)
        self.details = details


@dataclass(frozen=True)
class SkillStep:
    skill: str
    target: str
    action: str
    args: dict
    ore: tuple | None = None
    route: tuple = ()
    log: tuple | None = None
    stance: tuple | None = None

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
        self.blocked_route_edges = {(tuple(start), tuple(end))
                                    for start, end in observation.get("blocked_route_edges", [])}
        self.deferred_targets = {(kind, tuple(location)) for kind, location in observation.get("deferred_targets", [])}
        self.surveyed_chunks = {tuple(cell) for cell in observation.get("surveyed_chunks", [])}
        self.wet_scouts = {tuple(cell) for cell in observation.get("wet_scouts", [])}
        self.blocked_scout_edges = {(tuple(start), tuple(end))
                                    for start, end in observation.get("blocked_scout_edges", [])}
        self.scout_anchors = {chunk_at(point): point for point in observation.get("scout_anchors", [])}
        self.surveys = {(tuple(types), radius) for types, radius in observation.get("surveys", [])}
        self.damaging_cells = {tuple(cell) for cell in observation.get("damaging_cells", [])}
        self.dry_retreat = observation.get("dry_retreat")
        self.gathering = observation.get("gathering") or {}
        self.food_candidates = []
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
        self.empty_furnaces = {tuple(pos) for pos in observation.get("empty_furnaces", [])}
        self.deferred_veins = observation.get("deferred_veins", {})
        self.deferred_logs = {tuple(pos) for pos in observation.get("deferred_logs", [])}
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
        decision = step.decision()
        if (step.skill not in {"evade", "leave_hazard", "leave_water"}
                and (self.feet, movement_cell(decision)) in self.blocked_route_edges):
            return False
        key = spatial_attempt(decision)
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
                action = smelt(job["item"], nearby["pos"], self.counts, self.recent,
                               known_empty=tuple(nearby["pos"]) in self.empty_furnaces)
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
        logs = []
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
            elif resource == "log" and tuple(target["pos"]) in self.deferred_logs:
                continue
            elif item in MINED_MATERIALS and (in_blocked_vein(target["pos"], wet)
                                             or in_blocked_vein(target["pos"], self.deferred_veins.get(item, ()))
                                             or self.wet_mining_face(target, liquids)):
                continue
            elif (target["distance"] <= RESOURCE_REACH
                  or (resource == "log" and self.feet and self.world["status"].get("on_ground") is not False
                      and block_in_reach(self.feet, target["pos"], self.waypoint_blocks, eye_reach=True))):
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
                                 ore=tuple(target["pos"]) if item in MINED_MATERIALS else None,
                                 log=tuple(target["pos"]) if resource == "log" else None)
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
                if resource == "log":
                    logs.append(target["pos"])
                    continue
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
            chosen = next((step for step in reachable if (step.ore or step.log) == active_pos), None)
            if chosen is None and self.gathering.get("phase") == "log" and list(active_pos) in logs:
                chosen = self.approach_logs(item, [active_pos])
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
        if logs and (step := self.approach_logs(item, logs)):
            return [step]
        if distant and (step := self.seek_ore(item, distant)):
            return [step]
        attempted = {radius for scanned, radius in self.surveys if scanned == types}
        attempted.update(row["args"].get("radius") for row in self.recent
                         if row.get("action") == "find_blocks" and not row.get("error")
                         and row["args"].get("types") == list(types)
                         and tuple(row.get("survey_chunk") or ()) == self.survey_chunk)
        for radius in SEARCH_RADII:
            if radius not in attempted:
                return [SkillStep("survey", item, "find_blocks", {"types": list(types), "radius": radius, "limit": 24})]
        if self.access_parent and (step := self.terrain_route("backtrack", item, [self.access_parent])):
            return [step]
        return self.scout(item, distant or logs)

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
    def waypoint_blocks(self):
        return {tuple(block["pos"]): block for block in rank_targets(
            self.world, radius=WAYPOINT_RADIUS + 1, include_open_cells=True, limit=800) if block["kind"] == "block"}

    @cached_property
    def hazardous_footing(self):
        cells = set(self.damaging_cells)
        for (x, y, z), block in self.waypoint_blocks.items():
            if block["name"] in HAZARD_BLOCKS:
                cells.update(((x, y, z), (x, y + 1, z)))
        return cells

    @cached_property
    def dry_waypoints(self):
        pos = self.world["status"].get("pos")
        if not self.feet or self.world["status"].get("on_ground") is False:
            return []
        hostiles = rank_targets(self.world, ["hostile"], radius=WAYPOINT_RADIUS + 6, limit=16)
        choices = []
        for landing, missing in waypoint_cells(pos, self.waypoint_blocks, self.hazardous_footing | self.liquids):
            center = (landing[0] + 0.5, landing[1], landing[2] + 0.5)
            if (-MAX_LOCAL_DROP <= landing[1] - self.feet[1] <= 4 and not crosses_water(pos, center, self.liquids)
                    and all(dist(center, enemy["pos"]) >= 6 for enemy in hostiles)):
                choices.append((landing, center, dist(pos, center) * 0.25 + missing * 0.8))
        return choices

    def approach_logs(self, item, logs):
        if not self.feet or self.world["status"].get("on_ground") is False:
            return None
        pos = self.world["status"]["pos"]
        logs = sorted(map(tuple, logs), key=lambda log: dist(pos, log) + max(0, log[1] - pos[1] - RESOURCE_REACH))
        active = tuple(self.gathering.get("pos", ())) if self.gathering.get("phase") == "log" else ()
        if active in logs:
            saved = tuple(tuple(cell) for cell in self.gathering.get("route", ()))
            if self.feet in saved[:-1]:
                route = saved[saved.index(self.feet):]
                if action := mining_route_step(self.feet, route[1], self.waypoint_blocks, self.counts,
                                               lambda a, k: self.terrain_allowed("approach_log", item, a, k),
                                               reserved=self.reserved_supports | {active}, clear=False):
                    return SkillStep("approach_log", item, *action, log=active, route=route)
            stance = tuple(self.gathering.get("stance") or ())
            if stance and any(cell == stance for cell, _, _ in self.dry_waypoints):
                step = SkillStep("approach_log", item, "move_to", waypoint_walk(stance), log=active, stance=stance)
                if self.allowed(step):
                    return step
            step = self.plan_log_approach(item, [active])
            if step:
                return step
            logs.remove(active)
        return self.plan_log_approach(item, logs) if logs else None

    def plan_log_approach(self, item, logs):
        pos = self.world["status"]["pos"]
        for log in logs[:4]:
            route = []
            if action := mining_stance(self.feet, log, self.waypoint_blocks, self.counts,
                                       lambda a, k: self.terrain_allowed("approach_log", item, a, k), clear=False, route=route,
                                       reserved=self.reserved_supports, eye_reach=True):
                return SkillStep("approach_log", item, *action, log=log, route=tuple(route))
        choices = []
        for landing, center, cost in self.dry_waypoints:
            for log in logs:
                remaining = dist(center, log)
                harvestable = block_in_reach(landing, log, self.waypoint_blocks, eye_reach=True)
                if not harvestable and remaining >= dist(pos, log) - 1:
                    continue
                step = SkillStep("approach_log", item, "move_to", waypoint_walk(landing), log=log, stance=landing)
                if self.allowed(step):
                    score = cost if harvestable else cost + remaining + max(0, log[1] - center[1] - RESOURCE_REACH)
                    choices.append((not harvestable, score, step))
        return min(choices, key=lambda candidate: candidate[:2])[2] if choices else None

    def seek_ore(self, item, ores):
        if not self.feet or self.world["status"].get("on_ground") is False:
            return None
        pos = self.world["status"]["pos"]
        nearby = []
        for landing, missing in waypoint_cells(pos, self.waypoint_blocks, self.hazardous_footing | self.liquids):
            if not crosses_water(pos, landing, self.liquids):
                center = (landing[0] + 0.5, landing[1], landing[2] + 0.5)
                nearby.append((landing, center, dist(pos, center) * 0.25 + missing * 0.8))
        active = self.gathering.get("pos") if self.gathering.get("phase") == "ore" and self.gathering.get("item") == item else None
        ordered = sorted(ores, key=lambda ore: (list(ore) != list(active or ()), ore_approach_cost(pos, ore)))
        for ore in ordered[:6]:
            original_cost = ore_approach_cost(pos, ore)
            options = [(ore_approach_cost(center, ore) + cost, landing) for landing, center, cost in nearby
                       if center[1] >= ore[1] - 2 and ore_approach_cost(center, ore) < original_cost - 0.25]
            for _, landing in sorted(options):
                step = SkillStep("seek_ore", item, "move_to", waypoint_walk(landing), ore=tuple(ore))
                if self.allowed(step):
                    return step
        return None

    def ground_danger(self):
        if not self.feet or self.world["status"].get("on_ground") is False:
            return None
        if source := terrain_damage(self.world):
            return source
        if self.feet in self.damaging_cells:
            return "unsafe_ground"
        x, y, z = self.feet
        underfoot = {(x, y - 1, z), (x, y, z)}
        if any(block.get("name") in HAZARD_BLOCKS and tuple(block["pos"]) in underfoot
               for block in self.world["blocks"]) and self.feet in self.hazardous_footing:
            return "unsafe_ground"
        return None

    def leave_hazard(self, source):
        pos = self.world["status"]["pos"]
        avoided = self.hazardous_footing | self.liquids
        probe = None
        for action, args in local_exits(self.feet, self.terrain_blocks, self.counts,
                                        lambda a, k: self.terrain_allowed("leave_hazard", source, a, k),
                                        (), away=self.feet):
            if action == "control" and tuple(args["land_at"]) not in avoided:
                return SkillStep("leave_hazard", source, action, {**args, "check_landing": True})
            if action == "get_block" and probe is None:
                probe = SkillStep("leave_hazard", source, action, args)
        waypoints = waypoint_cells(pos, self.waypoint_blocks, avoided)
        for landing, _ in sorted(waypoints, key=lambda cell: (crosses_water(pos, cell[0], self.liquids),
                                                               dist(pos, cell[0]) + cell[1] * 0.5)):
            step = SkillStep("leave_hazard", source, "move_to", waypoint_walk(landing))
            if self.allowed(step):
                return step
        return probe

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
        if active := self.active_mining_route(item, pos):
            return active
        route = []
        action = mining_stance(self.feet, pos, self.terrain_blocks, self.counts,
                               lambda action, args: self.terrain_allowed("open_ore_access", item, action, args),
                               reserved=self.reserved_supports, route=route)
        return SkillStep("open_ore_access", item, *action, ore=tuple(pos), route=tuple(route)) if action else None

    def active_mining_route(self, item, pos):
        if (self.gathering.get("phase") != "ore" or self.gathering.get("item") != item
                or tuple(self.gathering["pos"]) != tuple(pos)):
            return None
        route = tuple(tuple(cell) for cell in self.gathering.get("route", ()))
        if self.feet not in route[:-1]:
            return None
        route = route[route.index(self.feet):]
        reserved = self.reserved_supports | {tuple(pos)}
        if action := mining_route_step(self.feet, route[1], self.terrain_blocks, self.counts,
                                       lambda a, args: self.terrain_allowed("open_ore_access", item, a, args),
                                       reserved=reserved):
            return SkillStep("open_ore_access", item, *action, ore=tuple(pos), route=route)
        return None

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
            route = []
            if skill == "backtrack":
                action = return_step(self.feet, destination, blocks, self.counts, allowed)
            elif skill in {"open_item_access", "open_food_access"}:
                action = pickup_step(self.feet, destination, blocks, self.counts, allowed, reserved=self.reserved_supports)
            else:
                if stance := self.ore_stance(item, destination):
                    return [stance]
                action = descent_step(self.feet, destination, blocks, self.counts, allowed,
                                      reserved=self.reserved_supports | {tuple(destination)},
                                      max_depth=MAX_ORE_DESCENT, repair=True, route=route)
            if action:
                return [SkillStep(skill, item, *action, ore=tuple(destination) if skill == "open_ore_access" else None,
                                  route=tuple(route))]
        return []

    def terrain_route(self, skill, item, destinations):
        steps = self.terrain_options(skill, item, destinations)
        return steps[0] if steps else None

    def navigation_recovery(self, goal):
        if self.navigation_failures < NAVIGATION_FAILURE_LIMIT and not self.navigation_cycle:
            return []
        if self.gathering.get("phase") == "log":
            options = self.collect(self.gathering["item"])
            if options and options[0].skill in {"approach_log", "collect", "pick_up", "open_item_access"}:
                return options[:1]
        mining = []
        if self.navigation_cycle and self.gathering.get("phase") == "ore":
            # A revisited cell can be a useful junction. Try an available mining
            # step here before committing to another climb toward the surface.
            options = self.collect(self.gathering["item"])
            mining = [step for step in options if step.skill in {"collect", "prepare_mining", "open_ore_access"}]
            if mining and mining[0].skill == "collect":
                return mining[:1]
        returning = self.terrain_options("backtrack", goal, [self.access_parent]) if self.access_parent else []
        exits = self.terrain_options("escape_terrain", goal)
        choices = {}
        for step in (*mining, *returning, *exits):
            landing = movement_cell(step.decision())
            key = ("walk", landing) if landing else (step.action, tuple(step.args.get("pos", ())))
            choices.setdefault(key, step)
        return list(choices.values())

    def defend(self, target, hostiles, *, ranged=None):
        continuing = any(row.get("reason", "").startswith("evade ") for row in self.recent[-3:])
        if ranged:
            target = target or ranged
            if not any(mob["id"] == ranged["id"] for mob in hostiles):
                hostiles = [*hostiles, ranged]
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
        if missed or retreat or ranged or target["name"] == "creeper":
            current = self.world["status"].get("pos")
            enemies = [mob["pos"] for mob in hostiles]
            if valid_position(current):
                previous_evades = [row.get("pursuit", {}) for row in self.recent[-3:]
                                   if row.get("reason", "").startswith("evade ")]
                seek_cover = (ranged is not None or any(row.get("escape_took_damage") for row in previous_evades)
                              or any(event.get("type") == "hurt" for event in self.world.get("events", {}).get("events", []))
                              or sum(not row.get("escape_clear") and row.get("pursuer_gain") is not None
                                     and row["pursuer_gain"] < 0.25 for row in previous_evades) >= 2)
                linked = escape_route(current, self.terrain_blocks, enemies,
                                      lambda a, args: self.terrain_allowed("evade", target["name"], a, args),
                                      seek_cover=seek_cover)
                if linked:
                    run = SkillStep("evade", target["name"], "control", linked)
                    if self.allowed(run):
                        return [run]
                for args in escape_runs(current, self.terrain_blocks, enemies):
                    run = SkillStep("evade", target["name"], "control", args)
                    if self.allowed(run):
                        return [run]
                if ranged:
                    for landing, center, _ in self.dry_waypoints:
                        if not has_cover(center, ranged["pos"], self.waypoint_blocks):
                            continue
                        move = SkillStep("evade", ranged["name"], "move_to",
                                         {**waypoint_walk(landing), "timeout": 3500})
                        if self.allowed(move):
                            return [move]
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
            near = min(towards, key=lambda ore: ore_approach_cost(pos, ore))
            destinations.sort(key=lambda point: dist(point, (near[0], near[2])))
        origin = chunk_at(pos)
        unvisited, junctions = [], []
        for x, z in destinations:
            cell = chunk_at((x, 0, z))
            if cell in self.wet_scouts or (origin, cell) in self.blocked_scout_edges:
                continue
            destination = (x, pos[1], z)
            args = {"x": x, "z": z, "range": 2, "arrive_within": 3, "scout": True}
            if anchor := self.scout_anchors.get(cell):
                if dist(pos, anchor) <= SCOUT_RETURN_RADIUS and tuple(anchor) not in self.hazardous_footing:
                    destination = anchor
                    args = {**waypoint_walk(anchor), "scout": True}
            step = SkillStep("scout", item, "move_to", args)
            if crosses_water(pos, destination, self.liquids) or not self.allowed(step):
                continue
            if cell not in self.surveyed_chunks:
                unvisited.append(step)
            elif (distance := frontier_distance(cell, self.surveyed_chunks, self.blocked_scout_edges,
                                                from_chunk=origin)) is not None:
                junctions.append((distance, step))
        return unvisited or [step for _, step in sorted(junctions, key=lambda option: option[0])]

    def hunt(self, item):
        target = task_graph.KILL_DROPS[item]["target"]
        return [SkillStep("hunt", target, "attack", {"entity_id": mob["id"]})
                for mob in rank_targets(self.world, [target], radius=24, limit=3)
                if mob["kind"] == "entity"]

    def cook_chicken(self):
        if not self.counts.get("chicken") and not any(
                row.get("reason") == "cook_food cooked_chicken" for row in self.recent):
            return None
        if furnace := self.nearby_station(FURNACE):
            action = smelt("cooked_chicken", furnace["pos"], self.counts, self.recent,
                           known_empty=tuple(furnace["pos"]) in self.empty_furnaces)
            if action:
                return SkillStep("cook_food", "cooked_chicken", action["action"], action["args"])
        elif self.counts.get(FURNACE) and any(self.counts.get(fuel) for fuel in task_graph.FURNACE_FUELS):
            return next((step for step in self.ensure_station(FURNACE) if step.skill == "prepare_station"), None)
        return None

    def approach_food(self, target, item):
        pos = self.world["status"]["pos"]
        dest = target["pos"]
        choices = []
        for landing, center, cost in self.dry_waypoints:
            if dist(center, dest) < dist(pos, dest) - 1:
                step = SkillStep("seek_food", item, "move_to", {**waypoint_walk(landing), "timeout": 3500})
                if self.allowed(step):
                    choices.append((dist(center, dest) + cost, step))
        if choices:
            return min(choices, key=lambda candidate: candidate[0])[1]
        if self.feet and self.world["status"].get("on_ground") is not False:
            action = descent_step(self.feet, dest, self.waypoint_blocks, self.counts,
                                  lambda a, k: self.terrain_allowed("seek_food", item, a, k),
                                  reserved=self.reserved_supports, clear=False)
            if action:
                return SkillStep("seek_food", item, *action)
        return None

    def seek_food(self):
        if cooking := self.cook_chicken():
            return cooking
        if self.counts.get("wheat", 0) >= task_graph.RECIPES["bread"]["inputs"]["wheat"]:
            if plan := self.plan("bread"):
                for step in self.options(plan):
                    if step.skill in {"craft", "prepare_station", "approach_station"}:
                        return step
        pos = self.world["status"].get("pos")
        plants = [*FOOD_CROPS, "melon"]
        footing = self.hazardous_footing
        scan_args = [{"types": list(FOOD_ANIMALS), "radius": radius} for radius in (8, 24)]
        scanned = [args for args in scan_args if any(
            row.get("action") == "get_entities" and row.get("args") == args for row in self.recent)]
        distant = []
        for target in rank_targets(self.world, ["item", *plants, *FOOD_ANIMALS], radius=24, limit=40):
            name, destination = target["name"], target["pos"]
            cell = tuple(map(floor, destination))
            plant = target["kind"] == "block"
            animal = target.get("type") == "animal" and name in FOOD_ANIMALS
            if plant:
                item = "melon_slice" if name == "melon" else food_crop_drop(target)
            elif animal:
                item = FOOD_ANIMALS[name]
            else:
                item = drop_item(target)
            if item not in FOODS and item != "wheat":
                continue
            self.food_candidates.append({"item": item, "pos": destination, "id": target.get("id")})
            if target["risk"] or cell in self.liquids or cell in footing:
                continue
            drop = self.feet[1] - cell[1] if self.feet else 0
            if (drop > MAX_LOCAL_DROP or crosses_water(pos, destination, self.liquids)
                    or (target["distance"] > 8 and (plant or animal))):
                distant.append((target, item))
                continue
            if plant:
                if "dig" not in target or ("block", cell) in self.deferred_targets:
                    continue
                if target["distance"] <= RESOURCE_REACH:
                    step = SkillStep("seek_food", item, "dig", {**target["dig"], "expected_item": item})
                else:
                    step = SkillStep("seek_food", item, "move_to",
                                     {"pos": destination, "range": 1, "arrive_within": RESOURCE_REACH})
            elif animal:
                if name == "chicken" and self.counts.get("chicken"):
                    continue
                if drop > 1:
                    distant.append((target, item))
                    continue
                step = (SkillStep("seek_food", item, "attack",
                                  {"entity_id": target["id"], "max_hits": 3, "timeout": 2500})
                        if target["distance"] <= 3 else
                        SkillStep("seek_food", item, "move_to", {"entity_id": target["id"], "range": 2,
                                                                "timeout": 2500}))
            else:
                if ("entity", (target["id"],)) in self.deferred_targets:
                    continue
                step = SkillStep("pick_up", item, "move_to", {"entity_id": target["id"]})
                if (not self.allowed(step) or (self.feet and cell[1] < self.feet[1])) and target["distance"] <= 6:
                    if access := self.terrain_route("open_food_access", item, [destination]):
                        return access
            if self.allowed(step) and not any(row.get("action") == step.action and row.get("args") == step.args
                                              and row.get("error") for row in self.recent[-4:]):
                return step
        if self.counts.get("chicken") and not any(
                row.get("action") == "use_item" and row.get("args") == {"item": "chicken"} and row.get("error")
                for row in self.recent[-4:]):
            return SkillStep("recover_health", "chicken", "use_item", {"item": "chicken"})
        for target, item in distant:
            if target["distance"] <= 8 or scan_args[-1] in scanned:
                if step := self.approach_food(target, item):
                    return step
        for types, extra in ((list(FOOD_CROPS), {"mature": True}), (["melon"], {})):
            args = {"types": types, "radius": 24, "limit": 16, **extra}
            if (tuple(types), args["radius"]) not in self.surveys and not any(
                    row.get("action") == "find_blocks" and row.get("args") == args for row in self.recent):
                return SkillStep("seek_food", "crops", "find_blocks", args)
        for args in scan_args:
            if args not in scanned:
                return SkillStep("seek_food", "animals", "get_entities", args)
        return None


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
        self.deadline, self.model_calls, self.last_info = None, 0, {}
        self.reset_recovery()

    def reset_recovery(self):
        self.health_recovery = None
        self.last_recovery_origin = None
        self.ranged_attacker = None

    def ranged_threat(self, skills):
        now = self.clock()
        if (identity := projectile_attacker(skills.world)) is not None:
            self.ranged_attacker = (identity, now + 6)
        if not self.ranged_attacker or self.ranged_attacker[1] <= now:
            self.ranged_attacker = None
            return None
        pos = skills.world["status"].get("pos")
        for target in rank_targets(skills.world, ["hostile"], radius=PROJECTILE_RANGE, limit=40):
            if (target["id"] == self.ranged_attacker[0]
                    and not has_cover(pos, target["pos"], skills.waypoint_blocks)):
                return target
        return None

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
        ranged = self.ranged_threat(skills)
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
        if danger := skills.ground_danger():
            if step := skills.leave_hazard(danger):
                return self._choose(goal, [(Task(objective, "leave_hazard", [step]), step)], False, skills.recent)
            self.last_info = {"source": "skill", "objective": objective, "subtask": "leave_hazard",
                              "model_calls": self.model_calls}
            raise PlanBlocked(f"No verified way off damaging terrain ({danger})")
        if defense := skills.defend(threat, hostiles, ranged=ranged):
            task = Task(objective, "defend", defense)
            return self._choose(goal, [(task, step) for step in defense], False, skills.recent)
        if ranged:
            self.last_info = {"source": "skill", "objective": objective, "subtask": "defend",
                              "model_calls": self.model_calls}
            raise PlanBlocked("No verified retreat from the ranged attacker",
                              details={"reason": "ranged_retreat_blocked", "attacker": ranged["id"],
                                       "position": ranged["pos"]})
        if food := self.recover_health(skills, objective, threat):
            return self._choose(goal, [(Task(objective, "recover_health", [food]), food)], False, skills.recent)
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

    def recover_health(self, skills, objective, threat):
        status = skills.world["status"]
        health, hunger = status.get("health"), status.get("food")
        if type(health) not in (int, float):
            return None
        if health >= RECOVERED_HEALTH:
            self.health_recovery = None
            return None
        low_hunger = type(hunger) in (int, float) and hunger < REGENERATION_FOOD
        if self.health_recovery is None and health > CRITICAL_HEALTH and not low_hunger:
            return None
        now = self.clock()
        if self.health_recovery is None or health > self.health_recovery["best"]:
            self.health_recovery = {"best": health, "since": now, "rest": None}
        recovery = self.health_recovery
        blocker = "No safe food in range"
        details = None
        if now - recovery["since"] >= 60:
            blocker = "Health did not recover during the food search"
        elif threat:
            blocker = "A nearby hostile blocks safe recovery"
        else:
            rejected = {row.get("args", {}).get("item") for row in skills.recent[-4:]
                        if row.get("action") == "use_item" and row.get("error")}
            if item := food_to_eat(skills.counts, hunger, health, rejected):
                return SkillStep("recover_health", item, "use_item", {"item": item})
            if type(hunger) in (int, float) and hunger >= REGENERATION_FOOD:
                if recovery["rest"] is None:
                    recovery["rest"] = now
                if now - recovery["rest"] < 15:
                    return SkillStep("recover_health", "regeneration", "wait", {"seconds": 2})
                blocker = "Hunger is sufficient, but health did not regenerate"
            else:
                recovery["rest"] = None
                if step := skills.seek_food():
                    return step
                if skills.food_candidates:
                    blocker = "Food was observed but no safe route was found"
                    details = {"reason": "food_unreachable", "targets": skills.food_candidates}
        self.last_info = {"source": "skill", "objective": objective, "subtask": "recover_health",
                          "model_calls": self.model_calls}
        raise PlanBlocked(f"{blocker} (health={health:g}, food={hunger})", details=details)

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
                                "action": step.action,
                                "position": ([step.args["x"], step.args["z"]] if step.args.get("scout") and "x" in step.args
                                             else step.args.get("pos") or step.args.get("land_at") or step.args.get("place_at")),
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
        if step.log is not None:
            self.last_info["log"] = step.log
            if step.stance:
                self.last_info["log_stance"] = step.stance
        if step.route:
            self.last_info["ore_route" if step.ore is not None else "log_route"] = step.route
        return step.decision()

    def record_effect(self, decision, execution):
        verification = execution.get("verification", {})
        if (execution["status"] == "success" and verification.get("verified")
                and verification.get("kind") in {"dig", "inventory_gain", "block_placed", "window_ops"}
                and self.last_info.get("skill") and self.last_info.get("target")):
            self.memory.add(self.last_info["skill"], self.last_info["target"], decision["action"])
