"""Repeat the blocked ore route and the missing drop scenarios through the harness."""
import json
import tempfile
from pathlib import Path
from unittest import TestCase

from mcagent.api import MinecraftError
from mcagent.curriculum import CurriculumPlanner
from mcagent.runner import FakeAPI, Runner
from test_curriculum import snapshot


class BuriedOre(FakeAPI):
    ore = (2, 65, 0)

    def __init__(self):
        super().__init__()
        self.items["stone_pickaxe"] = 1
        self.pos = [0.5, 70, 0.5]
        self.terrain = {self.ore: "iron_ore", (1, 67, 0): "stone",
                        (1, 68, 0): "stone", (1, 69, 0): "stone", (2, 66, 0): "stone"}
        self.writes = []

    def observe(self, name, args=None):
        if name == "status":
            return {**super().observe(name, args), "pos": self.pos, "on_ground": True}
        if name == "find_blocks":
            types = (args or {}).get("types", self.terrain.values())
            return {"blocks": [{"name": block, "pos": list(pos)} for pos, block in self.terrain.items()
                               if block in types]}
        if name == "get_block":
            return {"name": self.terrain.get(tuple(args["pos"]), "air"), "pos": args["pos"]}
        return super().observe(name, args)

    def act(self, name, args):
        self.writes.append((name, args))
        pos = tuple(args["pos"])
        if name == "move_to":
            if pos == self.ore:
                self.pos = [0.5, 69, 0.5]
                raise MinecraftError("stalled", "The direct ore route stopped above the vein", {"pos": self.pos})
            if (pos[0], pos[1] - 1, pos[2]) not in self.terrain or pos in self.terrain:
                raise AssertionError(f"Unusable landing {pos}")
            self.pos = [pos[0] + 0.5, pos[1], pos[2] + 0.5]
            return {"pos": self.pos}
        block = self.terrain.pop(pos)
        if block == "iron_ore":
            self.items["raw_iron"] += 1
            return {"dug": block, "gained": {"raw_iron": 1}}
        if args.get("collect") is not False:
            raise AssertionError("Clearing a passage only requires breaking the block")
        return {"dug": block, "gained": {}}


class MiningAccessTest(TestCase):
    def test_stalled_ore_route_clears_a_supported_step_then_mines(self):
        api = BuriedOre()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "mine.jsonl"
            runner = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron",
                            keep_connected=True, max_steps=20, log_file=log, sleep=lambda _: None)
            outcome = runner.run()
            rows = [json.loads(line) for line in log.read_text("utf-8").splitlines()]
        self.assertEqual(outcome, "complete", [(row.get("decision"), row.get("error")) for row in rows])
        self.assertEqual(api.writes, [
            ("move_to", {"pos": list(api.ore), "range": 1}),
            ("dig", {"pos": [1, 69, 0], "collect": False}),
            ("dig", {"pos": [1, 68, 0], "collect": False}),
            ("move_to", {"pos": [1, 68, 0], "range": 0.5}),
            ("move_to", {"pos": [2, 67, 0], "range": 0.5}),
            ("dig", {"pos": list(api.ore), "collect": True}),
        ])
        verified = [row["execution"]["verification"] for row in rows if row["type"] == "trace"]
        self.assertEqual(sum(v.get("kind") == "block_cleared" and v["verified"] for v in verified), 2)
        self.assertEqual(api.items["raw_iron"], 1)

    def test_adjacent_ores_share_a_failed_route_and_trigger_exploration(self):
        obs = snapshot([0.5, 70, 0.5], counts={"stone_pickaxe": 1},
                       blocks=[("iron_ore", [0, 47, 0]), ("iron_ore", [1, 47, 1])])
        obs["failed_ore_routes"] = {"raw_iron": [[0, 47, 0]]}
        action = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(action["reason"], "scout raw_iron")
        self.assertTrue(action["args"]["scout"])

    def test_pickup_has_priority_after_a_dig_without_inventory_gain(self):
        obs = snapshot([0.5, 64, 0.5], counts={"stone_pickaxe": 1},
                       blocks=[("stone", [1, 64, 0])],
                       entities=[{"id": 7, "name": "item", "type": "other", "pos": [2.2, 63.5, 0.5],
                                  "item": "cobblestonex1"}])
        action = CurriculumPlanner(goal_item="cobblestone").decide(obs)
        self.assertEqual(action["action"], "move_to")
        self.assertEqual(action["args"], {"entity_id": 7})
