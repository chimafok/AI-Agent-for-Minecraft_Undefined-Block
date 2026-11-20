"""Regression checks for the production task and skill path."""
import json
import tempfile
from pathlib import Path
from unittest import TestCase

from mcagent.api import MinecraftError
from mcagent.curriculum import CurriculumPlanner, PlanBlocked
from mcagent.perception import normalize_world, record_observation
from mcagent.runner import FakeAPI, Runner, StorySimulation
from mcagent.skills.memory import SkillMemory


def snapshot(pos, *, blocks, counts=None, entities=(), recent=()):
    world = normalize_world({
        "status": {"pos": pos, "ready": True, "alive": True, "dimension": "overworld", "health": 20, "food": 20},
        "inventory": {"items": [{"name": item, "count": count} for item, count in (counts or {}).items()]},
        "find_blocks": {"blocks": [{"name": name, "pos": cell} for name, cell in blocks]},
        "get_entities": {"entities": entities},
    })
    return {"world": world, "recent": recent, "goal": "Test a local skill"}


class CurriculumTest(TestCase):
    def test_eats_and_waits_for_observed_health_before_resuming_work(self):
        class HungryGame(FakeAPI):
            health, food = 2.33, 17

            def observe(self, name, args=None):
                if name == "status":
                    return {**super().observe(name, args), "health": self.health, "food": self.food}
                if name == "get_block":
                    return {"name": "oak_log" if self.has_wood else "air", "pos": args["pos"]}
                return super().observe(name, args)

            def act(self, name, args):
                if name == "use_item":
                    self.actions.append(name)
                    self.items[args["item"]] -= 1
                    self.food = 20
                    return {"item": args["item"], "food": self.food}
                return super().act(name, args)

        api = HungryGame()
        api.items["bread"] = 1
        regenerated = []

        def rest(seconds):
            self.assertEqual(seconds, 2)
            self.assertEqual(api.actions, ["use_item"])
            api.health += 4
            regenerated.append(api.health)

        with tempfile.TemporaryDirectory() as directory:
            planner = CurriculumPlanner(goal_item="oak_log")
            runner = Runner(api, planner, goal_item="oak_log", sleep=rest, max_steps=8,
                            log_file=Path(directory) / "recover.jsonl")
            self.assertEqual(runner.run(), "complete")
        self.assertEqual(len(regenerated), 2)
        self.assertEqual(api.actions, ["use_item", "dig"])
        self.assertEqual(planner.model_calls, 0)

    def test_food_search_skips_immature_crops_and_stops_when_no_safe_food_is_found(self):
        obs = snapshot([0.5, 64, 0.5], blocks=[("stone", [1, 64, 1])], counts={"stone_pickaxe": 1})
        obs["world"]["status"].update(health=2.33, food=17)
        planner = CurriculumPlanner(goal_item="raw_iron")
        history = []
        for _ in range(4):
            decision = planner.decide(obs)
            self.assertIn(decision["action"], {"find_blocks", "get_entities"})
            history.append(decision)
            obs["recent"] = history
        self.assertTrue(history[0]["args"]["mature"])
        self.assertEqual([step["args"]["radius"] for step in history[2:]], [8, 24])
        with self.assertRaisesRegex(PlanBlocked, "No safe food"):
            planner.decide(obs)
        record_observation(obs["world"], "find_blocks", {"blocks": [
            {"name": "carrots", "pos": [1, 64, 0], "properties": {"age": 1}},
            {"name": "carrots", "pos": [2, 64, 0], "properties": {"age": 7}},
        ]})
        self.assertEqual(planner.decide(obs), {"reason": "seek_food carrot", "action": "dig",
                                               "args": {"pos": [2, 64, 0], "collect": True,
                                                        "expected_item": "carrot"}})

    def test_wider_food_search_stages_toward_a_chicken_on_dry_ground(self):
        chicken = {"id": 41, "name": "chicken", "type": "animal", "pos": [22.5, 66, 0.5]}
        obs = snapshot([0.5, 70, 0.5], blocks=[("stone", [5, 69, 0]), ("stone", [6, 69, 1]),
                                               ("water", [6, 70, 1])],
                       entities=[chicken])
        obs["world"]["status"].update(health=6.94, food=17)
        planner = CurriculumPlanner(goal_item="raw_iron")
        obs["recent"] = [planner.decide(obs)]
        for _ in range(3):
            obs["recent"].append(planner.decide(obs))
        wide = obs["recent"][-1]
        self.assertEqual(wide["args"]["radius"], 24)
        self.assertIn("chicken", wide["args"]["types"])
        decision = planner.decide(obs)
        self.assertEqual(decision["reason"], "seek_food chicken")
        self.assertEqual(decision["args"]["pos"], [5, 70, 0])
        self.assertTrue(decision["args"]["waypoint"])
        blocked = snapshot([0.5, 70, 0.5], blocks=[], entities=[chicken], recent=obs["recent"])
        blocked["world"]["status"].update(health=6.94, food=17)
        with self.assertRaisesRegex(PlanBlocked, "Food was observed") as exc:
            planner.decide(blocked)
        self.assertEqual(exc.exception.details["reason"], "food_unreachable")
        self.assertEqual(exc.exception.details["targets"][0]["id"], 41)

    def test_keeps_a_log_target_and_digs_it_from_a_verified_stance(self):
        trunk, alternative = [0, 67, 0], [2, 64, 0]
        obs = snapshot([0.5, 64, 0.5], blocks=[("oak_log", trunk), ("oak_log", alternative),
                                               ("stone", [0, 63, 0])])
        obs["world"]["status"]["on_ground"] = True
        obs["gathering"] = {"phase": "log", "item": "oak_log", "pos": trunk}
        planner = CurriculumPlanner(goal_item="oak_log")
        action = planner.decide(obs)
        self.assertEqual(action["action"], "dig")
        self.assertEqual(action["args"]["pos"], trunk)
        self.assertEqual(planner.last_info["log"], tuple(trunk))

    def test_ranged_hurt_uses_the_shooter_id_before_resuming_health_recovery(self):
        enemy = {"id": 56, "name": "skeleton", "type": "hostile", "pos": [8.5, 64, 0.5]}
        obs = snapshot([0.5, 64, 0.5], blocks=[("stone", [x, 63, 0]) for x in range(-4, 1)], entities=[enemy])
        world = obs["world"]
        world["status"].update(health=5, food=17, on_ground=True)
        world["events"]["events"] = [{"type": "hurt", "source": "arrow",
                                     "source_entity": {"id": 56, "name": "skeleton"}}]
        planner = CurriculumPlanner(goal_item="raw_iron")
        escape = planner.decide(obs)
        self.assertEqual(escape["reason"], "evade skeleton")
        self.assertEqual(escape["action"], "control")
        self.assertIn(enemy["pos"], escape["args"]["escape_from"])
        world["events"]["events"] = []
        self.assertEqual(planner.decide(obs)["reason"], "evade skeleton")
        record_observation(world, "get_block", {"name": "stone", "pos": [2, 65, 0]})
        self.assertEqual(planner.decide(obs)["reason"], "seek_food crops")

    def test_uses_existing_furnace_to_cook_chicken_before_eating(self):
        pos = [1, 64, 0]
        obs = snapshot([0.5, 64, 0.5], blocks=[("furnace", pos)], counts={"chicken": 1, "coal": 1})
        obs["world"]["status"].update(health=5, food=17)
        planner = CurriculumPlanner(goal_item="raw_iron")
        inspect = planner.decide(obs)
        self.assertEqual(inspect["action"], "window/view")
        obs["recent"] = [{**inspect, "result": {"sections": {"input": [], "fuel": [], "output": []},
                                                "info": {"burning": False}}}]
        cook = planner.decide(obs)
        self.assertEqual(cook["args"]["ops"][0], {"op": "put", "item": "chicken", "count": 1, "to": "input"})
        obs["world"]["inventory"]["counts"] = {}
        obs["recent"].append({**cook, "result": {"window": {
            "sections": {"output": [{"name": "cooked_chicken", "count": 1}]}}}})
        self.assertEqual(planner.decide(obs)["args"]["ops"],
                         [{"op": "take", "from": "output", "item": "cooked_chicken", "count": 1}])

    def test_turns_existing_wheat_into_food_at_the_workbench(self):
        table = [1, 64, 0]
        obs = snapshot([0.5, 64, 0.5], blocks=[("crafting_table", table)], counts={"wheat": 3})
        obs["world"]["status"].update(health=2.33, food=16)
        decision = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(decision, {"reason": "craft bread", "action": "craft",
                                    "args": {"item": "bread", "count": 1, "station_pos": table}})

    def test_verified_empty_furnace_is_skipped_until_material_arrives(self):
        api = StorySimulation()
        api.blocks[api.furnace] = "furnace"
        api.items.update(coal=1, stone_pickaxe=1)
        with tempfile.TemporaryDirectory() as directory:
            planner = CurriculumPlanner(goal_item="iron_ingot")
            runner = Runner(api, planner, log_file=Path(directory) / "furnace.jsonl")
            obs = runner.observe(1)
            decision = planner.decide(obs)
            self.assertEqual(decision["action"], "window/view")
            execution = runner.executor.execute(decision, runner.world)
            self.assertEqual(execution["status"], "success")
            runner._record_effect(decision, execution, 1)
            obs = runner.observe(12)
            self.assertEqual(obs["empty_furnaces"], [api.furnace])
            self.assertNotEqual(planner.decide(obs)["action"], "window/view")
            api.items["raw_iron"] = 1
            self.assertEqual(planner.decide(runner.observe(13))["action"], "window/view")

    def test_air_error_refreshes_the_workstation_cell_and_then_places(self):
        cell = [1, 64, 0]
        counts = {"crafting_table": 1, "oak_planks": 3, "stick": 2}
        obs = snapshot([0.5, 64, 0.5], blocks=[("dirt", [1, 63, 0])], counts=counts,
                       recent=[{"action": "dig", "args": {"pos": cell, "collect": True},
                                "error": {"code": "nothing_to_dig"}}])
        planner = CurriculumPlanner(goal_item="wooden_pickaxe")
        check = planner.decide(obs)
        self.assertEqual((check["action"], check["args"]), ("get_block", {"pos": cell}))
        obs = snapshot([0.5, 64, 0.5], blocks=[("dirt", [1, 63, 0]), ("air", cell)],
                       counts=counts, recent=[*obs["recent"], check])
        self.assertEqual(planner.decide(obs)["args"], {"item": "crafting_table", "pos": cell})

    def test_table_at_logged_boundary_requires_movement_and_failed_route_replans(self):
        table = [-12325, 69, -12236]
        obs = snapshot([-12321.7, 69, -12232.5],
                       blocks=[("crafting_table", table)],
                       counts={"cobblestone": 4, "oak_planks": 3, "stick": 2,
                               "wooden_pickaxe": 1, "oak_log": 1})
        planner = CurriculumPlanner(goal_item="stone_pickaxe")
        attempt = planner.decide(obs)
        self.assertEqual(attempt["action"], "move_to")
        self.assertEqual(attempt["args"]["pos"], table)
        obs["recent"] = [{**attempt, "error": {"code": "postcondition_failed"}}]
        rebuild = planner.decide(obs)
        self.assertEqual(rebuild["action"], "craft")
        self.assertEqual(rebuild["args"]["item"], "oak_planks")

    def test_distant_skeleton_does_not_start_a_shaft(self):
        obs = snapshot([0, 64, 0], blocks=[("stone", [1, 64, 0]), ("stone", [0, 63, 0])],
                       counts={"wooden_pickaxe": 1},
                       entities=[{"name": "skeleton", "type": "hostile", "id": 9, "pos": [0, 64, 19]}])
        decision = CurriculumPlanner(goal_item="cobblestone").decide(obs)
        self.assertEqual(decision["args"]["pos"], [1, 64, 0])

    def test_digs_tree_at_logged_position_instead_of_moving_again(self):
        tree = [-12322, 84, -12236]
        obs = snapshot([-12321.5, 84, -12233.4], blocks=[("birch_log", tree)])
        decision = CurriculumPlanner(goal_item="crafting_table").decide(obs)
        self.assertEqual(decision["action"], "dig")
        self.assertEqual(decision["args"], {"pos": tree, "collect": True, "expected_item": "birch_log"})

    def test_stalled_table_is_rebuilt_when_no_other_table_is_available(self):
        table = [-12324, 78, -12224]
        obs = snapshot([-12321.4, 78, -12224.5], blocks=[("crafting_table", table)],
                       counts={"cobblestone": 4, "oak_planks": 3, "stick": 2, "oak_log": 1})
        planner = CurriculumPlanner(goal_item="stone_pickaxe")
        craft = planner.decide(obs)
        self.assertEqual(craft["args"]["station_pos"], table)
        obs["recent"] = [{**craft, "error": {"code": "stalled"}},
                         {"action": "move_to", "args": {"pos": [-12321, 78, -12225]}, "error": None}]
        self.assertEqual(planner.decide(obs)["args"], {"item": "oak_planks", "count": 4})

    def test_model_returns_an_option_index_and_cannot_supply_game_arguments(self):
        class Model:
            timeout = 20

            def choose_skill(self, goal, options, *, timeout):
                self.context = goal
                self.options = options
                self.timeout_used = timeout
                return self.result

        obs = snapshot([0, 64, 0], blocks=[("oak_log", [1, 64, 0]), ("birch_log", [2, 64, 0])],
                       recent=[{"action": "move_to", "args": {"pos": [10, 64, 0]},
                                "error": {"code": "stalled"}}])
        model = Model()
        agent = CurriculumPlanner(model, goal_item="crafting_table", mode="llm",
                                  model_timeout=3, clock=lambda: 5)
        agent.set_deadline(7)
        model.result = 1
        self.assertEqual(agent.decide(obs)["args"]["pos"], [2, 64, 0])
        self.assertEqual(model.timeout_used, 2)
        self.assertEqual({choice["skill"] for choice in model.options}, {"collect"})
        self.assertEqual(model.context["recent"], [{"action": "move_to", "error": "stalled"}])
        self.assertEqual(model.options[0]["subtask"], "crafting_table")
        model.result = {"action": "dig", "args": {"pos": [100, 64, 0]}}
        self.assertEqual(agent.decide(obs)["args"]["pos"], [1, 64, 0])

    def test_verified_skill_is_reused_across_runs_with_a_fresh_target(self):
        class BirchGame(FakeAPI):
            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"name": "birch_log", "pos": [1, 64, 0]}]}
                return super().observe(name, args)

            def act(self, name, args):
                self.assert_dig(name, args)
                self.items["birch_log"] += 1
                return {"dug": "birch_log", "gained": {"birch_log": 1}}

            @staticmethod
            def assert_dig(name, args):
                if name != "dig" or args["pos"] != [1, 64, 0]:
                    raise AssertionError((name, args))

        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "skills.sqlite3"
            first = CurriculumPlanner(goal_item="crafting_table", memory=SkillMemory(db))
            result = Runner(BirchGame(), first, goal_item="birch_log", max_steps=1,
                            sleep=lambda _: None, log_file=Path(directory) / "first.jsonl").run()
            self.assertEqual(result, "complete")
            second = CurriculumPlanner(goal_item="crafting_table", memory=SkillMemory(db))
            obs = snapshot([100, 64, 0], blocks=[("oak_log", [101, 64, 0]), ("birch_log", [102, 64, 0])])
            self.assertEqual(second.decide(obs)["args"]["pos"], [102, 64, 0])
            self.assertEqual(second.last_info["verified_uses"], 1)
            second.record_effect(second.decide(obs), {"status": "failed",
                                                     "verification": {"verified": False, "kind": "dig"}})
            self.assertEqual(SkillMemory(db).count("collect", "birch_log", "dig"), 1)

    def test_exhausted_search_ends_with_an_explicit_blocker(self):
        class BlockedTerrain(FakeAPI):
            def act(self, name, args):
                self.actions.append(name)
                raise MinecraftError("path_not_found", "No route to the neighboring chunk")

        api = BlockedTerrain()
        api.has_wood = False
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "blocked.jsonl"
            runner = Runner(api, CurriculumPlanner(goal_item="crafting_table"),
                            max_steps=15, keep_connected=True, log_file=path)
            outcome = runner.run()
            rows = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
        self.assertEqual(outcome, "plan_blocked")
        self.assertEqual([r["decision"]["args"]["radius"] for r in rows if r["type"] == "trace"
                          and r["decision"]["action"] == "find_blocks"],
                         [24, 48, 64])
        self.assertEqual(api.actions, ["move_to"] * 4)
        self.assertEqual(rows[-1]["why"], "plan_blocked")

    def test_exploration_changes_chunk_and_finds_new_resources(self):
        class Terrain(FakeAPI):
            def __init__(self):
                super().__init__()
                self.has_wood = False
                self.pos = [0, 64, 0]
                self.moves = []

            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["pos"] = self.pos
                return result

            def act(self, name, args):
                if name == "move_to":
                    self.moves.append(args)
                    if len(self.moves) == 2:
                        self.pos = [args["x"], 70, args["z"]]
                        self.wood_pos = [args["x"], 70, args["z"] + 1]
                        self.has_wood = True
                    return {"pos": self.pos}
                return super().act(name, args)

        api = Terrain()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "explore.jsonl"
            outcome = Runner(api, CurriculumPlanner(goal_item="crafting_table"), max_steps=9,
                            sleep=lambda _: None, log_file=path).run()
            rows = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
        self.assertEqual(outcome, "complete")
        self.assertEqual(api.moves, [{"x": 24, "z": 8, "range": 2, "stop_on": ["hurt", "death"], "timeout": 8000},
                                     {"x": 8, "z": 24, "range": 2, "stop_on": ["hurt", "death"], "timeout": 8000}])
        scout = [row for row in rows if (row.get("planning") or {}).get("skill") == "scout"]
        self.assertEqual(scout[0]["error"]["code"], "postcondition_failed")
        self.assertTrue(scout[1]["execution"]["verification"]["verified"])
        self.assertEqual(api.items["crafting_table"], 1)
