"""低血量受伤后的撤退、恢复后续跑及失败边界。"""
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
    def __init__(self, *, health=4, food=12, bread=1, enemy=None, regeneration=True, hurt=False):
        super().__init__()
        self.health, self.food, self.pos = health, food, [0.5, 64, 0.5]
        self.enemy, self.regeneration = enemy, regeneration
        self.items.update(oak_log=1)
        if bread:
            self.items["bread"] = bread
        self.alive, self.blocks = True, {}
        self.hurt_events = [{"type": "hurt", "seq": 2}] if hurt else []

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
            return {"events": [{"seq": 1, "type": "spawn"}, *self.hurt_events],
                    "last_seq": max((event["seq"] for event in self.hurt_events), default=1)}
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

    def test_steady_low_health_uses_normal_planner_without_emergency(self):
        api = RecoveryAPI(health=5, food=17, regeneration=False)
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["craft", "craft"])
        self.assertFalse(any(row["type"] == "emergency" for row in rows))

    def test_unknown_attacker_retreats_and_hands_back_task_while_still_low(self):
        api = RecoveryAPI(health=5, food=17, regeneration=False, hurt=True)
        outcome, rows, _, clock = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["move_to", "craft", "craft"])
        self.assertEqual(api.health, 5)
        self.assertEqual(api.items["bread"], 1)
        self.assertGreaterEqual(clock.now, 2)
        self.assertTrue(any(row["type"] == "survival_resumed" for row in rows))

    def test_retreat_increases_distance_on_verified_ground_before_resuming(self):
        enemy = [0.5, 64, 2.1]
        api = RecoveryAPI(health=10, food=20, bread=0, hurt=True, enemy=enemy)
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertGreater(math.dist(api.pos, enemy), 6)
        self.assertEqual(api.actions, ["move_to", "move_to", "move_to", "craft", "craft"])
        moves = [row for row in rows if row["type"] == "survival_action"]
        self.assertTrue(all(row["execution"]["verification"]["verified"] for row in moves))

    def test_retreat_uses_first_cell_when_the_second_is_blocked(self):
        api = RecoveryAPI(health=10, food=20, bread=0, hurt=True, enemy=[0.5, 64, 2.1])
        api.blocks[(0, 63, -2)] = "air"
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        first = next(row for row in rows if row["type"] == "survival_action")
        self.assertEqual(first["decision"]["retreat_path"], [[0.5, 64, -0.5]])
        checks = next(row for row in rows if row["type"] == "survival_retreat_checks")
        self.assertIn({"pos": [0, 63, -2], "block": "air", "reason": "unsafe_floor"},
                      checks["result"]["rejected"])

    def test_retreat_replans_one_step_when_the_enemy_moves_before_dispatch(self):
        class MovingEnemyAPI(RecoveryAPI):
            checks = 0

            def observe(self, name, args=None):
                if name == "get_entities" and (args or {}).get("radius") == 16:
                    self.checks += 1
                    if self.checks == 2:
                        self.enemy = [0.5, 64, -2.1]
                return super().observe(name, args)

        api = MovingEnemyAPI(health=9, food=17, hurt=True, enemy=[0.5, 64, 2.1])
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        rejected, retried, *_ = [row for row in rows if row["type"] == "survival_action"]
        self.assertEqual(rejected["error"]["details"]["reason"], "insufficient_threat_distance")
        self.assertFalse(rejected["execution"]["action_sent"])
        self.assertEqual(retried["step"], rejected["step"])
        self.assertEqual(retried["decision"]["retreat_path"], [[0.5, 64, 1.5]])
        self.assertTrue(retried["execution"]["verification"]["verified"])
        self.assertFalse(any(row["type"] == "session_paused" for row in rows))

    def test_retreat_checks_one_block_slopes_and_the_full_clearance(self):
        class SlopeAPI(RecoveryAPI):
            def observe(self, name, args=None):
                if name == "get_block":
                    pos = args["pos"]
                    return {"name": self.blocks.get(tuple(pos), "air"), "pos": pos}
                return super().observe(name, args)

            def act(self, name, args):
                result = super().act(name, args)
                if name == "move_to" and self.actions.count("move_to") == 2:
                    self.enemy = None
                return result

        for dy in (1, -1):
            for blocked in (False, True):
                with self.subTest(dy=dy, blocked=blocked):
                    api = SlopeAPI(health=10, food=20, bread=0, hurt=True, enemy=[0.5, 64, 2.1])
                    api.blocks[(0, 63, 0)] = "stone"
                    api.blocks[(0, 63 + dy, -1)] = "stone"
                    api.blocks[(0, 63 + 2 * dy, -2)] = "stone"
                    if blocked:
                        clearance = (0, 66, 0) if dy == 1 else (0, 65, -1)
                        api.blocks[clearance] = "stone"
                    outcome, rows, _, _ = self.run_case(api)
                    if blocked:
                        self.assertEqual(outcome, "hurt_emergency")
                        self.assertEqual(api.actions, [])
                        checks = next(row for row in rows if row["type"] == "survival_retreat_checks")
                        reason = "blocked_jump" if dy == 1 else "blocked_descent"
                        self.assertIn({"pos": list(clearance), "block": "stone", "reason": reason},
                                      checks["result"]["rejected"])
                    else:
                        self.assertEqual(outcome, "complete")
                        self.assertEqual(api.actions, ["move_to", "move_to", "craft", "craft"])
                        moves = [row for row in rows if row["type"] == "survival_action"]
                        self.assertEqual([row["decision"]["args"]["pos"] for row in moves],
                                         [[0.5, 64 + dy, -0.5], [0.5, 64 + 2 * dy, -1.5]])
                        self.assertTrue(all(row["execution"]["verification"]["verified"] for row in moves))

    def test_new_unidentified_hits_keep_retreating_until_two_seconds_quiet(self):
        class RepeatedHitAPI(RecoveryAPI):
            def tick(self, seconds):
                if len(self.hurt_events) < 3:
                    seq = self.hurt_events[-1]["seq"] + 1
                    self.hurt_events.append({"type": "hurt", "seq": seq})
                    self.health -= 1

        api = RepeatedHitAPI(health=9, food=17, regeneration=False, hurt=True)
        outcome, rows, _, clock = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["move_to", "move_to", "move_to", "craft", "craft"])
        self.assertEqual(api.health, 7)
        self.assertEqual(clock.now, 4)
        self.assertEqual(sum(row["type"] == "survival_resumed" for row in rows), 1)

    def test_void_floor_blocks_retreat_instead_of_guessing_safe_coordinates(self):
        class VoidAPI(RecoveryAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "get_block" and args["pos"][1] == 63 and args["pos"] != [0, 63, 0]:
                    result["name"] = "air"
                return result
        api = VoidAPI(health=10, food=20, bread=0, hurt=True, enemy=[0.5, 64, 2.1])
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "hurt_emergency")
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

    def test_busy_action_is_stopped_once_and_logged_before_retreat(self):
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
        api = BusyAPI(hurt=True)
        outcome, rows, runner, _ = self.run_case(api)
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["stop", "move_to", "craft", "craft"])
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
        api = StillBusyAPI(hurt=True)
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "hurt_emergency")
        self.assertEqual(rows[-1]["survival_reason"], "survival_busy")
        self.assertEqual(api.actions, ["stop"])

    def test_incomplete_event_history_prevents_recovery_writes_and_resuming(self):
        class BacklogAPI(RecoveryAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "events" and args and args.get("since"):
                    result["has_more"] = True
                return result
        api = BacklogAPI(hurt=True)
        outcome, rows, _, _ = self.run_case(api)
        self.assertEqual(outcome, "hurt_emergency")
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
        self.assertEqual(api.actions, ["craft", "move_to"])
        self.assertTrue(runner.executor.has_pending)
        self.assertEqual(rows[-1]["why"], "survival_recovered_pending")

    def test_confirmed_interrupted_move_allows_planning_after_retreat(self):
        class InterruptedMoveAPI(RecoveryAPI):
            def act(self, name, args):
                if name == "move_to" and not self.actions:
                    self.actions.append(name)
                    self.health = 9
                    raise MinecraftError("interrupted", "受伤打断", {"cause": "hurt"})
                return super().act(name, args)

        class MoveFirstPlanner(CountingPlanner):
            def decide(self, observation):
                if not self.calls:
                    self.calls += 1
                    return {"reason": "走向已观察的树", "action": "move_to",
                            "args": {"pos": [2, 64, 0], "range": 0.5}}
                return super().decide(observation)

        api = InterruptedMoveAPI(health=20, regeneration=False)
        outcome, rows, runner, _ = self.run_case(api, planner=MoveFirstPlanner())
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.actions, ["move_to", "move_to", "craft", "craft"])
        self.assertFalse(runner.executor.has_pending)
        move = next(row for row in rows if row["type"] == "trace")
        self.assertEqual(move["execution"]["status"], "failed")
        self.assertTrue(move["execution"]["verification"]["resolved_after_uncertainty"])
        self.assertTrue(any(row["type"] == "survival_resumed" for row in rows))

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
        self.assertEqual(api.actions, ["craft", "move_to"])
        self.assertFalse(runner.executor.has_pending)
        self.assertTrue(any(row["type"] == "survival_pending_resolved" for row in rows))

    def test_death_during_retreat_does_not_resume_old_task(self):
        class DiesDuringRetreatAPI(RecoveryAPI):
            def act(self, name, args):
                result = super().act(name, args)
                self.alive = False
                self.items.clear()
                return result
        api = DiesDuringRetreatAPI(hurt=True)
        outcome, rows, runner, _ = self.run_case(api)
        self.assertEqual(outcome, "dead")
        self.assertEqual(api.actions, ["move_to"])
        self.assertEqual(runner.known_positions, set())
        self.assertTrue(any(row["type"] == "lifecycle" for row in rows))

    def test_recovery_actions_share_the_total_step_budget(self):
        api = RecoveryAPI(hurt=True)
        outcome, _, _, _ = self.run_case(api, max_steps=2)
        self.assertEqual(outcome, "step_budget")
        self.assertEqual(api.actions, ["move_to"])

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
            outcome, rows, _, _ = self.run_case(api, planner=planner, max_seconds=4)
            self.assertEqual(outcome, "time_budget")
            self.assertTrue(any(row["type"] == "planning_wait" for row in rows))
            self.assertFalse(finished.is_set())
            self.assertEqual(api.actions, ["move_to"])
            self.assertEqual(planner.calls, 1)
            self.assertEqual(api.health, 4)
        finally:
            release.set()
            self.assertTrue(finished.wait(1))
