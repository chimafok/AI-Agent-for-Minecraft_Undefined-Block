"""Exercise the real planner, runner and executor on an empty-inventory world."""
import json
import tempfile
from pathlib import Path
from unittest import TestCase

from mcagent.api import MinecraftError
from mcagent.runner import FakeAPI, Runner
from mcagent.curriculum import CurriculumPlanner
from mcagent.simulation import GOALS, StorySimulation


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
             {"op": "put", "item": "coal", "count": 1, "to": "fuel"}],
            [{"op": "take", "from": "output", "item": "iron_ingot", "count": 1}],
        ])
        self.assertTrue(all(row["execution"]["verification"]["verified"] for row in traces
                            if row["decision"]["action"] in {"dig", "craft", "window/act"}))

    def test_exhausted_walk_switches_trees_instead_of_digging_stone(self):
        class TwoTrees(FakeAPI):
            blocked_tree = [3, 64, 0]
            wood_pos = [6, 64, 0]

            def __init__(self):
                super().__init__()
                self.wood_pos = type(self).wood_pos
                self.pos = [0, 64, 0]
                self.walks = []

            def observe(self, name, args=None):
                blocks = [("oak_log", self.blocked_tree), ("oak_log", self.wood_pos), ("stone", [1, 64, 0])]
                if name == "find_blocks":
                    return {"blocks": [{"name": block, "pos": pos} for block, pos in blocks]}
                if name == "get_block":
                    block = next((block for block, pos in blocks if pos == args["pos"]), "air")
                    return {"name": block, "pos": args["pos"]}
                status = super().observe(name, args)
                if name == "status":
                    status["pos"] = self.pos
                return status

            def act(self, name, args):
                if name == "move_to":
                    destination = args.get("pos") or [args["x"], self.pos[1], args["z"]]
                    self.walks.append(destination)
                    if destination == self.blocked_tree:
                        raise MinecraftError("path_not_found", "first tree is unreachable")
                    self.pos = [5, 64, 0]
                    return {"pos": self.pos}
                return super().act(name, args)

        api = TwoTrees()
        with tempfile.TemporaryDirectory() as directory:
            Runner(api, CurriculumPlanner(), goal_advancements=(GOALS[-1],),
                   max_steps=3, recovery_max_attempts=2, sleep=lambda _: None,
                   log_file=Path(directory) / "alternate-tree.jsonl").run()
        self.assertEqual(api.walks, [api.blocked_tree, api.wood_pos])
        self.assertEqual(api.actions, ["dig"])
        self.assertEqual(api.items["oak_log"], 1)
