"""Exercise the real planner, runner and executor on an empty-inventory world."""
import json
import tempfile
from pathlib import Path
from unittest import TestCase

from mcagent.api import MinecraftError
from mcagent.runner import FakeAPI, Runner
from mcagent.curriculum import CurriculumPlanner
from mcagent.simulation import GOALS, StorySimulation
from mcagent.task_graph import has_tool, plan_materials


class AdvancementChainTest(TestCase):
    def test_advancement_chain_reuses_inventory_tools_and_waits_for_server(self):
        class Model:
            timeout = 30
            model = "offline"

            def decide(self, observation):
                raise AssertionError("The built-in skills should complete this test world")

        api = StorySimulation()
        planner = CurriculumPlanner(Model())
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "story.jsonl"
            outcome = Runner(api, planner, goal_advancements=GOALS, sleep=lambda _: None,
                             max_steps=65, log_file=path).run()
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        traces = [row for row in rows if row["type"] == "trace"]
        self.assertEqual(outcome, "complete", [(row["decision"], row["error"]) for row in traces])
        self.assertEqual([row["goal_advancement"] for row in rows if row["type"] == "advancement_complete"],
                         list(GOALS))
        self.assertEqual(rows[-1]["goal_advancements"], list(GOALS))
        self.assertEqual(api.items["wooden_pickaxe"], 1)
        self.assertEqual(api.items["stone_pickaxe"], 1)
        self.assertEqual(api.items["iron_ingot"], 1)
        self.assertFalse(any("reclaim" in row["decision"]["reason"] for row in traces))
        self.assertEqual(api.iron_observations, 2)
        self.assertEqual(api.window_batches, [
            [{"op": "put", "item": "raw_iron", "count": 1, "to": "input"},
             {"op": "put", "item": "oak_planks", "count": 1, "to": "fuel"}],
            [{"op": "take", "from": "output", "item": "iron_ingot", "count": 1}],
        ])
        self.assertTrue(all(row["execution"]["verification"]["verified"] for row in traces
                            if row["decision"]["action"] in {"dig", "craft", "window/act"}))

    def test_furnace_gathers_coal_only_if_existing_fuel_is_insufficient(self):
        supplies = {"raw_iron": 2, "charcoal": 1, "birch_planks": 1, "stone_pickaxe": 1}
        self.assertEqual(plan_materials("iron_ingot", 2, supplies, stations_placed={"furnace"})["gather"], {})
        del supplies["charcoal"]
        self.assertEqual(plan_materials("iron_ingot", 2, supplies, stations_placed={"furnace"})["gather"], {"coal": 1})

    def test_gold_pickaxe_has_wooden_harvest_level(self):
        inventory = {"golden_pickaxe": 1}
        self.assertTrue(has_tool(inventory, "wooden_pickaxe"))
        self.assertFalse(has_tool(inventory, "stone_pickaxe"))

    def test_noop_walk_is_rejected_and_unreachable_tree_stances_stay_blocked(self):
        class UnreachableTrees(FakeAPI):
            blocked_stances = [[3, 64, 1], [4, 64, 1]]
            open_stance = [5, 64, 1]
            wood_pos = [5, 64, 0]

            def __init__(self):
                super().__init__()
                self.wood_pos = type(self).wood_pos
                self.pos = [0, 64, 0.9]
                self.walks = []

            def observe(self, name, args=None):
                blocks = [("dirt", [x, y - 1, z]) for x, y, z in [*self.blocked_stances, self.open_stance]]
                blocks.append(("oak_log", [2, 72, 0]))
                if self.has_wood:
                    blocks.append(("oak_log", self.wood_pos))
                if name == "find_blocks":
                    return {"blocks": [{"name": block, "pos": pos} for block, pos in blocks]}
                if name == "get_block":
                    block = next((block for block, pos in blocks if pos == args["pos"]), "air")
                    return {"name": block, "pos": args["pos"]}
                status = super().observe(name, args)
                if name == "status":
                    status.update(pos=self.pos, on_ground=True)
                return status

            def act(self, name, args):
                if name == "move_to":
                    destination = args["pos"]
                    if "arrive_within" in args:
                        raise AssertionError("arrive_within is local to the harness")
                    self.walks.append(destination)
                    if destination == self.blocked_stances[0]:
                        return {"pos": self.pos}
                    if destination in self.blocked_stances:
                        raise MinecraftError("path_not_found", "tree is unreachable")
                    self.pos = [5.5, 64, 1.5]
                    return {"pos": self.pos}
                return super().act(name, args)

        api = UnreachableTrees()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alternate-tree.jsonl"
            outcome = Runner(api, CurriculumPlanner(goal_item="oak_log"), goal_item="oak_log",
                             max_steps=11, keep_connected=True, sleep=lambda _: None, log_file=path).run()
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        first = next(row for row in rows if row["type"] == "trace")
        self.assertEqual(outcome, "complete")
        self.assertEqual(first["error"]["code"], "postcondition_failed")
        self.assertGreater(first["execution"]["verification"]["distance"], 3)
        self.assertEqual(first["error"]["details"]["target_pos"], api.blocked_stances[0])
        self.assertEqual(first["error"]["details"]["actual_block"], [0, 64, 0])
        self.assertEqual(first["execution"]["verification"]["actual_pos"], [0, 64, 0.9])
        self.assertEqual(api.walks, [*api.blocked_stances, api.open_stance])
        self.assertEqual(api.actions, ["dig"])
        self.assertEqual(api.items["oak_log"], 1)

    def test_stalled_craft_approaches_another_table_and_completes(self):
        class TwoTables(StorySimulation):
            first_table = [1, 64, 0]
            second_table = [-3, 64, 0]

            def __init__(self):
                super().__init__()
                self.blocks[tuple(self.first_table)] = "crafting_table"
                self.blocks[tuple(self.second_table)] = "crafting_table"
                self.items.update({"cobblestone": 3, "stick": 2})
                self.pos = [0, 64, 0]

            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["pos"] = self.pos
                return result

            def act(self, name, args):
                if name == "move_to":
                    self.pos = [-3, 64, 1]
                    return {"pos": self.pos}
                if name == "craft":
                    if args != {"item": "stone_pickaxe", "count": 1, "stop_on": ["hurt", "death"]}:
                        raise AssertionError(f"Unexpected API craft arguments: {args}")
                    if self.pos == [0, 64, 0]:
                        raise MinecraftError("stalled", "pathfinder made no progress")
                return super().act(name, args)

        api = TwoTables()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "alternate-table.jsonl"
            outcome = Runner(api, CurriculumPlanner(), goal_advancements=(GOALS[1],),
                             max_steps=3, sleep=lambda _: None, log_file=path).run()
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        traces = [row for row in rows if row["type"] == "trace"]
        self.assertEqual(outcome, "complete", [(row["decision"], row["error"]) for row in traces])
        self.assertEqual([row["decision"]["action"] for row in traces], ["craft", "move_to", "craft"])
        self.assertEqual(traces[0]["error"]["code"], "stalled")
        self.assertEqual(traces[0]["decision"]["args"]["station_pos"], api.first_table)
        self.assertEqual(traces[1]["decision"]["args"]["pos"], api.second_table)
        self.assertEqual(traces[2]["decision"]["args"]["station_pos"], api.second_table)
        self.assertEqual(api.items["stone_pickaxe"], 1)
