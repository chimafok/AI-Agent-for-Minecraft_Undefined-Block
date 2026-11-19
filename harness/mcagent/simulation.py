"""Small offline game simulators for deterministic harness acceptance."""
from collections import Counter

from .api import MinecraftError


class FakeAPI:
    """Small state simulator for wiring tests, not a Minecraft physics simulator."""
    def __init__(self):
        self.items = Counter()
        self.wood_pos = [2, 64, 0]
        self.has_wood = True
        self.actions = []

    def observe(self, name, args=None):
        if name == "status":
            return {"pos": [0, 64, 0], "health": 20, "food": 20, "alive": True,
                    "ready": True, "busy": None, "dimension": "overworld"}
        if name == "inventory":
            return {"items": [{"name": k, "count": v} for k, v in self.items.items() if v],
                    "empty_slots": 35}
        if name == "events": return {"events": [], "last_seq": 0}
        if name == "advancements": return {"advancements": []}
        if name == "get_entities": return {"entities": []}
        if name == "find_blocks":
            return {"blocks": [{"name": "oak_log", "pos": self.wood_pos, "dist": 2.0}]
                    if self.has_wood else []}
        raise MinecraftError("mock_not_implemented", name)

    def act(self, name, args):
        self.actions.append(name)
        if name == "dig" and args.get("pos") == self.wood_pos and self.has_wood:
            self.items["oak_log"] += 1
            self.has_wood = False
            return {"dug": "oak_log", "gained": {"oak_log": 1}}
        if name == "craft" and args.get("item") == "oak_planks" and self.items["oak_log"] >= 1:
            self.items["oak_log"] -= 1
            self.items["oak_planks"] += 4
            return {"crafted": "oak_planks", "gained": 4}
        if name == "craft" and args.get("item") == "crafting_table" and self.items["oak_planks"] >= 4:
            self.items["oak_planks"] -= 4
            self.items["crafting_table"] += 1
            return {"crafted": "crafting_table", "gained": 1}
        raise MinecraftError("missing_ingredients", "mock cannot perform requested action")


GOALS = ("minecraft:story/mine_stone", "minecraft:story/upgrade_tools", "minecraft:story/smelt_iron")
ROOT = "minecraft:story/root"


class StorySimulation(FakeAPI):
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
        self.blocks.pop((1, 64, 0))
        self.blocks.update({(1, 63, 0): "dirt", (0, 63, 1): "dirt"})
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
            cell = tuple(args["pos"]) if "pos" in args else (self.table if item == "crafting_table" else self.furnace)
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
