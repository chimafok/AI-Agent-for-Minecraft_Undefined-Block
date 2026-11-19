"""复现线上日志中的跨轮死亡、部分成功受伤及未知动作期间掉血。"""
import json
import tempfile
from pathlib import Path
from threading import Event
from unittest import TestCase

from mcagent.api import MinecraftError, TransportError
from mcagent.executor import Executor
from mcagent.runner import FakeAPI, Runner


class Planner:
    def __init__(self, action="craft", args=None, before_decision=None):
        self.calls = 0
        self.action, self.args = action, args or {"item": "crafting_table", "count": 1}
        self.before_decision = before_decision

    def decide(self, observation):
        self.calls += 1
        if self.before_decision:
            self.before_decision()
        return {"action": self.action, "args": self.args, "reason": "紧急分支回归"}


class RuntimeSafetyTest(TestCase):
    def run_case(self, api, planner, *, runner_class=Runner, **kwargs):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "trace.jsonl"
            executor = Executor(api, sleep=lambda _: None, verification_interval=0)
            runner = runner_class(api, planner, executor=executor, sleep=lambda _: None,
                                  log_file=path, max_steps=8, **kwargs)
            outcome = runner.run()
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return outcome, rows, runner

    def test_death_then_spawn_during_action_stops_and_invalidates_old_context(self):
        class RespawnAPI(FakeAPI):
            changed = False
            def act(self, name, args):
                result = super().act(name, args)
                self.changed = True
                self.items.clear()
                return result
            def observe(self, name, args=None):
                if name == "events":
                    return {"events": [{"seq": 2, "type": "death"}, {"seq": 3, "type": "spawn"}]
                            if self.changed else [{"seq": 1, "type": "spawn"}],
                            "last_seq": 3 if self.changed else 1}
                result = super().observe(name, args)
                if name == "status" and self.changed:
                    result.update(alive=True, health=20, pos=[30, 72, 30])
                return result
        api, planner = RespawnAPI(), Planner()
        api.items["oak_planks"] = 4
        outcome, rows, runner = self.run_case(api, planner)
        self.assertEqual(outcome, "death_detected")
        self.assertEqual(planner.calls, 1)
        self.assertEqual(api.actions, ["craft"])
        self.assertEqual(runner.known_positions, set())
        self.assertEqual(runner.recent, [])
        self.assertFalse(runner.executor.has_pending)
        self.assertEqual(runner.events_seq, 3)
        self.assertEqual(runner.world["inventory"]["counts"], {})
        self.assertEqual(runner.world["blocks"], [])
        self.assertTrue(any(row["type"] == "lifecycle" and row["context_invalidated"] for row in rows))
        self.assertFalse(any(row["type"] == "complete" for row in rows))

    def test_death_during_model_planning_is_caught_before_sending_action(self):
        class DeathAPI(FakeAPI):
            changed = False
            def observe(self, name, args=None):
                if name == "events":
                    return {"events": [{"seq": 2, "type": "death"}, {"seq": 3, "type": "spawn"}]
                            if self.changed else [{"seq": 1, "type": "spawn"}],
                            "last_seq": 3 if self.changed else 1}
                return super().observe(name, args)
        api = DeathAPI()
        api.items["oak_planks"] = 4
        planner = Planner(before_decision=lambda: setattr(api, "changed", True))
        outcome, _, _ = self.run_case(api, planner)
        self.assertEqual(outcome, "death_detected")
        self.assertEqual(api.actions, [])

    def test_death_history_has_priority_over_already_owned_goal(self):
        class DeadHistoryAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "events":
                    return {"events": [{"seq": 11, "type": "death"}, {"seq": 12, "type": "spawn"}], "last_seq": 12}
                return super().observe(name, args)
        api, planner = DeadHistoryAPI(), Planner()
        api.items["crafting_table"] = 1
        outcome, rows, _ = self.run_case(api, planner)
        self.assertEqual(outcome, "death_detected")
        self.assertEqual(planner.calls, 0)
        self.assertFalse(any(row["type"] == "complete" for row in rows))

    def test_new_spawn_without_death_event_is_detected(self):
        class RespawnOnlyAPI(FakeAPI):
            changed = False
            def observe(self, name, args=None):
                if name == "events":
                    seq = 2 if self.changed else 1
                    return {"events": [{"seq": seq, "type": "spawn"}], "last_seq": seq}
                return super().observe(name, args)
        api = RespawnOnlyAPI()
        api.items["oak_planks"] = 4
        outcome, _, _ = self.run_case(api, Planner(before_decision=lambda: setattr(api, "changed", True)))
        self.assertEqual(outcome, "respawn_detected")
        self.assertEqual(api.actions, [])

    def test_partial_success_keeps_inventory_evidence_but_stops_before_goal_completion(self):
        class HurtDigAPI(FakeAPI):
            health = 20

            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["health"] = self.health
                return result

            def act(self, name, args):
                self.health = 9
                return {**super().act(name, args), "interrupted_by": "hurt"}
        api = HurtDigAPI()
        planner = Planner("dig", {"pos": api.wood_pos, "collect": True})
        outcome, rows, _ = self.run_case(api, planner, goal_item="oak_log")
        self.assertEqual(outcome, "hurt_emergency")
        self.assertEqual(api.items["oak_log"], 1)
        trace = next(row for row in rows if row["type"] == "trace")
        self.assertEqual(trace["execution"]["status"], "success")
        self.assertTrue(trace["execution"]["verification"]["verified"])
        self.assertEqual(trace["execution"]["emergency"]["code"], "hurt_emergency")
        self.assertEqual(planner.calls, 1)
        self.assertFalse(any(row["type"] == "complete" for row in rows))

    def test_hurt_interruption_stops_after_first_verification_instead_of_repeating_checks(self):
        class HurtAPI(FakeAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status" and self.actions:
                    result["health"] = 8.3
                return result

            def act(self, name, args):
                self.actions.append(name)
                raise MinecraftError("interrupted", "受到伤害", {"cause": "hurt", "health": 8.3})
        api, planner = HurtAPI(), Planner()
        api.items["oak_planks"] = 4
        outcome, rows, runner = self.run_case(api, planner)
        self.assertEqual(outcome, "hurt_emergency")
        trace = next(row for row in rows if row["type"] == "trace")
        self.assertEqual(trace["execution"]["verification"]["attempts"], 1)
        self.assertFalse(any(row["type"] == "reconciliation" for row in rows))
        self.assertTrue(runner.executor.has_pending)
        self.assertEqual(api.actions, ["craft"])
        self.assertEqual(Executor(api).execute({"action": "craft", "args": {"item": "crafting_table"}},
                                              runner.world)["emergency"]["code"], "hurt_emergency")
        self.assertEqual(api.actions, ["craft"])

    def test_nearby_hostile_without_damage_does_not_interrupt_planning(self):
        class ThreatAPI(FakeAPI):
            enemy = False
            def observe(self, name, args=None):
                if name == "get_entities":
                    return {"entities": [{"id": 9, "name": "zombie", "type": "hostile", "pos": [0, 64, 1.6]}]
                            if self.enemy else []}
                return super().observe(name, args)
        api = ThreatAPI()
        api.items["oak_planks"] = 4
        planner = Planner(before_decision=lambda: setattr(api, "enemy", True))
        outcome, _, _ = self.run_case(api, planner)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["craft"])

    def test_pending_action_does_not_delay_death_or_low_health_after_damage(self):
        for cause in ("death", "low_health"):
            class ChangedAPI(FakeAPI):
                changed = False
                def act(self, name, args):
                    self.actions.append(name)
                    raise TransportError("结果未知")
                def observe(self, name, args=None):
                    if name == "events" and self.changed and cause == "death":
                        return {"events": [{"seq": 1, "type": "death"}, {"seq": 2, "type": "spawn"}], "last_seq": 2}
                    result = super().observe(name, args)
                    if name == "status" and self.changed and cause == "low_health":
                        result["health"] = 5.8
                    return result
            class NextRoundRunner(Runner):
                def observe(self, step):
                    if step == 2:
                        self.api.changed = True
                    return super().observe(step)
            with self.subTest(cause=cause):
                api, planner = ChangedAPI(), Planner()
                api.items["oak_planks"] = 4
                outcome, rows, runner = self.run_case(api, planner, runner_class=NextRoundRunner)
                self.assertEqual(outcome, "death_detected" if cause == "death" else "hurt_emergency")
                self.assertFalse(any(row["type"] == "reconciliation" for row in rows))
                self.assertEqual(api.actions, ["craft"])
                self.assertEqual(planner.calls, 1)
                self.assertEqual(runner.executor.has_pending, cause != "death")

    def test_initial_hurt_event_prevents_any_planning(self):
        class HurtHistoryAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "events":
                    return {"events": [{"seq": 1, "type": "spawn"}, {"seq": 2, "type": "hurt", "damage": 10.3}], "last_seq": 2}
                result = super().observe(name, args)
                if name == "status":
                    result["health"] = 9.7
                return result
        api, planner = HurtHistoryAPI(), Planner()
        outcome, _, _ = self.run_case(api, planner)
        self.assertEqual(outcome, "hurt_emergency")
        self.assertEqual(planner.calls, 0)
        self.assertEqual(api.actions, [])

    def test_failed_lifecycle_resync_is_explicit_and_never_resumes_task(self):
        class FailedSyncAPI(FakeAPI):
            sync = False
            def observe(self, name, args=None):
                if name == "events":
                    self.sync = True
                    return {"events": [{"seq": 1, "type": "death"}, {"seq": 2, "type": "spawn"}], "last_seq": 2}
                if self.sync and name == "inventory":
                    raise TransportError("同步库存失败")
                if self.sync and name == "advancements":
                    return {"advancements": None}
                return super().observe(name, args)
        api, planner = FailedSyncAPI(), Planner()
        api.items["crafting_table"] = 1
        outcome, rows, runner = self.run_case(api, planner, goal_count=2)
        self.assertEqual(outcome, "death_detected")
        self.assertIn("inventory", runner.world["errors"])
        self.assertEqual(runner.world["inventory"]["counts"], {})
        self.assertEqual(runner.goal_count, 2)
        self.assertEqual(api.actions, [])
        lifecycle = next(row for row in rows if row["type"] == "lifecycle")
        self.assertIn("advancements", lifecycle["synchronized"]["errors"])

    def test_dead_business_error_during_required_read_also_invalidates_context(self):
        class DeadReadAPI(FakeAPI):
            failed = False
            def observe(self, name, args=None):
                if name == "inventory" and not self.failed:
                    self.failed = True
                    raise MinecraftError("dead", "读取背包时角色已死亡")
                return super().observe(name, args)
        api, planner = DeadReadAPI(), Planner()
        outcome, rows, runner = self.run_case(api, planner)
        self.assertEqual(outcome, "dead")
        self.assertTrue(any(row["type"] == "lifecycle" for row in rows))
        self.assertTrue(runner.executor.emergency["life_changed"])
        self.assertEqual(planner.calls, 0)

    def test_missing_safety_event_feed_never_allows_model_or_game_action(self):
        class EventsDownAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "events":
                    raise TransportError("安全事件接口不可用")
                return super().observe(name, args)
        api, planner = EventsDownAPI(), Planner()
        outcome, _, _ = self.run_case(api, planner)
        self.assertEqual(outcome, "recovery_exhausted")
        self.assertEqual(planner.calls, 0)
        self.assertEqual(api.actions, [])

    def test_emergencies_interrupt_slow_planner_before_it_returns(self):
        for condition in ("hurt", "respawn"):
            started, release, finished = Event(), Event(), Event()
            class SlowPlanner:
                calls = 0
                def decide(self, observation):
                    self.calls += 1
                    started.set()
                    try:
                        release.wait(3)
                        return {"action": "craft", "args": {"item": "crafting_table"}}
                    finally:
                        finished.set()
            class DuringPlanningAPI(FakeAPI):
                def observe(self, name, args=None):
                    if name == "events":
                        if started.is_set() and condition == "respawn":
                            self.items.clear()
                            return {"events": [{"seq": 2, "type": "death"}, {"seq": 3, "type": "spawn"}], "last_seq": 3}
                        return {"events": [{"seq": 1, "type": "spawn"}], "last_seq": 1}
                    result = super().observe(name, args)
                    if name == "status" and started.is_set() and condition == "hurt":
                        result["health"] = 9.5
                    return result
            with self.subTest(condition=condition):
                api, planner = DuringPlanningAPI(), SlowPlanner()
                api.items["oak_planks"] = 4
                try:
                    outcome, rows, _ = self.run_case(api, planner)
                    expected = {"hurt": "hurt_emergency", "respawn": "death_detected"}
                    self.assertEqual(outcome, expected[condition])
                    self.assertFalse(finished.is_set())
                    self.assertEqual(api.actions, [])
                    self.assertEqual(planner.calls, 1)
                    self.assertTrue(any(row["type"] == "planning_interrupted" and row["decision_discarded"] for row in rows))
                finally:
                    release.set()
                    self.assertTrue(finished.wait(1))
