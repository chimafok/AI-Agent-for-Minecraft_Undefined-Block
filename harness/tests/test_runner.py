"""正式 Runner 的恢复、预算、日志和未知动作隔离测试。"""
import json
import tempfile
from contextlib import redirect_stdout
from io import BytesIO, TextIOWrapper
from pathlib import Path
from unittest import TestCase

from mcagent.api import MinecraftError, TransportError
from mcagent.executor import Executor
from mcagent.runner import FakeAPI, Runner, ScriptedPlanner, show_progress


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ConstantPlanner:
    def __init__(self, action="craft", args=None):
        self.calls = 0
        self.action, self.args = action, args or {"item": "crafting_table", "count": 1}

    def decide(self, observation):
        self.calls += 1
        return {"reason": "恢复测试", "action": self.action, "args": self.args}


class RunnerTest(TestCase):
    def run_case(self, api=None, planner=None, **kwargs):
        api, planner = api or FakeAPI(), planner or ScriptedPlanner()
        clock = Clock()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.jsonl"
            executor = Executor(api, clock=clock, sleep=clock.sleep, verification_interval=0)
            runner = Runner(api, planner, log_file=path, clock=clock, sleep=clock.sleep,
                            executor=executor, **kwargs)
            outcome = runner.run()
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return outcome, rows, runner

    def test_real_runner_records_pre_action_observation_and_verified_result(self):
        outcome, rows, runner = self.run_case()
        self.assertEqual(outcome, "complete")
        traces = [row for row in rows if row["type"] == "trace"]
        self.assertEqual([row["decision"]["action"] for row in traces], ["dig", "craft", "craft"])
        self.assertEqual(traces[0]["observation"]["world"]["inventory"]["counts"], {})
        self.assertEqual(traces[0]["execution"]["verification"]["after"], {"oak_log": 1})
        self.assertTrue(all(row["execution"]["verification"]["verified"] for row in traces))
        self.assertNotIn("observations", traces[0]["observation"]["world"])
        self.assertTrue(runner.world["observations"])

    def test_transient_required_observation_failure_recovers(self):
        class FlakyAPI(FakeAPI):
            failures = 1
            def observe(self, name, args=None):
                if name == "status" and self.failures:
                    self.failures -= 1
                    raise TransportError("短暂断线")
                return super().observe(name, args)
        outcome, rows, _ = self.run_case(FlakyAPI())
        self.assertEqual(outcome, "complete")
        self.assertEqual(rows[0]["type"], "observation_error")
        self.assertTrue(any(row["type"] == "recovery" for row in rows))

    def test_dead_bot_stops_without_planning_or_acting(self):
        class DeadAPI(FakeAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["alive"] = False
                return result
        api, planner = DeadAPI(), ConstantPlanner()
        outcome, rows, _ = self.run_case(api, planner)
        self.assertEqual(outcome, "dead")
        self.assertEqual(planner.calls, 0)
        self.assertEqual(api.actions, [])
        self.assertEqual(rows[-1]["why"], "dead")

    def test_unready_and_busy_states_have_recovery_limits(self):
        for field, value in (("ready", False), ("busy", "dig")):
            class WaitingAPI(FakeAPI):
                def observe(self, name, args=None):
                    result = super().observe(name, args)
                    if name == "status":
                        result[field] = value
                    return result
            with self.subTest(field=field):
                api, planner = WaitingAPI(), ConstantPlanner()
                outcome, _, _ = self.run_case(api, planner, max_steps=20)
                self.assertEqual(outcome, "recovery_exhausted")
                self.assertEqual(planner.calls, 0)
                self.assertEqual(api.actions, [])

    def test_missing_material_repeated_decision_is_stopped(self):
        api, planner = FakeAPI(), ConstantPlanner()
        outcome, rows, _ = self.run_case(api, planner)
        self.assertEqual(outcome, "recovery_exhausted")
        self.assertEqual(planner.calls, 3)
        self.assertEqual(api.actions, [])
        self.assertEqual([row["error"]["code"] for row in rows if row["type"] == "trace"], ["missing_ingredients"] * 3)

    def test_step_budget_is_checked_after_verified_action(self):
        outcome, rows, runner = self.run_case(max_steps=1)
        self.assertEqual(outcome, "step_budget")
        self.assertEqual(runner.api.actions, ["dig"])
        self.assertEqual(rows[-1]["why"], "step_budget")

    def test_recovery_wait_does_not_exceed_remaining_time(self):
        class BusyAPI(FakeAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["busy"] = "dig"
                return result
        outcome, rows, runner = self.run_case(BusyAPI(), max_seconds=0.5)
        self.assertEqual(outcome, "time_budget")
        self.assertEqual(runner.clock(), 0)
        self.assertEqual(rows[-1]["why"], "time_budget")

    def test_model_finishing_after_deadline_cannot_trigger_action(self):
        clock = Clock()
        class SlowPlanner(ConstantPlanner):
            def decide(self, observation):
                clock.now = 2
                return super().decide(observation)
        api = FakeAPI()
        api.items["oak_planks"] = 4
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner(api, SlowPlanner(), clock=clock, sleep=clock.sleep,
                            max_seconds=1, log_file=Path(directory) / "trace.jsonl")
            self.assertEqual(runner.run(), "time_budget")
        self.assertEqual(api.actions, [])

    def test_unknown_action_prevents_any_further_model_calls_and_writes(self):
        class UnknownAPI(FakeAPI):
            def act(self, name, args):
                self.actions.append(name)
                raise TransportError("动作响应丢失且库存没有变化")
        api, planner = UnknownAPI(), ConstantPlanner()
        api.items["oak_planks"] = 4
        outcome, rows, runner = self.run_case(api, planner, max_steps=10)
        self.assertEqual(outcome, "recovery_exhausted")
        self.assertEqual(api.actions, ["craft"])
        self.assertEqual(planner.calls, 1)
        self.assertTrue(runner.executor.has_pending)
        self.assertTrue(any(row["type"] == "reconciliation" for row in rows))

    def test_late_inventory_confirmation_completes_without_replaying(self):
        class LateReplyAPI(FakeAPI):
            remaining = None
            def act(self, name, args):
                self.actions.append(name)
                self.remaining = 3
                raise TransportError("响应丢失")
            def observe(self, name, args=None):
                if name == "inventory" and self.remaining is not None:
                    if self.remaining == 0:
                        self.items["oak_planks"] = 0
                        self.items["crafting_table"] = 1
                    else:
                        self.remaining -= 1
                return super().observe(name, args)
        api, planner = LateReplyAPI(), ConstantPlanner()
        api.items["oak_planks"] = 4
        outcome, rows, _ = self.run_case(api, planner, max_steps=2)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["craft"])
        self.assertEqual(planner.calls, 1)
        self.assertTrue(any(row["type"] == "reconciliation" and row["execution"]["status"] == "success" for row in rows))

    def test_model_errors_keep_credentials_out_of_jsonl(self):
        class SecretAPI(FakeAPI):
            token = "synthetic-minecraft-token"
        class BrokenPlanner:
            api_key = "synthetic-model-key"
            def decide(self, observation):
                raise RuntimeError("synthetic-model-key Bearer synthetic-minecraft-token")
        outcome, rows, _ = self.run_case(SecretAPI(), BrokenPlanner())
        self.assertEqual(outcome, "recovery_exhausted")
        serialized = json.dumps(rows)
        self.assertNotIn("synthetic-model-key", serialized)
        self.assertNotIn("synthetic-minecraft-token", serialized)

    def test_consecutive_failure_guard_has_priority(self):
        outcome, rows, _ = self.run_case(planner=ConstantPlanner(), max_failures=1)
        self.assertEqual(outcome, "failure_guard")
        self.assertEqual(rows[-1]["why"], "failure_guard")

    def test_keyboard_interrupt_is_recorded_and_propagated(self):
        class InterruptedPlanner:
            def decide(self, observation):
                raise KeyboardInterrupt
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.jsonl"
            runner = Runner(FakeAPI(), InterruptedPlanner(), log_file=path)
            with self.assertRaises(KeyboardInterrupt):
                runner.run()
            self.assertEqual(json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["why"], "interrupted")

    def test_goal_item_already_owned_keeps_original_completion_semantics(self):
        api, planner = FakeAPI(), ConstantPlanner()
        api.items["crafting_table"] = 1
        outcome, _, _ = self.run_case(api, planner)
        self.assertEqual(outcome, "complete")
        self.assertEqual(planner.calls, 0)
        self.assertEqual(api.actions, [])

    def test_simplified_chinese_progress_survives_legacy_windows_output_encoding(self):
        raw = BytesIO()
        output = TextIOWrapper(raw, encoding="cp950")
        with redirect_stdout(output):
            show_progress("decision", reason="执行实际动作并验证结果")
        output.flush()
        self.assertEqual(json.loads(raw.getvalue().decode("cp950"))["reason"], "执行实际动作并验证结果")
        output.detach()
