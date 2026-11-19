"""Select a task from server progress, then execute one step of a registered skill."""
from __future__ import annotations

import time
from dataclasses import dataclass
from math import floor

from . import advancements, task_graph
from .api import valid_position
from .exploration import rank_targets
from .recovery import local_route, spatial_attempt
from .skills.memory import SkillMemory
from .skills.mining import ORE_APPROACH_TIMEOUT_MS, ORE_MATERIALS, failed_ore_route, in_blocked_vein
from .skills.navigation import can_descend, chunk_at, descent_step, return_step, scout_destinations
from .skills.smelting import smelt
from .skills.swimming import in_water, swim_control
from .skills.workstations import WORKSTATION_REACH, failed_crafting_table, placement, stations, within_reach


class PlanBlocked(RuntimeError):
    """The current observations contain no actionable next step."""


@dataclass(frozen=True)
class SkillStep:
    skill: str
    target: str
    action: str
    args: dict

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
        self.surveyed_chunks = {tuple(cell) for cell in observation.get("surveyed_chunks", [])}
        self.survey_chunk = chunk_at(pos) if self.feet else None
        self.blocked = {(action, tuple(pos), reach)
                        for action, pos, reach in observation.get("exhausted_targets", [])}
        self.blocked.update(spatial_attempt(row) for row in self.recent
                            if row.get("action") in {"dig", "move_to"}
                            and (not local_route(row)
                                 or tuple(row.get("route_origin") or self.feet or ()) == self.feet)
                            and (row.get("error") or {}).get("code") in ROUTE_FAILURES)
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
            action = placement(self.world, name, self.recent)
            if action:
                step = SkillStep("prepare_station", name, *action)
                if self.allowed(step):
                    return [step]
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
            if not all(task_graph.count_of(self.counts, item) >= amount for item, amount in recipe["inputs"].items()):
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
        pickup, reachable, approaches, lower_drops, blocked_ores = [], [], [], [], []
        failed = self.failed_ore_routes.get(item, ())
        targets = rank_targets(self.world, [*types, "item"], limit=40)
        if self.feet:
            x, y, z = self.feet
            targets.sort(key=lambda t: t["kind"] == "block" and t["pos"][0] == x
                         and t["pos"][2] == z and t["pos"][1] < y)
        for target in targets:
            if target["kind"] == "entity":
                label = target.get("item") or ""
                product, separator, number = label.rpartition("x")
                if separator and number.isdecimal():
                    label = product
                if label not in (types if resource == "log" else (item,)):
                    continue
                step = SkillStep("pick_up", label, "move_to", {"entity_id": target["id"]})
                if can_descend(self.feet, target["pos"]) and (
                        target["pos"][1] <= self.feet[1] - 2 or not self.allowed(step)):
                    lower_drops.append(target["pos"])
                    choices = approaches
                else:
                    choices = pickup if target["distance"] <= 6 else approaches
            elif "dig" not in target:
                continue
            elif target["distance"] <= RESOURCE_REACH:
                expected = target["name"] if resource == "log" else item
                step = SkillStep("collect", expected, "dig", {**target["dig"], "expected_item": expected})
                choices = reachable
            elif item in ORE_MATERIALS and in_blocked_vein(target["pos"], failed):
                blocked_ores.append(target["pos"])
                continue
            else:
                args = {"pos": target["pos"], "range": 1, "arrive_within": RESOURCE_REACH}
                if item in ORE_MATERIALS:
                    args["timeout"] = ORE_APPROACH_TIMEOUT_MS
                step = SkillStep("approach_resource", item, "move_to", args)
                choices = approaches
            if self.allowed(step):
                choices.append(step)
        if pickup or reachable:
            return (pickup or reachable)[:6]
        if lower_drops and (step := self.terrain_route("open_item_access", item, lower_drops)):
            return [step]
        if blocked_ores and (step := self.terrain_route("open_ore_access", item, blocked_ores)):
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
        return self.scout(item)

    def terrain_route(self, skill, item, destinations):
        if not self.feet or self.world["status"].get("on_ground") is False:
            return None
        blocks = {tuple(block["pos"]): block for block in rank_targets(
            self.world, radius=4, include_open_cells=True, limit=256) if block["kind"] == "block"}
        failed_probes = {tuple(row["args"]["pos"]) for row in self.recent
                         if row.get("action") == "get_block" and row.get("error")
                         and valid_position(row.get("args", {}).get("pos"), block=True)}

        def allowed(action, args):
            if action == "get_block" and tuple(args["pos"]) in failed_probes:
                return False
            return self.allowed(SkillStep(skill, item, action, args))

        step_toward = return_step if skill == "backtrack" else descent_step
        for destination in destinations:
            action = step_toward(self.feet, destination, blocks, self.counts, allowed)
            if action:
                return SkillStep(skill, item, *action)
        return None

    def scout(self, item):
        pos = self.world["status"].get("pos")
        if not valid_position(pos):
            return []
        destinations = scout_destinations(pos)
        steps = [SkillStep("scout", item, "move_to", {"x": x, "z": z, "range": 2,
                                                    "arrive_within": 3, "scout": True})
                 for x, z in destinations if chunk_at((x, 0, z)) not in self.surveyed_chunks]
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
        self.deadline, self.model_calls, self.last_info = None, 0, {}

    @property
    def model(self):
        return getattr(self.model_client, "model", None)

    def set_deadline(self, deadline):
        self.deadline = deadline

    def decide(self, observation, *, request_model=False):
        skills = SkillLibrary(observation)
        goal = observation.get("goal_advancement") or self.goal_item
        if in_water(skills.world["status"]):
            swim = swim_control(skills.world, skills.recent, observation.get("last_dry_pos"))
            objective = goal or self.active_objective or "exploration"
            if swim:
                target, args = swim
                step = SkillStep("leave_water", target, "control", args)
                return self._choose(goal, [(Task(objective, "leave_water", [step]), step)], False, skills.recent)
            self.last_info = {"source": "skill", "objective": objective, "subtask": "leave_water",
                              "model_calls": self.model_calls}
            raise PlanBlocked("No direction made progress out of the water")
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

    def _choose(self, goal, candidates, consult, recent):
        started = self.clock()
        selected = 0
        source = "skill"
        if consult and self.model_client is not None and len(candidates) > 1:
            remaining = self.deadline - started if self.deadline is not None else float("inf")
            if remaining > 0:
                timeout = min(self.model_client.timeout, self.model_timeout or float("inf"), remaining)
                self.model_calls += 1
                try:
                    feedback = [{"action": row.get("action"), "error": (row.get("error") or {}).get("code")}
                                for row in recent[-4:]]
                    options = [{"id": i, "objective": task.objective, "subtask": task.subtask,
                                "skill": step.skill, "target": step.target,
                                "position": ([step.args["x"], step.args["z"]] if step.args.get("scout")
                                             else step.args.get("pos")),
                                "verified_uses": self.memory.count(step.skill, step.target, step.action)}
                               for i, (task, step) in enumerate(candidates)]
                    index = self.model_client.choose_skill(
                        {"objective": goal, "recent": feedback}, options, timeout=timeout)
                    if type(index) is int and 0 <= index < len(candidates):
                        selected, source = index, "model_skill"
                except (RuntimeError, ValueError, TimeoutError):
                    source = "skill_fallback"
        task, step = candidates[selected]
        self.active_objective = task.objective
        self.last_info = {"source": source, "objective": task.objective, "subtask": task.subtask,
                          "skill": step.skill, "target": step.target,
                          "verified_uses": self.memory.count(step.skill, step.target, step.action),
                          "model_calls": self.model_calls,
                          "elapsed_ms": round((self.clock() - started) * 1000, 3)}
        return step.decision()

    def record_effect(self, decision, execution):
        verification = execution.get("verification", {})
        if (execution["status"] == "success" and verification.get("verified")
                and verification.get("kind") in {"dig", "inventory_gain", "block_placed", "window_ops"}
                and self.last_info.get("skill") and self.last_info.get("target")):
            self.memory.add(self.last_info["skill"], self.last_info["target"], decision["action"])
