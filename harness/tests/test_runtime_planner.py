"""固定任务的模型调用次数、网络超时和技能回退测试。"""
import json
import tempfile
import time
from threading import Event
from pathlib import Path
from unittest import TestCase

from mcagent.perception import observe_world
from mcagent.planner import StrategyPlanner
from mcagent.runner import FakeAPI, Runner
from mcagent.runtime_planner import PlanningInterrupted, RuntimePlanner, decide_with_safety
from mcagent.skills.crafting import WorkbenchSkill


class Model:
    timeout = 90
    model = "synthetic-model"
    api_key = "synthetic-model-key"

    def __init__(self, api, *, fail=False):
        self.api, self.fail, self.calls = api, fail, 0
        self.timeouts = []

    def decide(self, observation):
        self.calls += 1
        self.timeouts.append(self.timeout)
        if self.fail:
            raise RuntimeError("LLM request timed out: synthetic-model-key")
        return {"reason": "模型首次选择原木", "action": "dig",
                "args": {"pos": self.api.wood_pos, "collect": True}}


class RuntimePlannerTest(TestCase):
    def test_iron_advancement_requires_verified_mining_and_furnace_actions(self):
        goal = "minecraft:story/smelt_iron"

        class FurnaceAPI(FakeAPI):
            ore = [2, 64, 0]
            furnace = [1, 64, 0]

            def __init__(self):
                super().__init__()
                self.items.update(stone_pickaxe=1, coal=1)
                self.blocks = {"iron_ore": self.ore, "furnace": self.furnace}
                self.slots = {"input": [], "fuel": [], "output": []}
                self.requests = []
                self.burning_views = 0
                self.advancement_reads_after_take = 0

            def view(self):
                return {"window": "furnace", "sections": {k: list(v) for k, v in self.slots.items()},
                        "info": {"burning": bool(self.slots["input"] and self.slots["fuel"])}}

            def observe(self, name, args=None):
                if name == "find_blocks":
                    types = args.get("types", self.blocks)
                    return {"blocks": [{"name": block, "pos": pos, "dist": pos[0]}
                                       for block, pos in self.blocks.items() if block in types]}
                if name == "get_block":
                    block = next((block for block, pos in self.blocks.items() if pos == args["pos"]), "air")
                    return {"pos": args["pos"], "name": block}
                if name == "window/view":
                    if self.view()["info"]["burning"]:
                        self.burning_views += 1
                        if self.burning_views == 2:
                            self.slots.update(input=[], fuel=[], output=[{"name": "iron_ingot", "count": 1}])
                    return self.view()
                if name == "advancements" and self.items.get("iron_ingot"):
                    self.advancement_reads_after_take += 1
                    status = "completed" if self.advancement_reads_after_take > 1 else "not_started"
                    return {"advancements": [{"id": goal, "status": status}]}
                return super().observe(name, args)

            def act(self, name, args):
                self.requests.append((name, args))
                if name == "dig":
                    del self.blocks["iron_ore"]
                    self.items["raw_iron"] += 1
                    return {"dug": "iron_ore", "gained": {"raw_iron": 1}}
                if name == "window/act":
                    done = []
                    for op in args["ops"]:
                        item, count = op["item"], op["count"]
                        if op["op"] == "put":
                            self.items[item] -= count
                            self.slots[op["to"]].append({"name": item, "count": count})
                            done.append({"op": "put", "put": item, "count": count, "to": op["to"]})
                        else:
                            self.slots[op["from"]].pop()
                            self.items[item] += count
                            done.append({"op": "take", "took": {item: count}, "from": op["from"]})
                    return {"done": done, "window": self.view()}
                return super().act(name, args)

        api = FurnaceAPI()
        model = Model(api)
        planner = RuntimePlanner(model, skill=StrategyPlanner(api=api))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.jsonl"
            outcome = Runner(api, planner, goal_advancement=goal, sleep=lambda _: None,
                             max_steps=12, log_file=path).run()
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        traces = [row for row in rows if row["type"] == "trace"]
        self.assertEqual(outcome, "complete",
                         [(row["decision"], row["error"]) for row in traces])
        self.assertEqual(rows[-1]["goal_advancement"], goal)
        self.assertEqual(model.calls, 0)
        self.assertGreaterEqual(api.advancement_reads_after_take, 2)
        self.assertEqual([name for name, _ in api.requests], ["dig", "window/act", "window/act"])
        self.assertEqual(api.requests[0][1], {"pos": api.ore, "collect": True})
        self.assertEqual([args for _, args in api.requests[1:]], [
            {"target": {"pos": api.furnace}, "ops": [
                {"op": "put", "item": "raw_iron", "count": 1, "to": "input"},
                {"op": "put", "item": "coal", "count": 1, "to": "fuel"}]},
            {"target": {"pos": api.furnace}, "ops": [
                {"op": "take", "from": "output", "item": "iron_ingot", "count": 1}]},
        ])
        executed_writes = [row["execution"]["verification"] for row in traces
                           if row["decision"]["action"] in {"dig", "window/act"}]
        self.assertEqual([entry["kind"] for entry in executed_writes], ["dig", "window_ops", "window_ops"])
        self.assertTrue(all(entry["verified"] for entry in executed_writes))

    def test_three_action_workbench_task_only_calls_model_once(self):
        api = FakeAPI()
        model = Model(api)
        planner = RuntimePlanner(model, skill=WorkbenchSkill())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.jsonl"
            self.assertEqual(Runner(api, planner, log_file=path).run(), "complete")
            traces = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                      if json.loads(line)["type"] == "trace"]
        # The skill answers every step, so the model is never consulted.
        self.assertEqual(model.calls, 0)
        self.assertEqual(api.actions, ["dig", "craft", "craft"])
        self.assertEqual([row["planning"]["source"] for row in traces],
                         ["skill", "skill", "skill"])
        self.assertEqual(model.timeout, 90)
        self.assertEqual(planner.model, "synthetic-model")

    def test_model_timeout_falls_back_to_skill_without_more_model_calls(self):
        api = FakeAPI()
        model = Model(api, fail=True)
        planner = RuntimePlanner(model, skill=WorkbenchSkill())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.jsonl"
            self.assertEqual(Runner(api, planner, log_file=path).run(), "complete")
            raw = path.read_text(encoding="utf-8")
            traces = [json.loads(line) for line in raw.splitlines() if json.loads(line)["type"] == "trace"]
        # With a skill attached the model is not even tried.
        self.assertEqual(model.calls, 0)
        self.assertEqual(traces[0]["planning"]["source"], "skill")
        self.assertNotIn("synthetic-model-key", raw)

    def test_network_timeout_is_capped_by_remaining_task_budget(self):
        api, now = FakeAPI(), [10]
        model = Model(api)
        planner = RuntimePlanner(model, clock=lambda: now[0])
        planner.set_deadline(12)
        planner.decide({})
        self.assertEqual(model.timeouts, [2])
        self.assertEqual(model.timeout, 90)
        planner.set_deadline(9)
        with self.assertRaises(RuntimeError):
            planner.decide({})
        self.assertEqual(model.calls, 1)

    def test_diagnostic_mode_remains_model_driven_with_per_call_limit(self):
        api = FakeAPI()
        model = Model(api)
        planner = RuntimePlanner(model, model_timeout=3)
        planner.decide({})
        planner.decide({})
        self.assertEqual(model.calls, 2)
        self.assertEqual(model.timeouts, [3, 3])

    def test_failure_target_cooldown_selects_another_observed_log(self):
        now = [0]
        skill = WorkbenchSkill(clock=lambda: now[0])
        observation = {"world": {"status": {"dimension": "overworld"},
                                   "inventory": {"counts": {}}, "candidates": [
                                       {"name": "oak_log", "pos": [2, 64, 0], "dig": {"pos": [2, 64, 0], "collect": True}},
                                       {"name": "birch_log", "pos": [4, 64, 0], "dig": {"pos": [4, 64, 0], "collect": True}}]},
                       "recent": [{"step": 1, "action": "dig", "args": {"pos": [2, 64, 0]},
                                   "error": {"code": "stalled"}}]}
        self.assertEqual(skill.decide(observation)["args"]["pos"], [4, 64, 0])
        now[0] = 31
        self.assertEqual(skill.decide(observation)["args"]["pos"], [2, 64, 0])

    def test_owned_materials_are_used_before_any_more_harvesting(self):
        skill = WorkbenchSkill()
        observation = {"world": {"inventory": {"counts": {"birch_log": 2}}}}
        self.assertEqual(skill.decide(observation)["args"], {"item": "birch_planks", "count": 4})
        observation["world"]["inventory"]["counts"] = {"birch_planks": 4}
        self.assertEqual(skill.decide(observation)["args"], {"item": "crafting_table", "count": 1})

    def test_hybrid_planning_does_not_bypass_hurt_stop(self):
        class HurtAPI(FakeAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status" and self.actions:
                    result["health"] = 9
                return result

            def act(self, name, args):
                return {**super().act(name, args), "interrupted_by": "hurt"}
        api = HurtAPI()
        model = Model(api)
        planner = RuntimePlanner(model, skill=WorkbenchSkill())
        with tempfile.TemporaryDirectory() as directory:
            outcome = Runner(api, planner, log_file=Path(directory) / "trace.jsonl").run()
        self.assertEqual(outcome, "hurt_emergency")
        self.assertEqual(api.actions, ["dig"])
        self.assertEqual(model.calls, 0)

    def test_invalid_timeout_is_refused(self):
        for value in (0, -1, True, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                RuntimePlanner(Model(FakeAPI()), model_timeout=value)

    def test_waiting_for_normal_model_response_has_safety_checks_without_short_timeout(self):
        release, finished = Event(), Event()
        class WaitingModel:
            def decide(self, observation):
                try:
                    release.wait(2)
                    return {"action": "wait", "args": {"seconds": 1}}
                finally:
                    finished.set()
        polls = []
        def safe_check():
            polls.append(True)
            release.set()
        try:
            result = decide_with_safety(WaitingModel(), {}, deadline=time.monotonic() + 3,
                                        clock=time.monotonic, check_safety=safe_check, poll_interval=0.01)
            self.assertEqual(result["action"], "wait")
            self.assertTrue(polls)
        finally:
            release.set()
            self.assertTrue(finished.wait(1))

    def test_safety_failure_abandons_response_without_starting_another_model_call(self):
        release, finished = Event(), Event()
        class WaitingModel:
            calls = 0
            def decide(self, observation):
                self.calls += 1
                try:
                    release.wait(2)
                    return {"action": "craft", "args": {"item": "crafting_table"}}
                finally:
                    finished.set()
        model = WaitingModel()
        def failed_check():
            from mcagent.api import TransportError
            raise TransportError("安全轮询不可用")
        try:
            with self.assertRaises(PlanningInterrupted) as error:
                decide_with_safety(model, {}, deadline=time.monotonic() + 3, clock=time.monotonic,
                                   check_safety=failed_check, poll_interval=0.01)
            self.assertEqual(error.exception.reason, "safety_unavailable")
            self.assertFalse(finished.is_set())
            self.assertEqual(model.calls, 1)
        finally:
            release.set()
            self.assertTrue(finished.wait(1))

    def test_total_task_budget_can_stop_waiting_for_model(self):
        release, finished = Event(), Event()
        class WaitingModel:
            def decide(self, observation):
                try:
                    release.wait(2)
                    return {"action": "wait", "args": {}}
                finally:
                    finished.set()
        try:
            with self.assertRaises(PlanningInterrupted) as error:
                decide_with_safety(WaitingModel(), {}, deadline=time.monotonic() + 0.02,
                                   clock=time.monotonic, check_safety=lambda: None, poll_interval=0.01)
            self.assertEqual(error.exception.reason, "time_budget")
            self.assertFalse(finished.is_set())
        finally:
            release.set()
            self.assertTrue(finished.wait(1))
