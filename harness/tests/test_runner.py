"""正式 Runner 的恢复、预算、日志和未知动作隔离测试。"""
import json
import tempfile
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO, TextIOWrapper
from math import dist
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from mcagent.api import MinecraftError, TransportError
from mcagent.executor import Executor
from mcagent.perception import record_observation
from mcagent.planner import StrategyPlanner
from mcagent.runner import FakeAPI, Runner, ScriptedPlanner, main, show_progress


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
    def run_case(self, api=None, planner=None, *, clock=None, **kwargs):
        api, planner = api or FakeAPI(), planner or ScriptedPlanner()
        clock = clock or Clock()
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

    def test_get_block_from_first_round_grounds_dig_on_next_round(self):
        class ProbeAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": []}
                if name == "get_block":
                    return {"name": "oak_log", "pos": args["pos"]}
                return super().observe(name, args)

        class ProbePlanner:
            def decide(self, observation):
                action = "get_block" if observation["step"] == 1 else "dig"
                return {"reason": "先观察后采集", "action": action, "args": {"pos": [2, 64, 0]}}

        api = ProbeAPI()
        outcome, rows, _ = self.run_case(api, ProbePlanner(), goal_item="oak_log", max_steps=2)
        self.assertEqual(outcome, "complete")
        traces = [row for row in rows if row["type"] == "trace"]
        self.assertEqual(api.actions, ["dig"])
        self.assertEqual(traces[0]["result"]["name"], "oak_log")
        self.assertEqual(traces[1]["observation"]["world"]["candidates"][0]["source"]["endpoint"], "get_block")

    def test_b_smelts_after_verified_partial_batch_with_large_window(self):
        class FurnaceAPI(FakeAPI):
            input = False
            output = False

            def window(self):
                return {"window": "furnace", "info": {"burning": False}, "inventory_text": "x" * 4000,
                        "sections": {"input": [{"name": "raw_iron", "count": 1}] if self.input else [],
                                     "output": [{"name": "iron_ingot", "count": 1}] if self.output else []}}

            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"name": "furnace", "pos": [1, 64, 0]}]}
                if name == "window/view":
                    return self.window()
                if name == "advancements" and self.items["iron_ingot"]:
                    return {"advancements": [{"id": "minecraft:story/smelt_iron"}]}
                return super().observe(name, args)

            def act(self, name, args):
                if name != "window/act":
                    return super().act(name, args)
                self.actions.append(args["ops"])
                op = args["ops"][0]
                if op.get("item") == "raw_iron":
                    self.items["raw_iron"] -= 1
                    self.input = True
                    raise MinecraftError("section_full", "燃料槽暂时不可用", {
                        "failed_op": 1, "done": [{"op": "put", "put": "raw_iron", "count": 1, "to": "input"}],
                        "window": self.window(),
                    })
                if op.get("item") == "coal":
                    self.items["coal"] -= 1
                    self.input, self.output = False, True
                    done = {"op": "put", "put": "coal", "count": 1, "to": "fuel"}
                else:
                    self.items["iron_ingot"] += 1
                    self.output = False
                    done = {"op": "take", "took": {"iron_ingot": 1}, "from": "output"}
                return {"done": [done], "window": self.window()}

        api = FurnaceAPI()
        api.items.update(raw_iron=1, coal=1)
        outcome, rows, runner = self.run_case(api, StrategyPlanner(), goal_advancement="minecraft:story/smelt_iron",
                                               max_steps=6)
        self.assertEqual(outcome, "complete")
        self.assertEqual([[op["item"] for op in ops] for ops in api.actions],
                         [["raw_iron", "coal"], ["coal"], ["iron_ingot"]])
        partial = next(row for row in rows if row.get("error", {}) and row["error"].get("code") == "window_partial")
        self.assertEqual(partial["execution"]["verification"]["verified_ops"], 1)
        self.assertFalse(runner.executor.has_pending)

    def test_advancement_cli_confirms_the_id_after_the_last_allowed_action(self):
        goal_advancement = "minecraft:story/upgrade_tools"

        class AdvancementAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "advancements":
                    if not self.actions:
                        return {"ready": True, "advancements": []}
                    return {"ready": True, "advancements": [{"id": goal_advancement, "status": "completed"}]}
                return super().observe(name, args)

        api = AdvancementAPI()
        with tempfile.TemporaryDirectory() as directory, patch("mcagent.runner.FakeAPI", return_value=api), \
                redirect_stdout(StringIO()):
            path = Path(directory) / "trace.jsonl"
            exit_code = main(["--offline-demo", "--goal-advancement", goal_advancement, "--max-steps", "1",
                              "--log", str(path)])
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(exit_code, 0)
        self.assertEqual(api.actions, ["dig"])
        self.assertEqual(rows[0]["observation"]["goal_advancement"], goal_advancement)
        self.assertEqual(rows[-1]["type"], "complete")
        self.assertEqual(rows[-1]["goal_advancement"], goal_advancement)

    def test_advancement_uses_the_full_completed_list_and_ignores_unready_and_in_progress(self):
        goal_advancement = "minecraft:story/upgrade_tools"

        class AdvancementAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "advancements":
                    return self.progress
                return super().observe(name, args)

        for ready, status, expected in ((True, "completed", "complete"), (False, "completed", "step_budget"),
                                        (True, "in_progress", "step_budget")):
            with self.subTest(ready=ready, status=status):
                api = AdvancementAPI()
                api.items["crafting_table"] = 1
                entries = [{"id": goal_advancement, "status": status}]
                entries.extend({"id": f"minecraft:story/other_{n}", "status": "completed"} for n in range(70))
                api.progress = {"ready": ready, "advancements": entries}
                outcome, rows, _ = self.run_case(api, goal_advancement=goal_advancement, max_steps=1)
                self.assertEqual(outcome, expected)
                if expected == "complete":
                    self.assertEqual(api.actions, [])
                    self.assertEqual(rows[-1]["goal_advancement"], goal_advancement)

    def test_partial_dig_does_not_stop_and_model_gets_verified_dig_evidence(self):
        class HitBlockAPI(FakeAPI):
            def act(self, name, args):
                if name == "dig":
                    self.actions.append(name)
                    self.has_wood = False
                    return {"dug": "oak_log", "gained": {}}
                return super().act(name, args)

        class PickupPlanner:
            def decide(self, observation):
                if observation["step"] == 1:
                    return {"action": "dig", "args": {"pos": [2, 64, 0], "collect": True}}
                self.last = observation["recent"][-1]
                return {"action": "get_entities", "args": {"types": ["item"]}}

        planner, api = PickupPlanner(), HitBlockAPI()
        outcome, _, _ = self.run_case(api, planner, max_steps=2)
        self.assertEqual(outcome, "step_budget")
        self.assertEqual(api.actions, ["dig"])
        self.assertEqual(planner.last["error"]["code"], "pickup_pending")
        self.assertEqual(planner.last["verified_dig"]["collected"], {})

    def test_wider_search_proof_grounds_movement_in_the_next_round(self):
        class SearchAPI(FakeAPI):
            pos = [0, 64, 0]
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["pos"] = self.pos
                if name == "find_blocks" and dist(self.pos, self.wood_pos) > args["radius"]:
                    result["blocks"] = []
                return result

            def act(self, name, args):
                if name == "move_to":
                    self.actions.append(name)
                    self.pos = [23, 68, 0]
                    return {"pos": self.pos}
                return super().act(name, args)

        class SearchAndMove(ScriptedPlanner):
            def decide(self, observation):
                if observation["step"] == 1:
                    return {"action": "find_blocks", "args": {"types": ["oak_log"], "radius": 32, "limit": 5}}
                if observation["step"] == 2:
                    block = next(b for b in observation["world"]["candidates"] if b["name"] == "oak_log")
                    return {"action": "move_to", "args": {"pos": block["pos"], "range": 2}}
                inventory = observation["world"]["inventory"]["counts"]
                if not inventory:
                    block = next(b for b in observation["world"]["candidates"] if b["name"] == "oak_log")
                    return {"action": "dig", "args": block["dig"]}
                return super().decide(observation)

        api = SearchAPI()
        api.wood_pos = [24, 68, 0]
        outcome, rows, _ = self.run_case(api, SearchAndMove())
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["move_to", "dig", "craft", "craft"])
        move = next(row for row in rows if (row.get("decision") or {}).get("action") == "move_to")
        self.assertTrue(move["execution"]["verification"]["verified"])

    def test_carried_search_proof_uses_original_time_and_yields_to_new_world_state(self):
        api = FakeAPI()
        runner = Runner(api, ScriptedPlanner())
        runner.observe(1)
        remote_pos = [24, 68, 0]
        original_stamp = datetime.now(timezone.utc) - timedelta(seconds=3)
        source = record_observation(runner.world, "find_blocks", {"blocks": [{"name": "birch_log", "pos": remote_pos}]},
                                    args={"types": ["birch_log"], "radius": 32}, observed_at=original_stamp)
        previous = runner.world
        runner.observe(2)
        proof = runner.world["observations"][source["observation_id"]]
        self.assertEqual(proof, previous["observations"][source["observation_id"]])
        self.assertEqual(proof["observed_at"], original_stamp.isoformat())

        for case in ("expired", "other_dimension", "newer_block", "invalidated"):
            with self.subTest(case=case):
                runner.world = previous
                api.wood_pos = [2, 64, 0]
                if case == "newer_block":
                    api.wood_pos = remote_pos
                original_observe = api.observe

                def observe(name, args=None):
                    result = original_observe(name, args)
                    if name == "status" and case == "other_dimension":
                        result["dimension"] = "the_nether"
                    return result

                if case == "invalidated":
                    next(b for b in previous["blocks"] if b["pos"] == remote_pos)["invalidated"] = "consumed"
                now = original_stamp + timedelta(seconds=31 if case == "expired" else 4)
                with patch.object(api, "observe", side_effect=observe), patch("mcagent.runner.datetime", wraps=datetime) as mocked:
                    mocked.now.return_value = now
                    snapshot = runner.observe(3)
                at_target = [b["name"] for b in snapshot["world"]["candidates"] if b["pos"] == remote_pos]
                self.assertEqual(at_target, ["oak_log"] if case == "newer_block" else [])
                self.assertNotIn(source["observation_id"], runner.world["observations"])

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

    def test_spatial_failure_after_recovery_window_replans_and_skips_same_target_request(self):
        clock = Clock()

        class StuckAPI(FakeAPI):
            def act(self, name, args):
                if name == "move_to":
                    self.actions.append(name)
                    return {"pos": self.wood_pos}
                return super().act(name, args)

        class AlternatePlanner(ScriptedPlanner):
            def decide(self, observation):
                step = observation["step"]
                if step == 2:
                    clock.sleep(76)
                if step <= 2:
                    return {"action": "move_to", "args": {"pos": [2, 64, 0], "range": 0.5}}
                if step == 3:
                    self.failed_attempt = observation["recent"][-1]
                    return {"action": "move_to", "args": {"x": 2, "y": 64, "z": 0, "range": 0.5}}
                return super().decide(observation)

        api, planner = StuckAPI(), AlternatePlanner()
        outcome, rows, _ = self.run_case(api, planner, clock=clock, max_seconds=120)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["move_to", "move_to", "dig", "craft", "craft"])
        self.assertEqual(planner.failed_attempt["error"]["code"], "postcondition_failed")
        self.assertEqual(planner.failed_attempt["recovery"]["reason"], "target_attempt_exhausted")
        skipped = next(row for row in rows if (row.get("error") or {}).get("code") == "target_attempt_exhausted")
        self.assertTrue(skipped["execution"]["skipped"])

    def test_unknown_movement_keeps_the_pending_barrier_after_recovery_exhaustion(self):
        class UnknownMoveAPI(FakeAPI):
            def act(self, name, args):
                self.actions.append(name)
                raise TransportError("原移动响应丢失")

        api = UnknownMoveAPI()
        planner = ConstantPlanner("move_to", {"pos": api.wood_pos, "range": 0.5})
        outcome, rows, runner = self.run_case(api, planner, recovery_max_attempts=1)
        self.assertEqual(outcome, "recovery_exhausted")
        self.assertTrue(runner.executor.has_pending)
        self.assertEqual(api.actions, ["move_to"])
        self.assertEqual(planner.calls, 1)
        self.assertEqual(rows[-1]["why"], "recovery_exhausted")

    def test_planner_repeating_exhausted_target_hits_existing_failure_limit(self):
        class StalledAPI(FakeAPI):
            def act(self, name, args):
                self.actions.append(name)
                raise MinecraftError("path_not_found", "目标无法到达")

        api = StalledAPI()
        planner = ConstantPlanner("move_to", {"pos": api.wood_pos, "range": 0.5})
        outcome, _, _ = self.run_case(api, planner, recovery_max_attempts=1, max_failures=3)
        self.assertEqual(outcome, "failure_guard")
        self.assertEqual(planner.calls, 3)
        self.assertEqual(api.actions, ["move_to"])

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
