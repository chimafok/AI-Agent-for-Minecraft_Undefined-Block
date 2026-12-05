import json
import math
import time
from collections import Counter
from tempfile import TemporaryDirectory
from pathlib import Path

import httpx

from .api import GameClient
from .inventory import pick_choices, stock
from .journal import Journal
from .minerals import MINE_ORES
from .model import Advisor
from .probe import Boundary, Probe
from .runtime import Runtime
from .strategy import RECIPES, STAIR_ROCK, MiningPassage
from .world import Observer


class DemoWorld:
    """只模拟公开接口和这条合成路线，供离线验收。"""

    def __init__(self):
        self.online = False
        self.bag = Counter()
        self.held = None
        self.offhand = None
        self.armor = {}
        self.pos = [0.5, 64, 0.5]
        self.progress = {}
        self.fuel = Counter()
        self.input = Counter()
        self.output = Counter()
        self.calls = []
        self.lose_craft_reply = False
        self.blocks = {
            (-1, 64, 0): "oak_log", (-1, 65, 0): "oak_log",
            (0, 64, -2): "oak_log", (0, 65, -2): "oak_log",
            (0, 66, -2): "oak_log", (-1, 66, 0): "oak_log",
            **{(x, y, z): "stone"
               for x, z in ((0, 2), (-2, 0), (2, 0), (0, -3), (2, 1), (2, 2), (3, 2))
               for y in (64, 65, 66)},
            **{(1, y, z): "iron_ore" for y in (64, 65) for z in (3, 4)},
        }
        self.add_mining_face((1, 64, 2), (1, 64, 3))
        self.add_mining_face((1, 64, 3), (1, 64, 4))

    def add_mining_face(self, stand, ore):
        _, floor, walls, roofs, cap = MiningPassage.for_ore(stand, ore).layout()
        for point in (floor, *walls, *roofs, *cap):
            self.blocks.setdefault(point, "andesite")

    def block(self, pos):
        return self.blocks.get(tuple(pos), "grass_block" if pos[1] == 63 else "air")

    @staticmethod
    def items(stock):
        return [{"name": name, "count": amount} for name, amount in stock.items() if amount > 0]

    @staticmethod
    def ok(**result):
        return httpx.Response(200, json={"ok": True, "result": result})

    @staticmethod
    def error(code):
        return httpx.Response(200, json={"ok": False, "error": {"code": code}})

    def complete(self, ident):
        self.progress.setdefault(f"minecraft:story/{ident}", int(time.time() * 1000))

    async def __call__(self, request):
        name = request.url.path.split("/api/v1/")[-1]
        params = json.loads(request.content) if request.content else dict(request.url.params)
        self.calls.append((name, params))
        if name == "auth/login":
            self.online = True
            return httpx.Response(200, json={"ok": True, "token": "mock"})
        if name == "auth/logout":
            self.online = False
            return self.ok()
        if name == "stop":
            return self.ok(stopped=True, action=None)
        if name == "connect":
            self.online = True
            return self.ok(ready=True)
        if name == "status":
            return self.ok(ready=self.online, alive=self.online, dimension="overworld", pos=self.pos,
                           health=20, food=20, busy=None, on_ground=True, in_water=False, yaw=0)
        if name == "inventory":
            return self.ok(items=self.items(self.bag), empty_slots=24,
                           held={"name": self.held} if self.held else None,
                           offhand={"name": self.offhand} if self.offhand else None,
                           armor={slot: {"name": item} for slot, item in self.armor.items()})
        if name == "events":
            return self.ok(events=[], last_seq=0, has_more=False)
        if name == "advancements":
            return self.ok(ready=True, advancements=[
                {"id": key, "status": "completed", "completed_at": ts} for key, ts in self.progress.items()
            ])
        if name == "find_blocks":
            return self.ok(blocks=[{"name": value, "pos": pos} for pos, value in self.blocks.items()
                                   if value in params["types"]])
        if name == "get_entities":
            return self.ok(entities=[])
        if name == "get_block":
            value = self.block(params["pos"])
            properties = {"distance": 2, "persistent": False} if value.endswith("_leaves") else {}
            return self.ok(name=value, diggable=value != "air", harvest_tool_ok=True, properties=properties)
        if name == "move_to":
            self.pos = [math.floor(params["x"]) + 0.5, params["y"], math.floor(params["z"]) + 0.5]
            return self.ok(pos=self.pos)
        if name == "equip":
            item = params["item"]
            slot = params.get("slot", "hand")
            if slot == "off-hand":
                if self.offhand:
                    self.bag[self.offhand] += 1
                self.bag[item] -= 1
                self.offhand = item
            elif slot != "hand":
                slot = "chest" if slot == "torso" else slot
                if slot in self.armor:
                    self.bag[self.armor[slot]] += 1
                self.bag[item] -= 1
                self.armor[slot] = item
            else:
                self.held = item
            return self.ok(held={"name": self.held})
        if name == "place":
            item = params["item"]
            if self.bag[item] <= 0 or self.block(params["pos"]) != "air":
                return self.error("place_failed")
            self.bag[item] -= 1
            self.blocks[tuple(params["pos"])] = item
            return self.ok(placed=item, pos=params["pos"])
        if name == "dig":
            point = tuple(params["pos"])
            block = self.blocks.pop(point, None)
            if block is None:
                return self.error("nothing_to_dig")
            _, tier = MINE_ORES.get(block, ("", int(block in STAIR_ROCK)))
            if tier:
                self.held = next((pick for pick in reversed(pick_choices(tier)) if self.bag[pick]), None)
            output = {"stone": "cobblestone", "iron_ore": "raw_iron"}.get(block, block)
            self.bag[output] += 1
            if output == "cobblestone":
                self.complete("mine_stone")
            return self.ok(dug=block, gained={output: 1})
        if name == "craft":
            item = params["item"]
            output, inputs, needs_table = RECIPES[item]
            if needs_table and "crafting_table" not in self.blocks.values():
                return self.error("need_crafting_table")
            batches = params["count"] // output
            mapping = {"@planks": "oak_planks", "@stone": "cobblestone", "@coal": "coal"}
            if any(stock(self.bag, key) < n * batches for key, n in inputs.items()):
                return self.error("missing_ingredients")
            for key, n in inputs.items():
                self.bag[mapping.get(key, key)] -= n * batches
            self.bag[item] += output * batches
            if item == "stone_pickaxe":
                self.complete("upgrade_tools")
            if item == "iron_pickaxe":
                self.complete("iron_tools")
            if item == "iron_boots":
                self.complete("obtain_armor")
            if item in {"diamond_helmet", "diamond_boots", "diamond_chestplate", "diamond_leggings"}:
                self.complete("shiny_gear")
            if self.lose_craft_reply and item == "crafting_table":
                self.lose_craft_reply = False
                raise httpx.ReadTimeout("模拟回执丢失", request=request)
            return self.ok(crafted=item, gained=output * batches)
        if name == "window/view":
            return self.ok(**self.furnace_view())
        if name == "window/act":
            operation = params["ops"][0]
            if operation["op"] == "put":
                item, count = operation["item"], operation["count"]
                if self.bag[item] < count:
                    return self.error("missing_item")
                self.bag[item] -= count
                target = self.fuel if operation["to"] == "fuel" else self.input
                target[item] += count
                if sum(self.fuel.values()) and self.input["raw_iron"]:
                    self.output["iron_ingot"] += self.input.pop("raw_iron")
                    self.fuel.clear()
            if operation["op"] == "take":
                if self.output["iron_ingot"]:
                    self.complete("smelt_iron")
                self.bag.update(self.output)
                self.output.clear()
            return self.ok(done=[operation], window=self.furnace_view())
        return self.error("unknown_api")

    def furnace_view(self):
        return {"sections": {"fuel": self.items(self.fuel), "input": self.items(self.input),
                             "output": self.items(self.output)}, "info": {"burning": False}}


async def run_demo(*, lost_reply=False, goal="iron_pickaxe", from_empty=False, world=None, model_transport=None):
    with TemporaryDirectory() as directory:
        world = DemoWorld() if world is None else world
        world.lose_craft_reply = lost_reply
        journal = Journal(Path(directory) / "demo.sqlite3", "demo")
        await journal.initialize()
        # The iron route includes gathering for the shield and returning to the mine entrance.
        start, finish = await journal.open_run(time.time(), 90 if goal == "iron_pickaxe" else 40, {"离线": True})
        transport = httpx.MockTransport(world)
        advisor = None
        if model_transport is not None:
            advisor = Advisor("http://demo/v1", "demo", "qwen3.6-35b-a3b", journal, transport=model_transport)
        try:
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=transport) as api:
                runtime = Runtime(api, Observer(api, interval=0.025), Probe(api, {"overworld": Boundary(0, 0, 50)}),
                                  journal, advisor=advisor, goal=goal, from_empty=from_empty, logger=lambda _: None)
                result = await runtime.run(start, finish)
        finally:
            if advisor is not None:
                await advisor.close()
        report = await journal.report()
        return {"结果": result, "铁镐": world.bag["iron_pickaxe"], "报告": report,
                "工作台合成次数": sum(name == "craft" and args["item"] == "crafting_table"
                                      for name, args in world.calls)}
