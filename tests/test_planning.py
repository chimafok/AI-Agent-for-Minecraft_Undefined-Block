import asyncio
import json
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import httpx

from mc_harness.api import GameClient
from mc_harness.demo import DemoWorld
from mc_harness.journal import Journal
from mc_harness.model import Advisor
from mc_harness.planning import IRON_ARMOR, IRON_TOOLS, HybridPlanner
from mc_harness.probe import Probe
from mc_harness.runtime import Runtime
from mc_harness.strategy import ROUTES, Candidate, Strategy, move
from mc_harness.world import Observer, cell


class PlanningTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_recovery_excludes_failed_stands_and_can_backtrack(self):
        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"ready": True, "alive": True, "pos": [0.5, 64, 0.5],
                          "dimension": "overworld", "on_ground": True, "health": 20, "food": 20})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        back, first, second, detour = (-1, 64, 0), (1, 64, 0), (2, 64, 0), (0, 64, 1)
        probe.walked.extend((back, (0, 64, 0)))
        strategy = Strategy(api, probe)
        requests = []

        async def choose(request):
            requests.append(json.loads(request.content)["messages"])
            return httpx.Response(200, json={"choices": [{"message": {"content": "B"}}]})

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "game.sqlite3", "改道")
            await journal.initialize()
            advisor = Advisor("http://mock/v1", "mock", "qwen", journal, transport=httpx.MockTransport(choose))
            try:
                planner = HybridPlanner(advisor, strategy, observer, journal, {},
                                        goal="raw_iron", logger=None)
                await planner.refresh(snap, set(), 60, Counter())
                blocked = [Candidate("raw_iron", move(point, "已失败的移动"), 1) for point in (first, second)]
                planner.record_result(blocked[0], "failed", snap, Counter())
                self.assertFalse(planner.recovering)
                planner.record_result(blocked[1], "failed", snap, Counter())
                self.assertTrue(planner.recovering)
                alternative = Candidate("raw_iron", move(detour, "绕过当前路段"), 1)
                selected, source = await planner.select(
                    snap, {}, Counter(), [*blocked, alternative], False, observer.danger, time.monotonic() + 60)
                self.assertEqual((selected.objective, selected.action.evidence, source), ("探路", back, "模型"))
                self.assertFalse(planner.recovering)
            finally:
                await advisor.close()
            rows = await journal.export()
        self.assertEqual(len(requests), 1)
        self.assertIn("两次确认失败", requests[0][0]["content"])
        self.assertNotIn("已失败的移动", requests[0][-1]["content"])
        self.assertTrue(any(row["类型"] == "卡关改道" for row in rows))

    async def test_run_breaks_confirmed_movement_loop(self):
        cases = (("B", (0, 64, -2), "模型"), ("无效", (0, 64, 2), "规则"), ("B", None, "模型"))
        for reply, chosen, source in cases:
            with self.subTest(reply=reply, known_exit=chosen):
                await self.check_loop_escape(reply, chosen, source)

    async def check_loop_escape(self, reply, chosen, source):
        home, other = (0, 64, 0), (1, 64, 0)
        exits = [(0, 64, 2), (0, 64, -2)]
        world = DemoWorld()
        world.blocks.clear()
        walked = []
        requests = []

        async def respond(request):
            response = await world(request)
            if request.url.path.endswith("/move_to"):
                point = cell(world.pos)
                walked.append(point)
                if point not in {home, other}:
                    world.bag["raw_iron"] = 1
            return response

        async def choose(request):
            requests.append(json.loads(request.content)["messages"])
            return httpx.Response(200, json={"choices": [{"message": {"content": reply}}]})

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "game.sqlite3", "循环")
            await journal.initialize()
            start, finish = await journal.open_run(time.time(), 30, {})
            advisor = Advisor("http://mock/v1", "mock", "qwen", journal, transport=httpx.MockTransport(choose))
            try:
                async with GameClient("http://demo/api/v1", "demo", "demo",
                                      transport=httpx.MockTransport(respond)) as api:
                    probe = Probe(api)
                    runtime = Runtime(api, Observer(api, interval=0.025), probe, journal,
                                      goal="raw_iron", advisor=advisor, logger=None)

                    async def candidates(snap, *args, **kwargs):
                        point = other if cell(snap.pos) == home else home
                        looping = Candidate("raw_iron", move(point, "沿循环原路移动"), 1)
                        if chosen is None or not probe.deferred("move_to", point):
                            return [looping]
                        return [looping, *(Candidate("raw_iron", move(exit_point, "从已核对站位脱困"), 1)
                                           for exit_point in exits)]

                    runtime.strategy.candidates = candidates
                    self.assertEqual(await asyncio.wait_for(runtime.run(start, finish), 8), "目标完成")
            finally:
                await advisor.close()
            events = await journal.export()

        self.assertEqual(walked[:-1], [other, home] * 3)
        self.assertNotIn(walked[-1], {home, other})
        if chosen is not None:
            self.assertEqual(walked[-1], chosen)
        self.assertEqual(len(requests), 1)
        option = "B" if source == "模型" else "A"
        chosen_line = next(line for line in requests[0][-1]["content"].splitlines() if line.startswith(option + " "))
        self.assertIn(str(walked[-1]), chosen_line)
        self.assertIn("已重复 3 轮", requests[0][0]["content"])
        self.assertNotIn("沿循环原路移动", requests[0][-1]["content"])
        self.assertEqual(sum(row["类型"] == "循环检测" for row in events), 1)
        recovery = next(row["数据"] for row in events if row["类型"] == "卡关改道")
        self.assertEqual(recovery["来源"], source)

    async def test_repeated_movement_across_material_gains_is_not_a_loop(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        probe = Probe(api)
        planner = HybridPlanner(None, Strategy(api, probe), observer, None, {},
                                goal="raw_iron", logger=None)
        points = [(0, 64, 0), (1, 64, 0)]
        for index in range(7):
            x, y, z = points[index % 2]
            observer.publish({"ready": True, "alive": True, "pos": [x + 0.5, y, z + 0.5],
                              "dimension": "overworld", "on_ground": True})
            snap = observer.latest
            bag = Counter(oak_log=index)
            await planner.refresh(snap, set(), 60, bag)
            self.assertFalse(planner.recovering)
            action = move(points[(index + 1) % 2], "往返运送材料")
            planner.record_result(Candidate("raw_iron", action, 1), "success", snap, bag)

    async def test_model_batches_iron_ingots_and_continues_both_advancements(self):
        world = DemoWorld()
        world.blocks = {(1, 64, 0): "crafting_table", (-1, 64, 0): "furnace"}
        world.bag.update(raw_iron=8, coal=1, stick=2, oak_planks=6)
        targets = {IRON_TOOLS, IRON_ARMOR}
        world.progress.update(dict.fromkeys(ROUTES.keys() - targets, 0))
        requests = []
        scored = set()
        completed = asyncio.Event()

        async def respond(request):
            response = await world(request)
            if (request.url.path.endswith("/craft") and response.json()["ok"]
                    and json.loads(request.content)["item"] == "iron_boots"):
                world.complete("obtain_armor")
            return response

        async def choose(request):
            context = json.loads(request.content)["messages"]
            requests.append(context)
            return httpx.Response(200, json={"choices": [{"message": {"content": "C"}}]})

        def log(at, kind, data):
            if kind == "成就完成":
                scored.add(data["进度"])
                if targets <= scored:
                    completed.set()

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "game.sqlite3", "共备", live_log=log)
            await journal.initialize()
            start, finish = await journal.open_run(time.time(), 180, {})
            advisor = Advisor("http://mock/v1", "mock", "qwen", journal, transport=httpx.MockTransport(choose))
            try:
                async with GameClient("http://demo/api/v1", "demo", "demo",
                                      transport=httpx.MockTransport(respond)) as api:
                    runtime = Runtime(api, Observer(api, interval=0.025), Probe(api), journal,
                                      advisor=advisor, logger=None)
                    task = asyncio.create_task(runtime.run(start, finish))
                    try:
                        await asyncio.wait_for(completed.wait(), 8)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
            finally:
                await advisor.close()
            selections = [row["数据"] for row in await journal.export() if row["类型"] == "成就选择"]

        self.assertEqual(len(requests), 1)
        self.assertIn("已进入收尾", requests[0][0]["content"])
        self.assertIn("当前缺 iron_ingot×4", requests[0][-1]["content"])
        self.assertIn("备齐 8 块铁锭", requests[0][-1]["content"])
        additions = [op["count"] for name, params in world.calls if name == "window/act"
                     for op in params["ops"] if op.get("item") == "raw_iron"]
        self.assertEqual(additions, [8])
        self.assertEqual([args["item"] for name, args in world.calls if name == "craft"],
                         ["iron_pickaxe", "shield", "iron_boots"])
        self.assertEqual([(entry["成就"], entry["来源"]) for entry in selections],
                         [(IRON_TOOLS, "模型"), (IRON_ARMOR, "共享前置")])
        self.assertEqual(selections[0]["共备铁锭"], 8)
