import asyncio
import ast
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import httpx

from mc_harness.demo import DemoWorld, run_demo
from mc_harness.journal import Journal
from mc_harness.model import Advisor
from mc_harness.probe import Probe
from mc_harness.strategy import Action, Candidate


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_selects_a_different_block_on_the_empty_inventory_route(self):
        world = DemoWorld()
        chosen_points = []

        async def choose_second(request):
            payload = json.loads(request.content)
            self.assertEqual(payload["model"], "qwen3.6-35b-a3b")
            self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
            options = payload["messages"][-1]["content"].splitlines()[1:]
            first, second = (ast.literal_eval(option.split("坐标 ", 1)[1].split("，", 1)[0])
                             for option in options[:2])
            self.assertNotEqual(first, second)
            chosen_points.append(second)
            return httpx.Response(200, json={"choices": [{"message": {"content": "B"}}]})

        result = await run_demo(goal="raw_iron", from_empty=True, world=world,
                                model_transport=httpx.MockTransport(choose_second))
        self.assertEqual(result["结果"], "目标完成")
        self.assertTrue(chosen_points)
        first_dug = next(tuple(args["pos"]) for name, args in world.calls if name == "dig")
        self.assertEqual(first_dug, chosen_points[0])
        self.assertEqual(world.bag["raw_iron"], 1)

    async def test_from_empty_inventory_to_mined_raw_iron(self):
        world = DemoWorld()
        result = await run_demo(goal="raw_iron", from_empty=True, world=world)
        self.assertEqual(result["结果"], "目标完成")
        for item in ("wooden_pickaxe", "stone_pickaxe", "raw_iron"):
            self.assertEqual(world.bag[item], 1)
        dug = [tuple(args["pos"]) for name, args in world.calls if name == "dig"]
        self.assertTrue(any(point in dug and world.block(point) == "air"
                            for point in ((-1, 64, 1), (-1, 65, 1), (1, 64, -1), (1, 65, -1))))

    async def test_from_empty_inventory_rejects_preexisting_raw_iron(self):
        world = DemoWorld()
        world.bag["raw_iron"] = 1
        result = await run_demo(goal="raw_iron", from_empty=True, world=world)
        self.assertIn("起始背包非空", result["结果"])
        self.assertFalse(any(name in {"dig", "craft", "move_to"} for name, _ in world.calls))

    async def test_iron_pickaxe_after_lost_craft_reply(self):
        result = await run_demo(lost_reply=True)
        self.assertEqual(result["结果"], "目标完成")
        self.assertEqual(result["铁镐"], 1)
        self.assertEqual(result["工作台合成次数"], 1)
        self.assertEqual(result["报告"]["草案原始分"], 20)

    async def test_checkpoint_preserves_match_deadline_and_scores(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "场次")
            await journal.initialize()
            start = time.time()
            original_window = await journal.open_run(start, 28800, {"角色": "测试"})
            self.assertEqual(await journal.open_run(start + 60, 28800, {"角色": "测试"}), original_window)
            await journal.score([("progress", start, 5), ("progress", start + 1, 5)])
            self.assertEqual((await journal.report())["草案原始分"], 5)

    async def test_model_returns_fallback_while_previous_request_is_in_flight(self):
        sent = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def transport(request):
            calls.append(request)
            sent.set()
            await release.wait()
            return httpx.Response(200, json={"choices": [{"message": {"content": "A"}}]})

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "场次")
            await journal.initialize()
            advisor = Advisor("http://mock/v1", "mock", "qwen", journal,
                              transport=httpx.MockTransport(transport), limit=0.1)
            action = Action("dig", {}, "挖矿", "dig")
            candidates = [Candidate("甲", action, 1), Candidate("乙", action, 1)]
            try:
                first_request = asyncio.create_task(advisor.choose({}, candidates, remaining=9))
                await asyncio.wait_for(sent.wait(), timeout=1)
                self.assertIsNone(await asyncio.wait_for(first_request, timeout=1))
                self.assertIsNone(await advisor.choose({}, candidates, remaining=9))
                self.assertEqual(len(calls), 1)
                release.set()
                self.assertIsNone(await advisor.active)
                advisor.limit = 1
                self.assertEqual(await advisor.choose({}, candidates, remaining=9), 0)
            finally:
                await advisor.close()

    async def test_visible_scan_clips_the_entire_cube(self):
        points = [(-13, 76, 12), (-12, 76, 12), (12, 52, -12), (0, 64, 13)]

        async def observe(name, args):
            self.assertEqual((name, args["radius"]), ("find_blocks", 23))
            return {"blocks": [{"name": "iron_ore", "pos": point} for point in points]}

        api = SimpleNamespace(session=1, observe=observe)
        scope = (1, "mock", "overworld", None)
        snap = SimpleNamespace(scope=scope, pos=(0.1, 64.5, 0.9))
        probe = Probe(api)
        probe.enter(snap)
        self.assertEqual({point for _, point in await probe.visible(snap, {"iron_ore"})}, set(points[1:3]))
