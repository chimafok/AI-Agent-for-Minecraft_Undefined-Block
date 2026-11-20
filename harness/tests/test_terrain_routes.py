"""Exercise terrain access for arbitrary drops and returning up a recorded step."""
import json
import tempfile
from math import dist
from pathlib import Path
from unittest import TestCase

from mcagent.curriculum import CurriculumPlanner, SkillLibrary, SkillStep
from mcagent.runner import FakeAPI, ORE_ATTEMPT_LIMIT, Runner
from mcagent.skills.navigation import descent_step, load_access_parents
from test_curriculum import snapshot


class TerrainGame(FakeAPI):
    def observe(self, name, args=None):
        if name == "status":
            return {**super().observe(name, args), "pos": self.pos, "on_ground": True,
                    "username": "terrain-test"}
        if name == "find_blocks":
            types = (args or {}).get("types", self.terrain.values())
            return {"blocks": [{"name": block, "pos": list(pos)} for pos, block in self.terrain.items()
                               if block in types]}
        if name == "get_block":
            return {"name": self.terrain.get(tuple(args["pos"]), "air"), "pos": args["pos"]}
        return super().observe(name, args)


class TerrainRouteTest(TestCase):
    def test_nonprogressing_ore_opening_defers_the_whole_nearby_vein(self):
        ore = (0, 64, 4)
        api = TerrainGame()
        api.pos, api.terrain = [0.5, 64, 0.5], {ore: "iron_ore", (1, 64, 4): "iron_ore",
                                               (1, 64, -1): "iron_ore"}
        api.items["stone_pickaxe"] = 1
        with tempfile.TemporaryDirectory() as directory:
            planner = CurriculumPlanner(goal_item="raw_iron")
            runner = Runner(api, planner, log_file=Path(directory) / "vein.jsonl")
            obs = runner.observe(1)
            planner.last_info = {"ore": ore}
            action = {"reason": "open_ore_access raw_iron", "action": "get_block", "args": {"pos": [0, 65, 1]}}
            effect = {"status": "success", "verification": {"verified": True, "kind": "observation"}}
            for step in range(1, ORE_ATTEMPT_LIMIT + 1):
                runner._remember_gathering(action, effect, obs)
                runner._record_effect(action, effect, step)
            obs = runner.observe(ORE_ATTEMPT_LIMIT + 1)
            self.assertEqual(obs["deferred_veins"], {"raw_iron": [ore]})
            self.assertNotIn("gathering", obs)
            planner.decide(obs)
            self.assertEqual(planner.last_info["ore"], (1, 64, -1))

    def test_reversed_walking_edge_cannot_be_retried_with_another_command(self):
        api = TerrainGame()
        a, b = [0, 64, 0], [1, 63, 0]
        api.pos, api.terrain = a, {(0, 63, 0): "dirt", (1, 62, 0): "stone"}
        with tempfile.TemporaryDirectory() as directory:
            planner = CurriculumPlanner(goal_item="raw_iron")
            runner = Runner(api, planner, log_file=Path(directory) / "reversal.jsonl")
            runner.observe(1)
            out = {"reason": "seek_ore raw_iron", "action": "move_to", "args": {"pos": b}}
            back = {"reason": "escape_terrain raw_iron", "action": "control", "args": {"land_at": a}}
            for step, (decision, start, end) in enumerate(((out, a, b), (back, b, a)), 1):
                runner._record_effect(decision, {"status": "success", "verification": {
                    "verified": True, "kind": "position", "start_pos": start, "actual_pos": end,
                }}, step)
            obs = runner.observe(3)
            self.assertTrue(obs["navigation_cycle"])
            self.assertEqual(obs["blocked_route_edges"], [(tuple(a), tuple(b))])
            skills = SkillLibrary(obs)
            for action, args in (("move_to", {"pos": b}), ("control", {"land_at": b})):
                self.assertFalse(skills.allowed(SkillStep("open_ore_access", "raw_iron", action, args)))
                self.assertTrue(skills.allowed(SkillStep("evade", "zombie", action, args)))

    def test_three_failed_routes_offer_local_exits_to_the_model_in_hybrid_mode(self):
        class Model:
            timeout = 1

            def choose_skill(self, context, choices, *, timeout):
                self.context, self.choices = context, choices
                return 1

        obs = snapshot([0.5, 64, 0.5], counts={"wooden_pickaxe": 1},
                       blocks=[("stone", [0, 63, 0]), ("stone", [1, 64, 0]), ("stone", [-1, 64, 0])])
        obs["navigation_failures"] = 3
        model = Model()
        planner = CurriculumPlanner(model, goal_item="oak_log")
        result = planner.decide(obs)
        self.assertEqual(planner.model_calls, 1)
        self.assertEqual(planner.last_info["source"], "model_skill")
        self.assertEqual(model.context["failed_routes"], 3)
        self.assertEqual(result["reason"], "escape_terrain oak_log")
        self.assertEqual(result["args"]["pos"], model.choices[1]["position"])
        planner.decide(obs)
        self.assertEqual(planner.model_calls, 1)

    def test_backtrack_repairs_a_missing_stair_support(self):
        obs = snapshot([1.5, 68, 0.5], counts={"cobblestone": 1},
                       blocks=[("air", [0, 68, 0]), ("stone", [0, 67, 0])])
        obs.update(access_parent=[0, 69, 0], navigation_failures=3)
        result = CurriculumPlanner(goal_item="oak_log").decide(obs)
        self.assertEqual(result, {"reason": "backtrack oak_log", "action": "place",
                                  "args": {"pos": [0, 68, 0], "item": "cobblestone"}})

    def test_new_descent_does_not_remove_a_stair_support_reserved_for_the_return(self):
        support = (0, 67, 0)
        stone = {"name": "stone", "dig": {}}
        blocks = {support: stone, (0, 66, 0): stone}
        action = descent_step((1, 68, 0), [0, 62, 0], blocks, {"stone_pickaxe": 1},
                              lambda *_: True, reserved={support})
        self.assertIsNotNone(action)
        self.assertNotEqual(action[1]["pos"][0], 0)

    def test_revisited_junction_tries_the_open_mining_route_before_backtracking(self):
        ore = [2, 48, 0]
        obs = snapshot([0.5, 52, 0.5], counts={"stone_pickaxe": 1},
                       blocks=[("iron_ore", ore), ("stone", [1, 49, 0]), ("stone", [-1, 52, 0]),
                               ("air", [2, 50, 0]), ("air", [2, 49, 0]),
                               *(("air", [1, y, 0]) for y in range(50, 54))])
        obs.update(navigation_cycle=True, access_parent=[-1, 53, 0],
                   gathering={"phase": "ore", "item": "raw_iron", "pos": ore})
        obs["world"]["status"]["on_ground"] = True
        result = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(result["reason"], "open_ore_access raw_iron")
        self.assertEqual(result["args"]["pos"], [1, 50, 0])

    def test_scout_revisits_a_junction_and_water_only_blocks_one_entrance(self):
        obs = snapshot([0.5, 64, 0.5], blocks=[])
        obs["surveyed_chunks"] = [(0, 0), (0, -1)]
        obs["blocked_scout_edges"] = [((0, 0), neighbor) for neighbor in ((1, 0), (-1, 0), (0, 1))]
        obs["scout_anchors"] = [[3, 64, -2]]
        action = SkillLibrary(obs).scout("raw_iron")[0]
        self.assertEqual(action.args["pos"], [3, 64, -2])
        self.assertTrue(action.args["waypoint"])
        obs["world"]["status"]["pos"] = [24.5, 64, 24.5]
        options = SkillLibrary(obs).scout("raw_iron", [(24, 50, 8)])
        self.assertEqual((options[0].args["x"], options[0].args["z"]), (24, 8))

    def test_runner_reuses_a_survey_from_the_same_station_until_it_expires(self):
        api = TerrainGame()
        api.pos = [0.5, 64, 0.5]
        api.terrain = {}
        now = 0
        with tempfile.TemporaryDirectory() as directory:
            planner = CurriculumPlanner(goal_item="raw_iron")
            runner = Runner(api, planner, clock=lambda: now, log_file=Path(directory) / "survey.jsonl")
            before = runner.observe(1)
            scan = planner.decide(before)
            successful = runner.executor.execute(scan, runner.world)
            runner._record_effect(scan, successful, 1)
            runner.recent.clear()
            self.assertEqual(planner.decide(runner.observe(2))["args"]["radius"], 48)
            now = 31
            self.assertEqual(planner.decide(runner.observe(3))["args"]["radius"], 24)

    def test_mining_skips_the_face_next_to_observed_water(self):
        obs = snapshot([0.5, 64, 0.5], counts={"stone_pickaxe": 1},
                       blocks=[("iron_ore", [0, 63, 0]), ("water", [0, 63, 1]),
                               ("iron_ore", [2, 64, -1])])
        result = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(result["action"], "dig")
        self.assertEqual(result["args"]["pos"], [2, 64, -1])

    def test_creeper_prefers_confirmed_escape_over_probing(self):
        obs = snapshot([0.5, 64, 0.5], blocks=[("stone", [-1, 63, 0]),
                                               ("air", [-1, 64, 0]), ("air", [-1, 65, 0])],
                       entities=[{"id": 42, "name": "creeper", "type": "hostile", "pos": [2, 64, 0.5]}])
        result = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(result["reason"], "evade creeper")
        self.assertEqual(result["action"], "control")
        self.assertEqual(result["args"]["land_at"], [-1, 64, 0])
        self.assertFalse(result["args"]["jump"])

    def test_unarmed_bot_reuses_recent_dry_footing_to_evade_without_probes(self):
        obs = snapshot([0.5, 64, 0.5], blocks=[], counts={"wooden_pickaxe": 1},
                       entities=[{"id": 42, "name": "zombie", "type": "hostile", "pos": [2, 64, 0.5]}])
        obs["dry_retreat"] = [-1.5, 64, 0.5]
        result = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(result["reason"], "evade zombie")
        self.assertTrue(result["args"]["retreat"])
        self.assertEqual(result["args"]["x"], -1.5)

    def test_evade_continues_beyond_melee_range_and_prefers_the_longer_run(self):
        blocks = [("stone", [-1, 63, 0]), ("stone", [-2, 63, 0]),
                  ("air", [-1, 64, 0]), ("air", [-1, 65, 0]),
                  ("air", [-2, 64, 0]), ("air", [-2, 65, 0])]
        obs = snapshot([0.5, 64, 0.5], blocks=blocks, counts={"stone_sword": 1},
                       entities=[{"id": 42, "name": "zombie", "type": "hostile", "pos": [5, 64, 0.5]}],
                       recent=[{"reason": "evade zombie", "action": "control", "args": {}}])
        result = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(result["reason"], "evade zombie")
        self.assertEqual(result["args"]["land_at"], [-2, 64, 0])
        self.assertTrue(result["args"]["sprint"])

    def test_nearby_second_mob_blocks_the_path_away_from_the_first(self):
        blocks = [("stone", [-1, 63, 0]), ("stone", [0, 63, -1]), ("stone", [0, 63, -2])]
        threats = [{"id": 42, "name": "zombie", "type": "hostile", "pos": [2, 64, 0.5]},
                   {"id": 43, "name": "spider", "type": "hostile", "pos": [-2, 64, 0.5]}]
        obs = snapshot([0.5, 64, 0.5], blocks=blocks, counts={"stone_sword": 1}, entities=threats)
        result = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(result["reason"], "evade zombie")
        self.assertEqual(result["args"]["land_at"], [0, 64, -2])

    def test_crafts_an_affordable_sword_before_work_near_enemies(self):
        obs = snapshot([0.5, 64, 0.5], blocks=[("crafting_table", [1, 64, 0])],
                       counts={"oak_planks": 2, "stick": 1},
                       entities=[{"id": 42, "name": "zombie", "type": "hostile", "pos": [8, 64, 0.5]}])
        result = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(result["reason"], "craft wooden_sword")

    def test_retries_same_drop_from_two_positions_then_mines_another_source(self):
        class UnreachableDrop(TerrainGame):
            def __init__(self):
                super().__init__()
                self.pos = [0.5, 64, 0.5]
                self.items["stone_pickaxe"] = 1
                self.terrain = {(1, 64, 2): "iron_ore", (1, 63, 2): "stone"}
                self.pickups = []

            def observe(self, name, args=None):
                if name == "get_entities":
                    return {"entities": [{"id": 7, "name": "item", "type": "other",
                                          "item": "raw_ironx1", "pos": [3.5, 64, 0.5]}]}
                return super().observe(name, args)

            def act(self, name, args):
                if name == "move_to":
                    self.pickups.append(self.pos)
                    self.pos = [0.5, 64, self.pos[2] + 1]
                    return {"pos": self.pos}
                if name == "dig" and self.terrain.pop(tuple(args["pos"])) == "iron_ore":
                    self.items["raw_iron"] += 1
                    return {"dug": "iron_ore", "gained": {"raw_iron": 1}}
                raise AssertionError((name, args))

        api = UnreachableDrop()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "deferred.jsonl"
            runner = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron",
                            max_steps=6, sleep=lambda _: None, log_file=log)
            self.assertEqual(runner.run(), "complete")
            traces = [row for line in log.read_text("utf-8").splitlines()
                      if (row := json.loads(line))["type"] == "trace"]
        self.assertEqual(api.pickups, [[0.5, 64, 0.5], [0.5, 64, 1.5]])
        self.assertEqual([row["decision"]["action"] for row in traces], ["move_to", "move_to", "dig"])
        self.assertEqual(traces[-1]["observation"]["deferred_targets"], [["entity", [7]]])

    def test_repeated_physical_cell_recovers_even_when_move_targets_differ(self):
        api = TerrainGame()
        api.terrain = {(0, 63, 0): "stone"}
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "cycle.jsonl"
            planner = CurriculumPlanner(goal_item="raw_iron")
            runner = Runner(api, planner, log_file=log)
            for step, x in enumerate((0.5, 1.5, 0.5, 1.5, 0.5), start=1):
                api.pos = [x, 64, 0.5]
                if step > 1:
                    runner.recent.append({"action": "move_to", "reason": "approach_resource raw_iron",
                                          "args": {"pos": [step, 64, 0], "arrive_within": 3}})
                observation = runner.observe(step)
                self.assertEqual(observation.get("navigation_cycle", False), step == 5)
            report = json.loads(log.read_text("utf-8"))
        self.assertEqual(report["position"], [0, 64, 0])
        self.assertEqual(observation["deferred_targets"], [("block", (5, 64, 0))])
        self.assertEqual(planner.decide(observation)["reason"], "escape_terrain raw_iron")

    def test_turns_to_stair_access_and_picks_up_a_non_ore_drop(self):
        class FallenLog(TerrainGame):
            drop = [2.5, 67, 0.5]

            def __init__(self):
                super().__init__()
                self.pos = [0.5, 69, 0.5]
                self.items["stone_pickaxe"] = 1
                self.terrain = {(1, 67, 0): "stone", (1, 68, 0): "stone", (1, 69, 0): "stone",
                                (2, 66, 0): "stone"}
                self.writes = []

            def observe(self, name, args=None):
                if name == "get_entities":
                    return {"entities": [] if self.items["oak_log"] else [
                        {"id": 7, "name": "item", "type": "other", "item": "oak_logx1", "pos": self.drop}]}
                return super().observe(name, args)

            def act(self, name, args):
                self.writes.append((name, args))
                if name == "dig" and args.get("collect") is False:
                    return {"dug": self.terrain.pop(tuple(args["pos"])), "gained": {}}
                if name == "move_to" and "pos" in args:
                    x, y, z = args["pos"]
                    self.pos = [x + 0.5, y, z + 0.5]
                    return {"pos": self.pos}
                if name == "move_to" and "x" in args:
                    if dist(self.pos, self.drop) <= 0.5:
                        self.items["oak_log"] += 1
                    return {"pos": self.pos}
                if name == "control":
                    if args["jump"]:
                        raise AssertionError("Descending to a drop should stay on the ground")
                    self.pos = self.drop[:]
                    self.items["oak_log"] += 1
                    return {"pos": self.pos}
                raise AssertionError((name, args))

        api = FallenLog()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "drop.jsonl"
            outcome = Runner(api, CurriculumPlanner(goal_item="oak_log"), goal_item="oak_log",
                             max_steps=24, sleep=lambda _: None, log_file=path).run()
            rows = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
        traces = [row for row in rows if row["type"] == "trace"]
        self.assertEqual(outcome, "complete", [(r["decision"], r["error"]) for r in traces])
        self.assertEqual(api.items["oak_log"], 1)
        self.assertEqual(traces[0]["planning"]["skill"], "open_item_access")
        landing = traces[-1]
        self.assertEqual(landing["decision"]["action"], "control")
        self.assertEqual(landing["decision"]["args"]["land_at"], [2, 67, 0])
        self.assertEqual(landing["execution"]["status"], "success")
        self.assertTrue(any(r["observation"].get("access_parent") == [0, 69, 0] for r in traces))

    def test_loads_a_prior_stair_and_uses_a_jump_when_the_verified_move_fails(self):
        class OldStair(TerrainGame):
            def __init__(self):
                super().__init__()
                self.pos = [1.5, 68, 0.5]
                self.terrain = {(0, 68, 0): "stone"}

            def act(self, name, args):
                if name == "move_to" and args.get("pos") == [0, 69, 0]:
                    return {"pos": self.pos}
                if name == "control":
                    if args.get("forward") is not True or args.get("jump") is not True or "land_at" in args:
                        raise AssertionError(args)
                    self.pos = [0.5, 69, 0.5]
                    self.terrain[(0, 69, 1)] = "oak_log"
                    return {"pos": self.pos}
                if name == "dig" and args.get("pos") == [0, 69, 1]:
                    self.items["oak_log"] += 1
                    return {"dug": "oak_log", "gained": {"oak_log": 1}}
                raise AssertionError((name, args))

        record = {
            "type": "trace",
            "decision": {"reason": "open_ore_access raw_iron", "action": "move_to"},
            "execution": {"status": "success", "verification": {"verified": True, "actual_pos": [1.5, 68, 0.5]}},
            "observation": {"world": {"status": {"pos": [0.5, 69, 0.5], "dimension": "overworld",
                                                 "username": "terrain-test"}}},
        }
        with tempfile.TemporaryDirectory() as directory:
            old = Path(directory) / "previous.jsonl"
            path = Path(directory) / "resumed.jsonl"
            old.write_text(json.dumps(record) + "\n", encoding="utf-8")
            parents = load_access_parents(old)
            self.assertEqual(parents, {("terrain-test", "overworld"): {(1, 68, 0): (0, 69, 0)}})
            outcome = Runner(OldStair(), CurriculumPlanner(goal_item="oak_log"), goal_item="oak_log",
                             access_parents=parents, max_steps=12, sleep=lambda _: None, log_file=path).run()
            rows = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
        self.assertEqual(outcome, "complete")
        returning = [row for row in rows if (row.get("planning") or {}).get("skill") == "backtrack"]
        self.assertEqual([row["decision"]["action"] for row in returning if row["decision"]["action"] != "get_block"],
                         ["move_to", "control"])
        self.assertEqual(returning[-1]["decision"]["args"]["land_at"], [0, 69, 0])
        self.assertEqual(returning[-1]["execution"]["verification"]["actual_pos"], [0.5, 69, 0.5])
