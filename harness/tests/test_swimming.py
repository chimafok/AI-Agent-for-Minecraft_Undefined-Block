"""Verify the task loop uses official controls to cross the water boundary."""
import json
import tempfile
from math import pi
from pathlib import Path
from unittest import TestCase

from mcagent.api import MinecraftError
from mcagent.curriculum import CurriculumPlanner
from mcagent.runner import FakeAPI, Runner
from mcagent.skills.swimming import SwimRoute, swim_control
from test_curriculum import snapshot


class SwimmingTest(TestCase):
    def test_mining_resumes_after_surfacing_and_swimming_toward_the_old_shore(self):
        class Pond(FakeAPI):
            def __init__(self):
                super().__init__()
                self.items["stone_pickaxe"] = 1
                self.pos = [0.5, 64, 0.5]
                self.wet = False
                self.submerged = False
                self.shore_reached = False
                self.writes = []

            def observe(self, name, args=None):
                if name == "status":
                    result = super().observe(name, args)
                    return {**result, "pos": self.pos, "in_water": self.wet,
                            "submerged": self.submerged, "on_ground": not self.wet}
                if name == "find_blocks":
                    ore = [1, 64, 0] if self.shore_reached else [0, 56, 10]
                    return {"blocks": [{"name": "iron_ore", "pos": ore},
                                       {"name": "stone", "pos": [1, 63, 0]}]}
                return super().observe(name, args)

            def act(self, name, args):
                self.writes.append((name, args))
                if name == "move_to":
                    if self.wet:
                        raise AssertionError("Mining pathfinder ran while wet")
                    self.pos = [2.5, 61, 0.5]
                    self.wet = self.submerged = True
                    raise MinecraftError("timeout", "Path reached the pond", {"http_status": 200})
                if name == "control":
                    if self.submerged:
                        self.pos = [2.5, 62.5, 0.5]
                        self.submerged = False
                    else:
                        self.pos = [0.5, 64, 0.5]
                        self.wet = False
                        self.shore_reached = True
                    return {"pos": self.pos, "in_water": self.wet}
                if name == "dig" and self.shore_reached:
                    self.items["raw_iron"] += 1
                    return {"dug": "iron_ore", "gained": {"raw_iron": 1}}
                raise AssertionError((name, args))

        api = Pond()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "pond.jsonl"
            outcome = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron", max_steps=6,
                             sleep=lambda _: None, log_file=log).run()
            traces = [row for line in log.read_text("utf-8").splitlines()
                      if (row := json.loads(line))["type"] == "trace"]
        self.assertEqual(outcome, "complete")
        self.assertEqual([name for name, _ in api.writes], ["move_to", "control", "control", "dig"])
        self.assertEqual(api.writes[1][1], {"jump": True, "ms": 1100})
        self.assertEqual(api.writes[2][1], {"forward": True, "jump": True, "yaw": pi / 2, "ms": 1100})
        self.assertTrue(traces[1]["execution"]["verification"]["in_water"])
        self.assertTrue(traces[2]["execution"]["verification"]["dry"])

    def test_failed_swim_heading_is_replaced(self):
        class BlockedBank(FakeAPI):
            def __init__(self):
                super().__init__()
                self.pos = [0.5, 62, 0.5]
                self.wet = True
                self.moves = []

            def observe(self, name, args=None):
                if name == "status":
                    return {**super().observe(name, args), "pos": self.pos, "in_water": self.wet,
                            "submerged": False, "on_ground": not self.wet}
                if name == "find_blocks":
                    return {"blocks": [{"name": "grass_block", "pos": [0, 61, -1]}]}
                return super().observe(name, args)

            def act(self, name, args):
                if name != "control":
                    raise AssertionError(name)
                self.moves.append(args["yaw"])
                if len(self.moves) == 2:
                    self.pos = [2.5, 63, 0.5]
                    self.wet = False
                    self.items["raw_iron"] += 1
                return {"pos": self.pos, "in_water": self.wet}

        api = BlockedBank()
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron",
                            max_steps=4, sleep=lambda _: None, log_file=Path(directory) / "bank.jsonl")
            self.assertEqual(runner.run(), "complete")
        self.assertEqual(api.moves, [0, -pi / 2])

    def test_surface_failure_tries_a_sideways_swim(self):
        obs = snapshot([0.5, 60, 0.5], blocks=[])
        obs["world"]["status"].update(in_water=True, submerged=True)
        planner = CurriculumPlanner(goal_item="raw_iron")
        first = planner.decide(obs)
        obs["recent"] = [{**first, "water_cell": [0, 0], "error": {"code": "postcondition_failed"}}]
        second = planner.decide(obs)
        self.assertEqual(first["reason"], "leave_water surface")
        self.assertEqual(second["reason"], "leave_water shore")
        self.assertTrue(second["args"]["forward"])

    def test_swim_cycle_counts_verified_strokes_and_rejects_both_banks(self):
        route = SwimRoute()
        banks = [[-1.5, 63, 0.5], [2.5, 63, 0.5]]
        recent = []
        for step in range(6):
            bank = banks[step % 2]
            recent.append({"reason": "leave_water shore", "action": "control",
                           "args": {"yaw": pi / 2 if step % 2 else -pi / 2, "shore_at": bank}})
            x = 0.7 if step % 3 == 0 else 1.1
            loop = route.observe([x, 62, 0.5], recent)
        self.assertTrue(loop)
        self.assertEqual(route.snapshot()["rejected_banks"], [(-2, 0), (2, 0)])
        obs = snapshot([0.7, 62, 0.5], blocks=[])
        obs["world"]["status"].update(in_water=True, submerged=False)
        _, args = swim_control(obs["world"], recent, banks[0], route.snapshot())
        self.assertTrue(args["swim_search"])

    def test_exploration_changes_heading_after_swimming_twenty_blocks_offshore(self):
        route = SwimRoute()
        move = {"reason": "leave_water shore", "action": "control",
                "args": {"yaw": 0, "swim_search": True}, "swim_start": [0.5, 62, 0.5]}
        route.observe([0.5, 62, -21.5], [move])
        obs = snapshot([0.5, 62, -21.5], blocks=[])
        _, args = swim_control(obs["world"], [], None, route.snapshot())
        self.assertNotEqual(args["yaw"], 0)

    def test_low_oxygen_checks_the_ceiling_before_another_heading(self):
        obs = snapshot([0.5, 61, 0.5], blocks=[("stone", [0, 63, 0])],
                       counts={"stone_pickaxe": 1})
        obs["world"]["status"].update(in_water=True, submerged=True, oxygen=2)
        decision = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(decision, {"reason": "leave_water_clear obstruction", "action": "dig",
                                    "args": {"pos": [0, 63, 0], "collect": False}})

    def test_blocked_swimming_checks_and_clears_a_ceiling_then_retries(self):
        cell = [0, 63, 0]
        obs = snapshot([0.5, 61, 0.5], blocks=[], counts={"stone_pickaxe": 1})
        obs["world"]["status"].update(in_water=True, submerged=True)
        failures = [{"reason": "leave_water shore", "action": "control", "args": {"yaw": yaw},
                     "water_cell": [0, 0], "error": {"code": "postcondition_failed"}}
                    for yaw in (None, 0, -pi / 2, pi, pi / 2)]
        obs["recent"] = failures
        planner = CurriculumPlanner(goal_item="raw_iron")
        probe = planner.decide(obs)
        self.assertEqual((probe["action"], probe["args"]["pos"]), ("get_block", cell))

        obs["world"] = snapshot([0.5, 61, 0.5], blocks=[("stone", cell)],
                                counts={"stone_pickaxe": 1})["world"]
        obs["world"]["status"].update(in_water=True, submerged=True)
        clearing = planner.decide(obs)
        self.assertEqual((clearing["action"], clearing["args"]), ("dig", {"pos": cell, "collect": False}))
        obs["recent"] = [*failures, clearing]
        self.assertEqual(planner.decide(obs)["reason"], "leave_water surface")

    def test_bob_over_water_keeps_swimming_and_ignores_the_route_that_entered_water(self):
        class Shore(FakeAPI):
            def __init__(self):
                super().__init__()
                self.pos = [0.5, 64, 0.5]
                self.wet = False
                self.grounded = True
                self.stroke = 0
                self.writes = []
                self.items["stone_pickaxe"] = 1

            def observe(self, name, args=None):
                if name == "status":
                    return {**super().observe(name, args), "pos": self.pos, "in_water": self.wet,
                            "submerged": False, "on_ground": self.grounded}
                if name == "find_blocks":
                    blocks = [{"name": "iron_ore", "pos": [5, 63, 0]}]
                    if self.stroke >= 2:
                        blocks.extend([{"name": "iron_ore", "pos": [2, 64, -1]},
                                       {"name": "stone", "pos": [2, 63, -1]}])
                    return {"blocks": blocks}
                return super().observe(name, args)

            def act(self, name, args):
                self.writes.append((name, args))
                if name == "move_to" and not self.stroke:
                    self.pos = [2.5, 62.5, 0.5]
                    self.wet, self.grounded = True, False
                    raise MinecraftError("timeout", "Entered the water", {"http_status": 200})
                if name == "control":
                    self.stroke += 1
                    self.wet = False
                    self.grounded = self.stroke >= 2
                    self.pos = [2.0 if self.grounded else 2.3, 64, 0.5]
                    return {"pos": self.pos, "in_water": False}
                if name == "dig" and args["pos"] == [2, 64, -1] and self.grounded:
                    self.items["raw_iron"] += 1
                    return {"dug": "iron_ore", "gained": {"raw_iron": 1}}
                raise AssertionError((name, args))

        api = Shore()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "shore.jsonl"
            result = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron",
                            max_steps=6, sleep=lambda _: None, log_file=log).run()
            traces = [r for line in log.read_text("utf-8").splitlines()
                      if (r := json.loads(line))["type"] == "trace"]
        self.assertEqual(result, "complete")
        self.assertEqual([name for name, _ in api.writes], ["move_to", "control", "control", "dig"])
        self.assertFalse(traces[1]["execution"]["verification"]["dry"])
        self.assertTrue(traces[2]["observation"]["leaving_water"])
        self.assertTrue(traces[2]["execution"]["verification"]["dry"])
        self.assertEqual(traces[-1]["observation"]["wet_ores"], {"raw_iron": [[5, 63, 0]]})
