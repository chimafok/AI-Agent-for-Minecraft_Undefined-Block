"""任务未完成时保留连接、暂停写入和恢复续跑的离线验收。"""
import json
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from threading import Event
from unittest import TestCase
from unittest.mock import Mock, patch

from mcagent.api import MinecraftError, TransportError
from mcagent.executor import Executor
from mcagent.member_c_demo import main as demo_main
from mcagent.runner import Runner, ScriptedPlanner, main, wait_for_session_ready
from mcagent.skills.crafting import WorkbenchSkill
from test_survival_recovery import Clock, CountingPlanner, RecoveryAPI


class SessionRuntimeTest(TestCase):
    def run_case(self, api, *, planner=None, update=lambda clock: None, interrupt_after=60, **kwargs):
        clock, planner = Clock(), planner or CountingPlanner()
        def tick(seconds):
            api.tick(seconds)
            update(clock)
            if clock.now >= interrupt_after:
                raise KeyboardInterrupt
        clock.tick = tick
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.jsonl"
            executor = Executor(api, clock=clock, sleep=clock.sleep, verification_interval=0)
            runner = Runner(api, planner, executor=executor, clock=clock, sleep=clock.sleep,
                            keep_connected=True, max_steps=kwargs.pop("max_steps", 15), log_file=path, **kwargs)
            try:
                outcome = runner.run()
            except KeyboardInterrupt:
                outcome = "interrupted"
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return outcome, rows, runner, clock

    def test_no_food_pauses_until_user_interrupt_without_model_or_game_actions(self):
        api, planner = RecoveryAPI(food=17, bread=0, regeneration=False), CountingPlanner()
        outcome, rows, runner, _ = self.run_case(api, planner=planner, interrupt_after=19)
        self.assertEqual(outcome, "interrupted")
        self.assertEqual(api.actions, [])
        self.assertEqual(planner.calls, 0)
        self.assertTrue(any(row["type"] == "session_paused" for row in rows))
        self.assertGreaterEqual(len([row for row in rows if row["type"] == "session_wait"]), 2)
        self.assertFalse(runner._running)
        self.assertEqual(rows[-1]["why"], "interrupted")
        self.assertEqual(rows[-1]["scope"], "session")
        self.assertTrue(any(row["type"] == "stop" and row["scope"] == "actions" for row in rows))

    def test_actual_health_recovery_resumes_the_original_goal(self):
        api = RecoveryAPI(food=17, bread=0, regeneration=False)
        def recover(clock):
            if clock.now >= 8:
                api.health, api.food = 10, 20
        outcome, rows, runner, _ = self.run_case(api, update=recover)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["craft", "craft"])
        self.assertTrue(any(row["type"] == "session_resumed" for row in rows))
        self.assertEqual(runner.goal_count, 1)

    def test_newly_observed_food_retries_the_existing_healing_skill_then_resumes(self):
        api = RecoveryAPI(food=17, bread=0)
        supplied = False
        def receive_food(clock):
            nonlocal supplied
            if clock.now >= 8 and not supplied:
                api.items["bread"], supplied = 1, True
        outcome, rows, _, _ = self.run_case(api, update=receive_food)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["use_item", "craft", "craft"])
        self.assertEqual(len([row for row in rows if row["type"] == "survival_recovery"]), 2)

    def test_step_budget_is_not_reset_while_session_remains_connected(self):
        api, planner = RecoveryAPI(health=20, food=20, bread=0), CountingPlanner()
        outcome, rows, _, _ = self.run_case(api, planner=planner, max_steps=1, interrupt_after=16)
        self.assertEqual(outcome, "interrupted")
        self.assertEqual(api.actions, ["craft"])
        self.assertEqual(planner.calls, 1)
        waits = [row for row in rows if row["type"] == "session_wait"]
        self.assertTrue(waits)
        self.assertTrue(all(not row["result"]["action_budget_available"] for row in waits))

    def test_time_budget_does_not_restart_after_health_recovers(self):
        api = RecoveryAPI(food=17, bread=0, regeneration=False)
        def recover(clock):
            if clock.now >= 6:
                api.health, api.food = 10, 20
        outcome, rows, _, _ = self.run_case(api, update=recover, max_seconds=1, interrupt_after=17)
        self.assertEqual(outcome, "interrupted")
        self.assertEqual(api.actions, [])
        self.assertFalse(any(row["type"] == "session_resumed" for row in rows))

    def test_unknown_action_is_not_replayed_or_cleared_by_later_inventory(self):
        class UnknownAPI(RecoveryAPI):
            def act(self, name, args):
                self.actions.append(name)
                raise TransportError("原动作响应丢失")
        api, planner = UnknownAPI(health=20, food=20, bread=0), CountingPlanner()
        api.items.clear()
        api.items["oak_planks"] = 4
        def late_item(clock):
            if clock.now >= 5:
                api.items["crafting_table"] = 1
        outcome, rows, runner, _ = self.run_case(api, planner=planner, update=late_item, interrupt_after=16)
        self.assertEqual(outcome, "interrupted")
        self.assertTrue(runner.executor.has_pending)
        self.assertEqual(api.actions, ["craft"])
        self.assertEqual(planner.calls, 1)
        self.assertFalse(any(row["type"] == "complete" for row in rows))

    def test_death_waits_for_fresh_respawn_state_before_continuing(self):
        class RespawnAPI(RecoveryAPI):
            def observe(self, name, args=None):
                if name == "events":
                    events = [{"seq": 1, "type": "spawn"}, {"seq": 2, "type": "death"}]
                    if self.alive:
                        events.append({"seq": 3, "type": "spawn"})
                    return {"events": events, "last_seq": events[-1]["seq"]}
                return super().observe(name, args)
        class TrackingPlanner(WorkbenchSkill):
            first_counts = None
            def decide(self, observation):
                if self.first_counts is None:
                    self.first_counts = dict(observation["world"]["inventory"]["counts"])
                return super().decide(observation)
        api, planner = RespawnAPI(health=20, food=20, bread=0), TrackingPlanner()
        api.alive = False
        api.items.update(crafting_table=3, birch_log=99)
        respawned = False
        def respawn(clock):
            nonlocal respawned
            if not respawned:
                api.alive, respawned = True, True
                api.items.clear()
                api.wood_pos = [4, 64, 0]
        outcome, rows, runner, _ = self.run_case(api, planner=planner, update=respawn)
        self.assertEqual(outcome, "complete")
        self.assertTrue(any(row["type"] == "lifecycle" for row in rows))
        self.assertTrue(any(row["type"] == "session_resumed" for row in rows))
        self.assertIsNone(runner.executor.emergency)
        self.assertEqual(planner.first_counts, {})
        self.assertEqual(runner.events_seq, 3)
        self.assertEqual(runner.goal_count, 1)
        self.assertEqual(api.actions, ["dig", "craft", "craft"])

    def test_failed_advancement_sync_after_death_prevents_resuming(self):
        class FailedSyncAPI(RecoveryAPI):
            def observe(self, name, args=None):
                if name == "advancements":
                    raise TransportError("进度同步失败")
                return super().observe(name, args)
        api = FailedSyncAPI(health=20, food=20, bread=0)
        api.alive = False
        outcome, rows, _, _ = self.run_case(api, update=lambda clock: setattr(api, "alive", True), interrupt_after=16)
        self.assertEqual(outcome, "interrupted")
        self.assertEqual(api.actions, [])
        self.assertFalse(any(row["type"] == "session_resumed" for row in rows))

    def test_ready_false_and_observation_errors_keep_the_same_session_paused(self):
        class UnreadyAPI(RecoveryAPI):
            def observe(self, name, args=None):
                if name == "status" and self.health == 0:
                    raise TransportError("连接暂时不可观察")
                result = super().observe(name, args)
                if name == "status":
                    result["ready"] = False
                return result
        api = UnreadyAPI(health=20, food=20, bread=0)
        outcome, rows, _, _ = self.run_case(api, update=lambda clock: setattr(api, "health", 0), interrupt_after=20)
        self.assertEqual(outcome, "interrupted")
        self.assertEqual(api.actions, [])
        self.assertTrue(any(row["type"] == "session_wait" and row.get("error") for row in rows))

    def test_goal_can_be_confirmed_from_fresh_readonly_observation_while_paused(self):
        api = RecoveryAPI(health=20, food=20, bread=0)
        def goal_arrives(clock):
            api.items["crafting_table"] = 1
        outcome, rows, _, _ = self.run_case(api, update=goal_arrives, max_steps=1)
        self.assertEqual(outcome, "complete")
        self.assertEqual(rows[-1]["phase"], "session_wait")
        self.assertEqual(api.actions, ["craft"])

    def test_startup_timeout_waits_without_relogin_and_short_test_still_raises(self):
        api = Mock()
        api.ready.side_effect = [TimeoutError("尚未就绪"), {}]
        sleep = Mock()
        with redirect_stdout(StringIO()):
            wait_for_session_ready(api, timeout_seconds=1, keep_connected=True, sleep=sleep)
        self.assertEqual(api.ready.call_count, 2)
        sleep.assert_called_once_with(5)
        api.login.assert_not_called()
        api.act.assert_not_called()
        api.close.assert_not_called()
        api.ready.side_effect = TimeoutError("尚未就绪")
        with self.assertRaises(TimeoutError):
            wait_for_session_ready(api, timeout_seconds=1, sleep=sleep)

    def test_invalid_token_is_monitored_without_relogin_or_game_actions(self):
        class InvalidTokenAPI(RecoveryAPI):
            def observe(self, name, args=None):
                raise MinecraftError("invalid_token", "凭据已失效")
        api = InvalidTokenAPI()
        api.login = Mock()
        outcome, rows, _, _ = self.run_case(api, interrupt_after=16)
        self.assertEqual(outcome, "interrupted")
        api.login.assert_not_called()
        self.assertEqual(api.actions, [])
        self.assertTrue(any(row["type"] == "session_paused" for row in rows))

    def test_discarded_model_must_finish_before_resuming_and_late_decision_is_never_executed(self):
        started, release, finished = Event(), Event(), Event()
        class SlowPlanner:
            calls = 0
            def decide(self, observation):
                self.calls += 1
                if self.calls == 1:
                    started.set()
                    release.wait(3)
                    finished.set()
                    return {"action": "dig", "args": {"pos": [999, 64, 999]}}
                if not finished.is_set():
                    raise AssertionError("旧请求未结束就发出了新请求")
                return ScriptedPlanner().decide(observation)
        class HurtAPI(RecoveryAPI):
            hurt = False
            def observe(self, name, args=None):
                if name == "status" and started.is_set() and not self.hurt:
                    self.health, self.hurt = 4, True
                return super().observe(name, args)
        api, planner = HurtAPI(health=20, food=17, bread=0, regeneration=False), SlowPlanner()
        def finish_request(clock):
            if clock.now >= 8:
                api.health, api.food = 10, 20
                release.set()
                self.assertTrue(finished.wait(1))
        try:
            outcome, rows, _, _ = self.run_case(api, planner=planner, update=finish_request)
        finally:
            release.set()
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["craft", "craft"])
        self.assertEqual(planner.calls, 3)
        self.assertTrue(any(row["type"] == "planning_interrupted" for row in rows))

    def test_startup_inventory_failure_does_not_lose_demo_baseline_or_logout(self):
        api, sleep = Mock(), Mock()
        api.observe.side_effect = [TransportError("背包尚未同步"), {"items": [{"name": "crafting_table", "count": 2}]}]
        with redirect_stdout(StringIO()):
            inventory = wait_for_session_ready(api, timeout_seconds=1, keep_connected=True,
                                              read_inventory=True, sleep=sleep)
        self.assertEqual(inventory["counts"]["crafting_table"], 2)
        api.login.assert_not_called()
        api.close.assert_not_called()

    def test_online_entries_default_to_keep_connected_and_allow_explicit_short_test(self):
        settings = {"MC_AGENT_USERNAME": "test-role", "MC_AGENT_PASSWORD": "synthetic-password",
                    "LLM_API_KEY": "synthetic-key", "LLM_MODEL": "test-model"}
        for entry in (main, demo_main):
            module = entry.__module__
            for short in (False, True):
                api, runner = Mock(), Mock()
                api.token = "synthetic-token"
                api.base_url = "https://example.invalid/api/v1"
                api.observe.return_value = {"items": []}
                runner.run.return_value, runner.world = "complete", {"inventory": {"counts": {"crafting_table": 1}}}
                with self.subTest(entry=module, short=short), patch.dict("os.environ", settings), \
                        patch(module + ".load_env_file"), patch(module + ".MinecraftClient", return_value=api), \
                        patch(module + ".RunnerLease"), patch(module + ".Runner", return_value=runner) as build, \
                        patch("mcagent.runner.OpenAIPlanner.from_env", return_value=Mock(timeout=90)), \
                        redirect_stdout(StringIO()):
                    self.assertEqual(entry(["--live"] + (["--stop-on-incomplete"] if short else [])), 0)
                    self.assertEqual(build.call_args.kwargs["keep_connected"], not short)
                api.close.assert_called_once()

    def test_online_entries_close_only_after_explicit_interrupt_not_when_budget_expires(self):
        class LiveFakeAPI(RecoveryAPI):
            token = "synthetic-token"
            base_url = "https://example.invalid/api/v1"
            closed = 0
            def login(self, username, password):
                pass
            def ready(self, **kwargs):
                pass
            def close(self):
                self.closed += 1
        settings = {"MC_AGENT_USERNAME": "test-role", "MC_AGENT_PASSWORD": "synthetic-password",
                    "LLM_API_KEY": "synthetic-key", "LLM_MODEL": "test-model"}
        for entry in (main, demo_main):
            api, clock = LiveFakeAPI(health=20, food=20), Clock()
            planner = CountingPlanner()
            planner.timeout, planner.api_key = 90, "synthetic-key"
            def interrupted_wait(seconds):
                self.assertEqual(api.closed, 0)
                raise KeyboardInterrupt
            clock.tick = interrupted_wait
            def build(api, planner, **kwargs):
                return Runner(api, planner, clock=clock, sleep=clock.sleep,
                              executor=Executor(api, clock=clock, sleep=clock.sleep), **kwargs)
            module = entry.__module__
            with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", settings), \
                    patch(module + ".load_env_file"), patch(module + ".MinecraftClient", return_value=api), \
                    patch(module + ".RunnerLease") as lease, patch(module + ".Runner", side_effect=build), \
                    patch("mcagent.runner.OpenAIPlanner.from_env", return_value=planner), redirect_stdout(StringIO()):
                path = Path(directory) / "trace.jsonl"
                with self.assertRaises(KeyboardInterrupt):
                    entry(["--live", "--max-steps", "1", "--log", str(path)])
                rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                self.assertTrue(any(row["type"] == "session_paused" for row in rows))
                self.assertEqual(rows[-1]["why"], "interrupted")
                lease.return_value.acquire.assert_called_once()
                lease.return_value.release.assert_called_once()
            self.assertEqual(api.closed, 1)
