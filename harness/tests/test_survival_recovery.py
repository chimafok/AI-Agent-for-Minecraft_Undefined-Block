"""补血、地面撤退、恢复后续跑及恢复失败边界的离线场景。"""
import json
import math
import tempfile
from pathlib import Path
from threading import Event
from unittest import TestCase

from mcagent.api import MinecraftError, TransportError
from mcagent.executor import Executor
from mcagent.perception import observe_world
from mcagent.runner import FakeAPI, Runner, ScriptedPlanner


class Clock:
    def __init__(self):
        self.now, self.tick = 0, lambda seconds: None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        self.tick(seconds)


class RecoveryAPI(FakeAPI):
    def __init__(self, *, health=4, food=12, bread=1, enemy=None, regeneration=True):
        super().__init__()
        self.health, self.food, self.pos = health, food, [0.5, 64, 0.5]
        self.enemy, self.regeneration = enemy, regeneration
        self.items.update(oak_log=1)
        if bread:
            self.items["bread"] = bread
        self.alive, self.blocks = True, {}

    def tick(self, seconds):
        if self.regeneration and self.food >= 18:
            self.health = min(20, self.health + 2 * seconds)

    def observe(self, name, args=None):
        if name == "get_block":
            pos = args["pos"]
            return {"name": self.blocks.get(tuple(pos), "grass_block" if pos[1] == 63 else "air"), "pos": list(pos)}
        if name == "get_entities":
            return {"entities": [{"id": 7, "name": "zombie", "type": "hostile", "pos": list(self.enemy)}]
                    if self.enemy is not None else []}
        if name == "events":
            return {"events": [{"seq": 1, "type": "spawn"}], "last_seq": 1}
        result = super().observe(name, args)
        if name == "status":
            result.update(pos=list(self.pos), health=self.health, food=self.food, alive=self.alive)
        return result

    def act(self, name, args):
        if name == "use_item":
            self.actions.append(name)
            self.items[args["item"]] -= 1
            self.food = 20
            return {"used": args["item"], "food": 20}
        if name == "move_to":
            self.actions.append(name)
            self.pos = list(args["pos"])
            return {"pos": list(self.pos)}
        return super().act(name, args)


class CountingPlanner(ScriptedPlanner):
    def __init__(self):
        self.calls = 0

    def decide(self, observation):
        self.calls += 1
        return super().decide(observation)


class SurvivalRecoveryTest(TestCase):
    def run_case(self, api, *, planner=None, **kwargs):
        clock, planner = Clock(), planner or CountingPlanner()
        clock.tick = api.tick
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "trace.jsonl"
            executor = Executor(api, clock=clock, sleep=clock.sleep, verification_interval=0)
            runner = Runner(api, planner, executor=executor, clock=clock, sleep=clock.sleep,
                            log_file=log, max_steps=kwargs.pop("max_steps", 12), **kwargs)
            outcome = runner.run()
            rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        return outcome, rows, runner, clock

    def test_eat_then_observe_real_health_gain_and_resume_workbench_task(self):
        api = RecoveryAPI()
        outcome, rows, runner, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["use_item", "craft", "craft"])
        self.assertEqual(api.items["crafting_table"], 1)
        self.assertGreaterEqual(api.health, 8)
        self.assertIsNone(runner.executor.emergency)
        self.assertTrue(any(row["type"] == "survival_resumed" for row in rows))
        recovery = next(row for row in rows if row["type"] == "survival_recovery")
        self.assertEqual(recovery["result"]["status"], "recovered")

    def test_retreat_increases_distance_on_verified_ground_before_resuming(self):
        enemy = [0.5, 64, 2.1]
        api = RecoveryAPI(health=10, food=20, bread=0, enemy=enemy)
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertGreater(math.dist(api.pos, enemy), 6)
        self.assertEqual(api.actions, ["move_to", "move_to", "move_to", "craft", "craft"])
        moves = [row for row in rows if row["type"] == "survival_action"]
        self.assertTrue(all(row["execution"]["verification"]["verified"] for row in moves))

    def test_no_food_and_no_healing_does_not_claim_recovery(self):
        api = RecoveryAPI(food=17, bread=0)
        planner = CountingPlanner()
        outcome, rows, _, clock = self.run_case(api, planner=planner)
        self.assertEqual(outcome, "low_health")
        self.assertEqual(rows[-1]["survival_reason"], "survival_no_food")
        self.assertEqual(api.actions, [])
        self.assertEqual(planner.calls, 0)
        self.assertLessEqual(clock.now, 3)

    def test_natural_health_gain_is_observed_even_without_food_items(self):
        api = RecoveryAPI(food=19, bread=0)
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertNotIn("use_item", api.actions)
        self.assertTrue(any(row["type"] == "survival_wait" for row in rows))

    def test_void_floor_blocks_retreat_instead_of_guessing_safe_coordinates(self):
        class VoidAPI(RecoveryAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "get_block" and args["pos"][1] == 63 and args["pos"] != [0, 63, 0]:
                    result["name"] = "air"
                return result
        api = VoidAPI(health=10, food=20, bread=0, enemy=[0.5, 64, 2.1])
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "nearby_hostile")
        self.assertEqual(rows[-1]["survival_reason"], "no_verified_retreat")
        self.assertEqual(api.actions, [])

    def test_retreat_checks_intermediate_cells_and_head_space(self):
        api, clock = RecoveryAPI(), Clock()
        world = observe_world(api)
        executor = Executor(api, clock=clock)
        api.blocks[(1, 63, 0)] = "air"
        self.assertFalse(executor.validate_retreat(world, [2.5, 64, 0.5], deadline=10))
        api.blocks[(1, 63, 0)] = "grass_block"
        api.blocks[(1, 65, 0)] = "stone"
        self.assertFalse(executor.validate_retreat(world, [2.5, 64, 0.5], deadline=10))
        self.assertFalse(executor.validate_retreat(world, [99.5, 64, 0.5], deadline=10))
        self.assertEqual(api.actions, [])

    def test_lost_eating_reply_is_not_replayed(self):
        class LostFoodAPI(RecoveryAPI):
            apply = False
            def act(self, name, args):
                if name == "use_item":
                    if self.apply:
                        super().act(name, args)
                    else:
                        self.actions.append(name)
                    raise TransportError("食物响应丢失")
                return super().act(name, args)
        for apply in (False, True):
            with self.subTest(applied=apply):
                api = LostFoodAPI()
                api.apply = apply
                outcome, rows, _, _ = self.run_case(api)
                self.assertEqual(api.actions.count("use_item"), 1)
                self.assertEqual(outcome, "complete" if apply else "low_health")
                if not apply:
                    self.assertEqual(rows[-1]["survival_reason"], "survival_action_unknown")

    def test_food_consumption_without_health_gain_times_out(self):
        api = RecoveryAPI(regeneration=False)
        outcome, rows, _, clock = self.run_case(api)
        self.assertEqual(outcome, "low_health")
        self.assertEqual(rows[-1]["survival_reason"], "survival_time_budget")
        self.assertEqual(api.actions, ["use_item"])
        self.assertEqual(clock.now, 30)

    def test_golden_apple_at_full_hunger_is_used_once_before_waiting_for_health(self):
        api = RecoveryAPI(food=20, bread=0)
        api.items["golden_apple"] = 3
        outcome, _, _, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions.count("use_item"), 1)
        self.assertEqual(api.items["golden_apple"], 2)

    def test_busy_action_is_stopped_once_and_logged_before_eating(self):
        class BusyAPI(RecoveryAPI):
            busy = "move_to"
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["busy"] = self.busy
                return result
            def act(self, name, args):
                if name == "stop":
                    self.actions.append(name)
                    self.busy = None
                    return {"stopped": True, "released": True, "action": "move_to"}
                return super().act(name, args)
        api = BusyAPI()
        outcome, rows, runner, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["stop", "use_item", "craft", "craft"])
        self.assertEqual(runner._survival_actions, 2)
        self.assertEqual(len([row for row in rows if row["type"] == "survival_stop"]), 1)

    def test_stop_without_released_lock_does_not_send_recovery_action(self):
        class StillBusyAPI(RecoveryAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["busy"] = "move_to"
                return result
            def act(self, name, args):
                if name == "stop":
                    self.actions.append(name)
                    return {"stopped": True, "released": False}
                return super().act(name, args)
        api = StillBusyAPI()
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "low_health")
        self.assertEqual(rows[-1]["survival_reason"], "survival_busy")
        self.assertEqual(api.actions, ["stop"])

    def test_incomplete_event_history_prevents_recovery_writes_and_resuming(self):
        class BacklogAPI(RecoveryAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "events" and args and args.get("since"):
                    result["has_more"] = True
                return result
        api = BacklogAPI()
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "low_health")
        self.assertEqual(rows[-1]["survival_reason"], "safety_history_incomplete")
        self.assertEqual(api.actions, [])

    def test_original_unknown_action_is_not_replayed_after_survival_actions(self):
        class UnknownCraftAPI(RecoveryAPI):
            def act(self, name, args):
                if name == "craft":
                    self.actions.append(name)
                    self.health = 4
                    raise MinecraftError("interrupted", "受伤打断", {"cause": "hurt"})
                return super().act(name, args)
        api = UnknownCraftAPI(health=20)
        api.items.clear()
        api.items.update(oak_planks=4, bread=1)
        outcome, rows, runner, _ = self.run_case(api)
        self.assertEqual(outcome, "survival_recovered_pending")
        self.assertEqual(api.actions, ["craft", "use_item"])
        self.assertTrue(runner.executor.has_pending)
        self.assertEqual(rows[-1]["why"], "survival_recovered_pending")

    def test_late_original_success_is_resolved_before_recovery_writes(self):
        class LateCraftAPI(RecoveryAPI):
            hidden = 0
            def act(self, name, args):
                if name == "craft":
                    super().act(name, args)
                    self.health, self.hidden = 4, 1
                    raise TransportError("原动作响应丢失")
                return super().act(name, args)
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "inventory" and self.hidden:
                    self.hidden -= 1
                    result["items"] = [item for item in result["items"] if item["name"] != "crafting_table"]
                return result
        api = LateCraftAPI(health=20)
        api.items.clear()
        api.items.update(oak_planks=4, bread=1)
        outcome, rows, runner, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["craft", "use_item"])
        self.assertFalse(runner.executor.has_pending)
        self.assertTrue(any(row["type"] == "survival_pending_resolved" for row in rows))

    def test_death_during_eating_does_not_resume_old_task(self):
        class DiesWhileEatingAPI(RecoveryAPI):
            def act(self, name, args):
                result = super().act(name, args)
                self.alive = False
                self.items.clear()
                return result
        api = DiesWhileEatingAPI()
        outcome, rows, runner, _ = self.run_case(api)
        self.assertEqual(outcome, "dead")
        self.assertEqual(api.actions, ["use_item"])
        self.assertEqual(runner.known_positions, set())
        self.assertTrue(any(row["type"] == "lifecycle" for row in rows))

    def test_recovery_actions_share_the_total_step_budget(self):
        api = RecoveryAPI()
        outcome, _, _, _ = self.run_case(api, max_steps=2)
        self.assertEqual(outcome, "step_budget")
        self.assertEqual(api.actions, ["use_item"])

    def test_recovered_actor_does_not_start_second_model_request_while_first_is_pending(self):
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
        class HurtWhilePlanningAPI(RecoveryAPI):
            hurt = False
            def observe(self, name, args=None):
                if name == "status" and started.is_set() and not self.hurt:
                    self.health, self.hurt = 4, True
                return super().observe(name, args)
        api, planner = HurtWhilePlanningAPI(health=20), SlowPlanner()
        try:
            outcome, _, _, _ = self.run_case(api, planner=planner)
            self.assertEqual(outcome, "survival_recovered_waiting_model")
            self.assertFalse(finished.is_set())
            self.assertEqual(api.actions, ["use_item"])
            self.assertEqual(planner.calls, 1)
            self.assertGreaterEqual(api.health, 8)
        finally:
            release.set()
            self.assertTrue(finished.wait(1))
