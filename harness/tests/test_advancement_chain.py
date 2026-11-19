"""Exercise the real planner, runner and executor on an empty-inventory world."""
import json
import tempfile
from pathlib import Path
from unittest import TestCase

from mcagent.api import MinecraftError
from mcagent.planner import StrategyPlanner
from mcagent.runner import FakeAPI, Runner
from mcagent.runtime_planner import RuntimePlanner


GOALS = ("minecraft:story/mine_stone", "minecraft:story/upgrade_tools", "minecraft:story/smelt_iron")
ROOT = "minecraft:story/root"


class ProgressionAPI(FakeAPI):
    table = (1, 64, 2)
    furnace = (-1, 64, -2)
    recipes = {
        "oak_planks": (4, {"oak_log": 1}),
        "stick": (4, {"oak_planks": 2}),
        "crafting_table": (1, {"oak_planks": 4}),
        "wooden_pickaxe": (1, {"oak_planks": 3, "stick": 2}),
        "stone_pickaxe": (1, {"cobblestone": 3, "stick": 2}),
        "furnace": (1, {"cobblestone": 8}),
    }

    def __init__(self):
        super().__init__()
        self.blocks = {(x, 64, z): "stone" for x in (-1, 0, 1) for z in (-1, 0, 1) if x or z}
        self.blocks.update({(2, 64, 0): "oak_log", (2, 65, 0): "oak_log", (2, 64, 1): "oak_log",
                            (2, 64, -1): "stone", (-2, 64, 1): "stone", (0, 64, 2): "stone",
                            (0, 64, -2): "stone", (-2, 64, 0): "iron_ore", (-2, 64, -1): "coal_ore",
                            (20, 64, 0): "stone"})
        self.slots = {"input": [], "fuel": [], "output": []}
        self.completed = {ROOT}
        self.burning_views = 0
        self.iron_observations = 0
        self.window_batches = []

    def window(self):
        return {"window": "furnace", "sections": {slot: items[:] for slot, items in self.slots.items()},
                "info": {"burning": bool(self.slots["input"] and self.slots["fuel"])}}

    def observe(self, name, args=None):
        if name == "find_blocks":
            types = args.get("types", self.blocks.values())
            return {"blocks": [{"pos": list(pos), "name": block} for pos, block in self.blocks.items()
                               if block in types]}
        if name == "get_block":
            return {"pos": args["pos"], "name": self.blocks.get(tuple(args["pos"]), "air")}
        if name == "window/view":
            if self.window()["info"]["burning"]:
                self.burning_views += 1
                if self.burning_views == 2:
                    self.slots.update(input=[], fuel=[], output=[{"name": "iron_ingot", "count": 1}])
            return self.window()
        if name == "advancements":
            if self.items.get("iron_ingot"):
                self.iron_observations += 1
                if self.iron_observations == 2:
                    self.completed.add(GOALS[2])
            return {"ready": True, "advancements": [
                {"id": goal, "status": "completed" if goal in self.completed else "not_started"}
                for goal in (ROOT, *GOALS)]}
        return super().observe(name, args)

    def act(self, name, args):
        self.actions.append(name)
        if name == "dig":
            block = self.blocks.pop(tuple(args["pos"]))
            drop = {"stone": "cobblestone", "iron_ore": "raw_iron", "coal_ore": "coal"}.get(block, block)
            self.items[drop] += 1
            if drop == "cobblestone":
                self.completed.add(GOALS[0])
            return {"dug": block, "gained": {drop: 1}}
        if name == "craft":
            item = args["item"]
            output, ingredients = self.recipes[item]
            for material, amount in ingredients.items():
                if self.items[material] < amount:
                    raise MinecraftError("missing_ingredients", material)
                self.items[material] -= amount
            self.items[item] += output
            if item == "stone_pickaxe":
                self.completed.add(GOALS[1])
            return {"crafted": item, "gained": output}
        if name == "place":
            item = args["item"]
            cell = self.table if item == "crafting_table" else self.furnace
            self.blocks[cell] = item
            self.items[item] -= 1
            return {"placed": item, "pos": list(cell)}
        if name == "window/act":
            self.window_batches.append(args["ops"])
            done = []
            for op in args["ops"]:
                item, count = op["item"], op["count"]
                if op["op"] == "put":
                    self.items[item] -= count
                    self.slots[op["to"]] = [{"name": item, "count": count}]
                    done.append({"op": "put", "put": item, "count": count, "to": op["to"]})
                else:
                    self.slots[op["from"]].pop()
                    self.items[item] += count
                    done.append({"op": "take", "took": {item: count}, "from": op["from"]})
            return {"done": done, "window": self.window()}
        raise MinecraftError("mock_not_implemented", name)


class AdvancementChainTest(TestCase):
    def test_advancement_chain_reuses_inventory_tools_and_waits_for_server(self):
        class Model:
            timeout = 30
            model = "offline"

            def decide(self, observation):
                raise AssertionError("The built-in skills should complete this test world")

        api = ProgressionAPI()
        planner = RuntimePlanner(Model(), skill=StrategyPlanner(api=api))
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
            Runner(api, StrategyPlanner(api=api), goal_advancements=(GOALS[-1],),
                   max_steps=4, recovery_max_attempts=2, sleep=lambda _: None,
                   log_file=Path(directory) / "alternate-tree.jsonl").run()
        self.assertEqual(api.walks, [api.blocked_tree, api.blocked_tree, api.wood_pos])
        self.assertEqual(api.actions, ["dig"])
        self.assertEqual(api.items["oak_log"], 1)
