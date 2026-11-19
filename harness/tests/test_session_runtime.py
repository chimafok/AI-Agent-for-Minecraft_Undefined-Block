"""会话持续恢复与任务退出的离线验收。"""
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
from mcagent.planner import StrategyPlanner
from mcagent.runner import Runner, ScriptedPlanner, SessionAccess, SessionTimeBudget, main, wait_for_session_ready
from mcagent.runtime_planner import RuntimePlanner
from mcagent.skills.crafting import WorkbenchSkill
from test_survival_recovery import Clock, CountingPlanner, RecoveryAPI


class BlockedRetreatAPI(RecoveryAPI):
    has_ground = False

    def observe(self, name, args=None):
        if name == "get_block" and not self.has_ground and args["pos"] != [0, 63, 0]:
            return {"name": "air", "pos": args["pos"]}
        return super().observe(name, args)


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

    def test_hurt_with_no_safe_route_retries_until_task_budget(self):
        api = BlockedRetreatAPI(health=9, food=17, bread=0, hurt=True, enemy=[0.5, 64, 2.1])
        planner = CountingPlanner()
        outcome, rows, runner, clock = self.run_case(api, planner=planner, max_seconds=42)
        self.assertEqual(outcome, "time_budget")
        self.assertEqual(clock.now, 42)
        self.assertEqual(api.actions, [])
        self.assertEqual(planner.calls, 0)
        self.assertGreater(len([row for row in rows if row["type"] == "session_wait"]), 3)
        self.assertFalse(runner._running)
        self.assertEqual(rows[-1]["cause"], "hurt_emergency")
        self.assertEqual(rows[-1]["scope"], "session")

    def test_step_budget_ends_session_without_monitoring(self):
        api, planner = RecoveryAPI(health=20, food=20, bread=0), CountingPlanner()
        outcome, rows, _, _ = self.run_case(api, planner=planner, max_steps=1, interrupt_after=16)
        self.assertEqual(outcome, "step_budget")
        self.assertEqual(api.actions, ["craft"])
        self.assertEqual(planner.calls, 1)
        self.assertFalse(any(row["type"] in {"session_paused", "session_wait"} for row in rows))
        self.assertEqual(rows[-1]["scope"], "session")

    def test_time_budget_does_not_restart_after_retreat(self):
        api = RecoveryAPI(food=17, bread=0, regeneration=False, hurt=True)
        outcome, rows, _, _ = self.run_case(api, max_seconds=1)
        self.assertEqual(outcome, "time_budget")
        self.assertEqual(api.actions, ["move_to"])
        self.assertFalse(any(row["type"] == "session_resumed" for row in rows))

    def test_retreat_retries_each_second_when_threat_remains(self):
        for opens_at in (2, 34):
            with self.subTest(opens_at=opens_at):
                api = BlockedRetreatAPI(health=10, food=20, bread=0, hurt=True, enemy=[0.5, 64, 2.1])
                def ground_changes(clock):
                    if clock.now >= opens_at:
                        api.has_ground = True
                outcome, rows, _, clock = self.run_case(api, update=ground_changes, interrupt_after=90)
                self.assertEqual(outcome, "complete")
                reasons = [row["result"]["reason"] for row in rows if row["type"] == "survival_recovery"]
                self.assertEqual(reasons, ["no_verified_retreat"] * opens_at + ["survival_recovered"])
                self.assertEqual(api.actions, ["move_to", "move_to", "move_to", "craft", "craft"])
                self.assertLess(clock.now, opens_at + 10)

    def test_unknown_retreat_uses_a_different_route_after_rechecking_position(self):
        class LostRetreatAPI(RecoveryAPI):
            targets = []

            def act(self, name, args):
                if name == "move_to":
                    self.targets.append(args["pos"])
                    if len(self.targets) == 1:
                        self.actions.append(name)
                        raise TransportError("撤退响应丢失")
                return super().act(name, args)

        api = LostRetreatAPI(health=9, food=17, bread=0, hurt=True, enemy=[0.5, 64, 2.1])
        outcome, rows, _, _ = self.run_case(api, max_seconds=41)
        self.assertEqual(outcome, "complete")
        self.assertTrue(any(row.get("survival_reason") == "survival_action_unknown" for row in rows))
        self.assertGreater(len(api.targets), 1)
        self.assertNotIn(api.targets[0], api.targets[1:])

    def test_fresh_damage_after_respawn_can_trigger_retreat_before_model_resumes(self):
        class RespawnAPI(RecoveryAPI):
            def observe(self, name, args=None):
                if name == "events":
                    return {"events": [{"seq": 1, "type": "death"}, {"seq": 2, "type": "spawn"}, *self.hurt_events],
                            "last_seq": 3 if self.hurt_events else 2}
                return super().observe(name, args)

        api = RespawnAPI(health=20, food=17, bread=0, regeneration=False)
        def hit_after_respawn(clock):
            if clock.now >= 5 and not api.hurt_events:
                api.health = 7
                api.hurt_events.append({"seq": 3, "type": "hurt"})

        outcome, rows, _, _ = self.run_case(api, update=hit_after_respawn)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["move_to", "craft", "craft"])
        self.assertEqual([row["error"]["code"] for row in rows if row["type"] == "emergency"],
                         ["death_detected", "hurt_emergency"])

    def test_unknown_action_requires_verified_effect_in_the_same_dimension(self):
        class UnknownAPI(RecoveryAPI):
            dimension = "overworld"
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["dimension"] = self.dimension
                return result

            def act(self, name, args):
                self.actions.append(name)
                raise TransportError("原动作响应丢失")

        for same_dimension in (False, True):
            with self.subTest(same_dimension=same_dimension):
                api, planner = UnknownAPI(health=20, food=20, bread=0), CountingPlanner()
                api.items.clear()
                api.items["oak_planks"] = 4

                def late_item(clock):
                    if clock.now >= 35:
                        api.items["crafting_table"] = 1
                        if not same_dimension:
                            api.dimension = "the_nether"

                outcome, rows, runner, _ = self.run_case(api, planner=planner, update=late_item, max_seconds=46)
                self.assertEqual(outcome, "complete" if same_dimension else "time_budget")
                self.assertEqual(runner.executor.has_pending, not same_dimension)
                self.assertEqual(api.actions, ["craft"])
                self.assertEqual(planner.calls, 1)
                self.assertGreater(len([row for row in rows if row["type"] == "session_wait"]), 3)

    def test_repeated_missing_material_replans_until_task_budget_without_sending_actions(self):
        api = RecoveryAPI(health=20, food=20, bread=0)
        planner = Mock(spec=["decide"])
        planner.decide.return_value = {"action": "craft", "args": {"item": "crafting_table", "count": 1}}
        outcome, rows, _, _ = self.run_case(api, planner=planner, max_steps=10)
        self.assertEqual(outcome, "step_budget")
        exhausted = [row for row in rows if (row.get("recovery") or {}).get("reason") == "action_attempt_exhausted"]
        self.assertTrue(exhausted)
        self.assertTrue(all(row["error"]["code"] == "missing_ingredients" for row in exhausted))
        self.assertFalse(any(row["type"] == "session_wait" for row in rows))
        self.assertEqual(planner.decide.call_count, 10)
        self.assertEqual(api.actions, [])

    def test_ungrounded_move_past_recovery_window_replans_without_sending_move(self):
        api = RecoveryAPI(health=20, food=20, bread=0)
        clock = Clock()
        class Replanning(CountingPlanner):
            def decide(self, observation):
                if observation["step"] <= 2:
                    if observation["step"] == 2:
                        clock.sleep(35)
                    return {"action": "move_to", "args": {"pos": [30, 68, 0], "range": 2}}
                if observation["step"] == 3:
                    self.failure = observation["recent"][-1]
                return super().decide(observation)
        planner = Replanning()
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner(api, planner, keep_connected=True, clock=clock, sleep=clock.sleep,
                            log_file=Path(directory) / "trace.jsonl")
            self.assertEqual(runner.run(), "complete")
        self.assertEqual(planner.failure["error"]["code"], "ungrounded_target")
        self.assertEqual(planner.failure["recovery"]["reason"], "action_attempt_exhausted")
        self.assertEqual(api.actions, ["craft", "craft"])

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
        outcome, rows, _, _ = self.run_case(api, update=lambda clock: setattr(api, "alive", True), max_seconds=38)
        self.assertEqual(outcome, "time_budget")
        self.assertEqual(api.actions, [])
        self.assertFalse(any(row["type"] == "session_resumed" for row in rows))

    def test_repeated_observation_errors_keep_waiting_until_time_budget(self):
        class UnreadyAPI(RecoveryAPI):
            def observe(self, name, args=None):
                if name == "status" and self.health == 0:
                    raise TransportError("连接暂时不可观察")
                result = super().observe(name, args)
                if name == "status":
                    result["ready"] = False
                return result
        api = UnreadyAPI(health=20, food=20, bread=0)
        outcome, rows, _, _ = self.run_case(api, update=lambda clock: setattr(api, "health", 0), max_seconds=43)
        self.assertEqual(outcome, "time_budget")
        self.assertEqual(api.actions, [])
        self.assertGreater(len([row for row in rows if row["type"] == "session_wait" and row.get("error")]), 3)

    def test_goal_can_be_confirmed_from_fresh_readonly_observation_while_paused(self):
        api = BlockedRetreatAPI(health=8, food=17, bread=0, regeneration=False, hurt=True, enemy=[0.5, 64, 2.1])
        def goal_arrives(clock):
            if clock.now >= 8:
                api.items["crafting_table"] = 1
                api.enemy = None
        outcome, rows, _, _ = self.run_case(api, update=goal_arrives)
        self.assertEqual(outcome, "complete")
        self.assertEqual(rows[-1]["phase"], "session_wait")
        self.assertEqual(api.actions, [])

    def test_startup_waits_past_three_checks_without_relogin(self):
        api = Mock()
        api.ready.side_effect = [TimeoutError("尚未就绪")] * 4 + [{}]
        clock = Clock()
        with redirect_stdout(StringIO()):
            wait_for_session_ready(SessionAccess(api, login=api.login), deadline=22, timeout_seconds=12,
                                   sleep=clock.sleep, clock=clock)
        self.assertEqual([call.kwargs["timeout_seconds"] for call in api.ready.call_args_list], [12, 12, 12, 7, 2])
        api.login.assert_called_once()
        api.act.assert_not_called()
        api.close.assert_not_called()

    def test_startup_waits_until_task_time_budget(self):
        for duration, tries in ((32, 7), (3, 1)):
            with self.subTest(duration=duration):
                api, clock = Mock(), Clock()
                api.ready.side_effect = TransportError("连接暂时不可用")
                with redirect_stdout(StringIO()), self.assertRaises(SessionTimeBudget):
                    wait_for_session_ready(SessionAccess(api, login=api.login), deadline=duration, timeout_seconds=12,
                                           sleep=clock.sleep, clock=clock)
                self.assertEqual(api.ready.call_count, tries)
                self.assertEqual(clock.now, duration)
                api.login.assert_called_once()
                api.act.assert_not_called()

    def test_invalid_token_can_be_stopped_manually_while_waiting(self):
        class InvalidTokenAPI(RecoveryAPI):
            def observe(self, name, args=None):
                raise MinecraftError("invalid_token", "凭据已失效")
        api = InvalidTokenAPI()
        outcome, rows, _, _ = self.run_case(api, interrupt_after=36)
        self.assertEqual(outcome, "interrupted")
        self.assertEqual(api.actions, [])
        self.assertGreater(len([row for row in rows if row["type"] == "session_wait"]), 3)
        self.assertEqual(rows[-1]["scope"], "session")

    def test_reauthentication_resumes_the_original_goal(self):
        class InvalidTokenAPI(RecoveryAPI):
            authenticated = False
            def observe(self, name, args=None):
                if not self.authenticated:
                    raise MinecraftError("invalid_token", "凭据已失效")
                return super().observe(name, args)

        api = InvalidTokenAPI(health=20, food=20, bread=0)
        login = Mock(side_effect=lambda: setattr(api, "authenticated", True))
        outcome, rows, _, _ = self.run_case(api, session_access=SessionAccess(api, login=login))
        self.assertEqual(outcome, "complete")
        login.assert_called_once()
        self.assertEqual(api.actions, ["craft", "craft"])
        self.assertTrue(any(row["type"] == "session_resumed" for row in rows))

    def test_reconnect_waits_for_server_cooldown_and_resumes(self):
        class DisconnectedAPI(RecoveryAPI):
            connected = False
            def observe(self, name, args=None):
                if not self.connected:
                    raise MinecraftError("not_connected", "角色已断线")
                return super().observe(name, args)

        api = DisconnectedAPI(health=20, food=20, bread=0)
        act = api.act
        connections = []
        def connect(name, args):
            if name != "connect":
                return act(name, args)
            connections.append(name)
            if len(connections) == 1:
                raise MinecraftError("death_loop_cooldown", "死亡循环冷却", {"cooldown_remaining_seconds": 40})
            api.connected = True

        api.act = connect
        outcome, rows, _, clock = self.run_case(api, interrupt_after=90)
        self.assertEqual(outcome, "complete")
        self.assertEqual(connections, ["connect", "connect"])
        self.assertGreaterEqual(clock.now, 50)
        access = [row for row in rows if row["type"] == "session_access"]
        self.assertEqual(access[0]["error"]["code"], "death_loop_cooldown")
        self.assertNotIn("error", access[1])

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
                if self.calls == 2:
                    self.received_counts = observation["world"]["inventory"]["counts"]
                return ScriptedPlanner().decide(observation)
        class HurtAPI(RecoveryAPI):
            hurt = False
            def observe(self, name, args=None):
                if name == "status" and started.is_set() and not self.hurt:
                    self.health, self.hurt = 4, True
                return super().observe(name, args)
        api, planner = HurtAPI(health=20, food=17, bread=0, regeneration=False), SlowPlanner()
        def finish_request(clock):
            if clock.now >= 8 and api.health == 4:
                api.health = 3
            if clock.now >= 40 and not release.is_set():
                api.items["dirt"] = 1
                release.set()
                self.assertTrue(finished.wait(1))
        try:
            outcome, rows, _, clock = self.run_case(api, planner=planner, update=finish_request)
        finally:
            release.set()
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["move_to", "move_to", "craft", "craft"])
        self.assertEqual(planner.calls, 3)
        self.assertEqual(planner.received_counts["dirt"], 1)
        self.assertGreaterEqual(clock.now, 40)
        self.assertTrue(any(row["type"] == "planning_interrupted" for row in rows))
        self.assertTrue(any(row["type"] == "planning_wait" for row in rows))

    def test_online_planner_retries_past_three_errors_and_uses_the_first_valid_reply(self):
        class FlakyPlanner(CountingPlanner):
            failed = 0
            def decide(self, observation):
                if self.failed < 5:
                    self.failed += 1
                    raise RuntimeError("LLM API unavailable: temporary connection failure")
                return super().decide(observation)

        api = RecoveryAPI(health=20, food=20, bread=0)
        planner = FlakyPlanner()
        outcome, rows, _, _ = self.run_case(api, planner=planner, max_failures=1)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["craft", "craft"])
        self.assertEqual([row["recovery"]["delay"] for row in rows if row["type"] == "recovery"], [1, 2, 4, 4, 4])

    def test_online_planner_retry_ends_when_task_time_is_exhausted(self):
        planner = Mock(spec=["decide"])
        planner.decide.side_effect = RuntimeError("LLM API unavailable: temporary connection failure")
        api = RecoveryAPI(health=20, food=20, bread=0)
        outcome, rows, _, clock = self.run_case(api, planner=planner, max_seconds=10)
        self.assertEqual(outcome, "time_budget")
        self.assertGreater(planner.decide.call_count, 3)
        self.assertLessEqual(clock.now, 10)
        self.assertEqual(rows[-1]["scope"], "session")
        self.assertEqual(api.actions, [])

    def test_startup_inventory_failure_does_not_lose_demo_baseline_or_logout(self):
        api, clock = Mock(), Clock()
        api.observe.side_effect = [TransportError("背包尚未同步"), {"items": [{"name": "crafting_table", "count": 2}]}]
        with redirect_stdout(StringIO()):
            inventory = wait_for_session_ready(SessionAccess(api, login=api.login), deadline=15, timeout_seconds=12,
                                               read_inventory=True, sleep=clock.sleep, clock=clock)
        self.assertEqual(inventory["counts"]["crafting_table"], 2)
        api.login.assert_called_once()
        api.close.assert_not_called()

    def test_online_entries_default_to_hybrid_and_allow_explicit_llm(self):
        settings = {"MC_AGENT_USERNAME": "test-role", "MC_AGENT_PASSWORD": "synthetic-password",
                    "LLM_API_KEY": "synthetic-key", "LLM_MODEL": "test-model"}
        for entry in (main, demo_main):
            module = entry.__module__
            cases = [(None, "crafting_table", WorkbenchSkill), ("llm", "crafting_table", None)]
            if entry is main:
                cases.append((None, "raw_iron", StrategyPlanner))
            for mode, goal_item, skill_type in cases:
                api, runner = Mock(), Mock()
                api.token = "synthetic-token"
                api.base_url = "https://example.invalid/api/v1"
                api.observe.return_value = {"items": []}
                runner.run.return_value, runner.world = "complete", {"inventory": {"counts": {"crafting_table": 1}}}
                with self.subTest(entry=module, mode=mode, goal_item=goal_item), patch.dict("os.environ", settings), \
                        patch(module + ".load_env_file"), patch(module + ".MinecraftClient", return_value=api), \
                        patch(module + ".RunnerLease"), patch(module + ".Runner", return_value=runner) as build, \
                        patch("mcagent.runner.OpenAIPlanner.from_env", return_value=Mock(timeout=90)), \
                        redirect_stdout(StringIO()):
                    args = ["--live"]
                    if entry is demo_main:
                        args.append("--llm")
                    else:
                        args.extend(["--goal-item", goal_item])
                    if mode is not None:
                        args.extend(["--stop-on-incomplete", "--planning-mode", mode])
                    self.assertEqual(entry(args), 0)
                    self.assertTrue(build.call_args.kwargs["keep_connected"])
                    skill = build.call_args.args[1].skill
                    if skill_type:
                        self.assertIsInstance(skill, skill_type)
                    else:
                        self.assertIsNone(skill)
                api.close.assert_called_once()

    def test_online_entries_close_and_release_lease_when_step_budget_expires(self):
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
            clock.tick = Mock(side_effect=AssertionError("步数耗尽后不应等待"))
            def build(api, planner, **kwargs):
                if isinstance(planner, RuntimePlanner):
                    planner.clock = clock
                return Runner(api, planner, clock=clock, sleep=clock.sleep,
                              executor=Executor(api, clock=clock, sleep=clock.sleep), **kwargs)
            module = entry.__module__
            with tempfile.TemporaryDirectory() as directory, patch.dict("os.environ", settings), \
                    patch(module + ".load_env_file"), patch(module + ".MinecraftClient", return_value=api), \
                    patch(module + ".RunnerLease") as lease, patch(module + ".Runner", side_effect=build), \
                    patch("mcagent.runner.OpenAIPlanner.from_env", return_value=planner), redirect_stdout(StringIO()):
                path = Path(directory) / "trace.jsonl"
                self.assertEqual(entry(["--live", "--max-steps", "1", "--log", str(path)]), 2)
                rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                self.assertFalse(any(row["type"] == "session_paused" for row in rows))
                self.assertEqual(rows[-1]["why"], "step_budget")
                self.assertEqual(rows[-1]["scope"], "session")
                lease.return_value.acquire.assert_called_once()
                lease.return_value.release.assert_called_once()
            self.assertEqual(api.closed, 1)

    def test_online_entries_close_only_for_approved_terminal_conditions(self):
        settings = {"MC_AGENT_USERNAME": "test-role", "MC_AGENT_PASSWORD": "synthetic-password",
                    "LLM_API_KEY": "synthetic-key", "LLM_MODEL": "test-model"}
        for entry in (main, demo_main):
            module = entry.__module__
            for failure, closes in ((KeyboardInterrupt, True), (SessionTimeBudget("not_ready"), True),
                                     (OSError("无法写入日志"), False)):
                api, runner = Mock(token="synthetic-token", base_url="https://example.invalid/api/v1"), Mock()
                api.close.side_effect = MinecraftError("invalid_token", "凭据已失效")
                wait_failure = failure if isinstance(failure, SessionTimeBudget) else None
                runner.run.side_effect = None if wait_failure else failure
                with self.subTest(entry=module, failure=failure), patch.dict("os.environ", settings), \
                        patch(module + ".load_env_file"), patch(module + ".MinecraftClient", return_value=api), \
                        patch(module + ".RunnerLease") as lease, patch(module + ".Runner", return_value=runner), \
                        patch(module + ".wait_for_session_ready", side_effect=wait_failure,
                              return_value={"counts": {}}), \
                        patch("mcagent.runner.OpenAIPlanner.from_env", return_value=Mock(timeout=90)), \
                        redirect_stdout(StringIO()):
                    if failure is KeyboardInterrupt:
                        with self.assertRaises(KeyboardInterrupt):
                            entry(["--live"])
                    elif wait_failure is None and entry is main:
                        with self.assertRaises(OSError):
                            entry(["--live"])
                    else:
                        self.assertEqual(entry(["--live"]), 2)
                    self.assertEqual(api.close.call_count, int(closes))
                    lease.return_value.release.assert_called_once()
