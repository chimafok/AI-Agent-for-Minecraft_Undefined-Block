import asyncio
import ast
import io
import json
import math
import sqlite3
import tempfile
import time
import unittest
from collections import Counter
from contextlib import asynccontextmanager, redirect_stdout
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx

from mc_harness.__main__ import main, options, run_live
from mc_harness.actions import FOOD_SUPPLY
from mc_harness.api import TERRAIN_CONNECTIONS, GameClient, GameError
from mc_harness.demo import DemoWorld, run_demo
from mc_harness.execution import LEGACY_PASSAGE_SUMMARY, Executor
from mc_harness.journal import Journal
from mc_harness.mine_exit import MINE_EXIT_DIRECT, MINE_FLOOR_REPLACEMENT, MINE_SUPPLY_RETURN
from mc_harness.minerals import follows_vein
from mc_harness.model import Advisor
from mc_harness.navigation import Terrain
from mc_harness.probe import Probe, SCAN_OFFSETS, cube_scan_interval
from mc_harness.runtime import Runtime, WaitTimedOut
from mc_harness.safety import ARCHER_RANGE
from mc_harness.strategy import (
    MINED_DROP_SETTLE_SECONDS, ROUTES, Action, Candidate, MiningPassage, PassageSupply, Strategy, move,
)
from mc_harness.world import Observer, cell, stand_position


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_continuous_wait_replans_across_reasons_and_resets_after_progress(self):
        now = 100.0
        api = SimpleNamespace(session=1, stop=AsyncMock(return_value={"released": True}))
        observer = Observer(api, clock=lambda: now)
        observer.publish({"ready": True, "alive": True, "on_ground": True, "pos": [0.5, 64, 0.5], "busy": "dig"})
        journal = SimpleNamespace(live_log=None, event=AsyncMock())
        runtime = Runtime(api, observer, Probe(api), journal, competition_route=True)
        idle_until = time.time() + 60
        work = {"rounds": 0, "idle_until": idle_until, "round": {"until": idle_until}}
        runtime.route.state = {"stage": 8, "overworld_work": work}
        runtime.strategy.mining_targets["diamond"] = ("diamond_ore", (1, 64, 0))
        runtime.strategy.climb_target = (1, 67, 0)

        await runtime.report_wait("等待游戏就绪")
        now += 15
        observer.publish(observer.latest.status)
        await runtime.report_wait("等待上一条动作核对", observer.latest)
        api.stop.assert_awaited_once()
        self.assertFalse(runtime.strategy.mining_targets)
        self.assertIsNone(runtime.strategy.climb_target)
        self.assertLess(work["round"]["until"], idle_until)
        self.assertEqual([call.args[0] for call in journal.event.await_args_list], ["等待恢复", "中断"])

        now += 10
        await runtime.report_wait("等待空闲或刷新状态")
        api.stop.assert_awaited_once()
        self.assertEqual(journal.event.await_count, 2)

        work["rounds"] += 1
        now += 50
        await runtime.report_wait("等待新的主世界观测")
        self.assertEqual(journal.event.await_count, 2)

        action = Action("craft", {"item": "stick"}, "制作木棍", "gain", "stick")
        journal.finish_action = AsyncMock()
        await runtime.executor.finish(1, action, "已确认")
        now += 60
        await runtime.report_wait("暂无可确认的返程路段")
        self.assertEqual(journal.event.await_count, 2)

        now += 60
        with self.assertRaisesRegex(WaitTimedOut, "等待熔炉完成熔炼"):
            await runtime.report_wait("等待熔炉完成熔炼")
        self.assertEqual(journal.event.await_args.args, ("等待超时",))

    async def test_run_exits_after_readiness_wait_times_out(self):
        world = DemoWorld()
        async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(world)) as api:
            with tempfile.TemporaryDirectory() as directory:
                journal = Journal(Path(directory) / "runtime.sqlite3", "wait-timeout")
                await journal.initialize()
                checkpoint = {"server": "mock", "stage": 6, "portals": {}, "eyes": []}
                await journal.event("成就路线检查点", state=checkpoint)
                observer = Observer(api, interval=0.02)
                runtime = Runtime(api, observer, Probe(api), journal, logger=None, competition_route=True)
                with (patch.object(runtime, "ready", return_value=False),
                      patch("mc_harness.runtime.WAIT_RECHECK_AFTER", 0.01),
                      patch("mc_harness.runtime.WAIT_EXIT_AFTER", 0.3)):
                    outcome = await asyncio.wait_for(runtime.run(time.time(), float("inf")), 3)
                events = [event for event in await journal.export() if event["类型"] != "动作"]
                self.assertEqual(outcome, "连续等待超时：等待游戏就绪")
                self.assertTrue(runtime.reconnect_requested)
                self.assertIn("等待恢复", [event["类型"] for event in events])
                self.assertIn("等待超时", [event["类型"] for event in events])
                self.assertEqual(events[-1]["类型"], "结束")
                self.assertEqual(events[-1]["数据"]["原因"], outcome)
                self.assertEqual(await journal.achievement_checkpoint(), checkpoint)

    async def test_live_run_reconnects_after_wait_timeout_and_keeps_the_verified_start(self):
        world = DemoWorld()
        world.bag["raw_iron"] = 1
        connections, closed, windows = [], [], []
        original_ready, original_run = Runtime.ready, Runtime.run

        @asynccontextmanager
        async def connect(*_):
            self.assertEqual(closed, connections)
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(world)) as api:
                connections.append(api)
                yield api
            closed.append(api)

        async def ready(runtime):
            if runtime.api is connections[0]:
                return False
            return await original_ready(runtime)

        async def run_attempt(runtime, start, finish):
            windows.append((start, finish))
            return await original_run(runtime, start, finish)

        args = options(["--lan-port", "12345", "--lan-auth", "offline", "run", "--from-empty", "--duration", "30"])
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "runtime.sqlite3", "reconnect")
            await journal.initialize()
            await journal.event("空背包开局")
            dig = Action("dig", {"pos": [1, 64, 0]}, "采铁", "break_block", "raw_iron",
                         block="iron_ore", evidence=(1, 64, 0))
            ident = await journal.start_action({"action": dig.serialize(), "before": {"pos": (0.5, 64, 0.5), "count": 0}})
            await journal.finish_action(ident, {"状态": "已确认"})

            with (patch("mc_harness.__main__.game_connection", new=connect),
                  patch.object(Runtime, "ready", new=ready),
                  patch.object(Runtime, "run", new=run_attempt),
                  patch("mc_harness.runtime.WAIT_RECHECK_AFTER", 0.01),
                  patch("mc_harness.runtime.WAIT_EXIT_AFTER", 1.0),
                  redirect_stdout(io.StringIO())):
                outcome = await asyncio.wait_for(run_live(args, journal), 8)

            self.assertEqual(outcome, "目标完成")
            self.assertEqual(len(connections), 2)
            self.assertEqual(closed, connections)
            self.assertEqual(windows, [windows[0]] * 2)
            self.assertEqual((await journal.run_configuration())[:2], windows[0])
            events = [event for event in await journal.export() if event["类型"] != "动作"]
            self.assertEqual([event["类型"] for event in events].count("空背包开局"), 1)
            self.assertEqual([event["类型"] for event in events].count("自动重进"), 1)
            self.assertEqual([event["数据"]["原因"] for event in events if event["类型"] == "结束"],
                             ["连续等待超时：等待游戏就绪", "目标完成"])

    async def test_full_inventory_cleanup_runs_for_item_and_mob_goals(self):
        class FullInventoryWorld(DemoWorld):
            def __init__(self, *, lose_first_reply):
                super().__init__()
                self.bag.update(rotten_flesh=2, redstone=4, feather=1)
                self.dropped = asyncio.Event()
                self.lose_first_reply = lose_first_reply

            async def __call__(self, request):
                name = request.url.path.split("/api/v1/")[-1]
                if name == "inventory":
                    return self.ok(items=self.items(self.bag), empty_slots=int(not self.bag["rotten_flesh"]))
                if name == "drop":
                    params = json.loads(request.content)
                    self.calls.append((name, params))
                    self.bag[params["item"]] -= params["count"]
                    if params["item"] == "rotten_flesh" and self.lose_first_reply:
                        self.lose_first_reply = False
                        raise httpx.ReadTimeout("drop completed without a reply", request=request)
                    if params["item"] == "redstone":
                        self.dropped.set()
                    return self.ok()
                return await super().__call__(request)

        for goals in ({"goal": "raw_iron"}, {"goal_mob": "zombie"}):
            with self.subTest(goals=goals), tempfile.TemporaryDirectory() as directory:
                world = FullInventoryWorld(lose_first_reply="goal_mob" in goals)
                journal = Journal(Path(directory) / "game.sqlite3", "cleanup", live_log=lambda *_: None)
                await journal.initialize()
                start, finish = await journal.open_run(time.time(), 10, {})
                async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(world)) as api:
                    runtime = Runtime(api, Observer(api, interval=0.025), Probe(api), journal, logger=None, **goals)
                    task = asyncio.create_task(runtime.run(start, finish))
                    try:
                        await asyncio.wait_for(world.dropped.wait(), 5)
                    finally:
                        task.cancel()
                        await asyncio.gather(task, return_exceptions=True)
                self.assertEqual([args for name, args in world.calls if name == "drop"], [
                    {"item": "rotten_flesh", "count": 2},
                    {"item": "redstone", "count": 4},
                ])
                self.assertEqual(world.bag["feather"], 1)

    async def test_inventory_cleanup_skips_a_discard_when_the_latest_stock_is_already_safe(self):
        strategy = Strategy(None, Probe(None))
        snap = SimpleNamespace(scope=(1, "test", "overworld", 0), status={"on_ground": True})
        full = {"empty_slots": 0, "items": [{"name": "cobblestone", "count": 76}]}
        action = strategy.inventory_cleanup_candidate(snap, full, Counter(cobblestone=76)).action
        changed = {"empty_slots": 0, "items": [{"name": "cobblestone", "count": 64}]}
        observer = SimpleNamespace(danger=0, invalidate_inventory=lambda: None, inventory=AsyncMock(return_value=changed))
        api = SimpleNamespace(act=AsyncMock())
        executor = Executor(api, observer, strategy.probe, None, strategy)
        result = await executor.perform(action, snap, full, time.monotonic() + 1)
        self.assertEqual(result, "skipped")
        api.act.assert_not_awaited()

    async def test_equips_a_carried_weapon_before_engaging_a_lone_hostile(self):
        class EncounterWorld(DemoWorld):
            def __init__(self, weapon_status_lag):
                super().__init__()
                self.blocks.clear()
                self.held = "diamond_pickaxe"
                self.bag.update(diamond_pickaxe=1, diamond_sword=1)
                self.weapon_status_lag = weapon_status_lag
                self.weapon_status_reads = 0
                self.reacted = asyncio.Event()
                self.mob = {"id": 7, "name": "spider", "pos": [3.55, 64, 0.5], "dist": 3.05}

            async def __call__(self, request):
                if request.url.path.endswith("/status"):
                    held = self.held
                    if held == "diamond_sword":
                        self.weapon_status_reads += 1
                        if self.weapon_status_lag is None or self.weapon_status_reads <= self.weapon_status_lag:
                            held = "diamond_pickaxe"
                    return self.ok(ready=self.online, alive=self.online, dimension="overworld", pos=self.pos,
                                   health=20, food=20, on_ground=True, held={"name": held},
                                   nearest_hostile=self.mob)
                if request.url.path.endswith("/get_entities"):
                    return self.ok(entities=[self.mob])
                if request.url.path.endswith("/attack"):
                    params = json.loads(request.content)
                    self.calls.append(("attack", params))
                    self.reacted.set()
                    return self.ok(hits=1, hit_log=[{"entity_id": self.mob["id"], "dist": 3.05,
                                                     "target_pos": self.mob["pos"]}])
                return await super().__call__(request)

        for lag in (0, 4, None):
            with self.subTest(weapon_status_lag=lag), tempfile.TemporaryDirectory() as directory:
                world = EncounterWorld(lag)
                journal = Journal(Path(directory) / "game.sqlite3", "encounter", live_log=lambda *_: None)
                await journal.initialize()
                start, finish = await journal.open_run(time.time(), 15, {})
                async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(world)) as api:
                    runtime = Runtime(api, Observer(api, interval=0.025), Probe(api), journal,
                                      competition_route=True, logger=None)

                    def signal_retreat(*_):
                        world.reacted.set()

                    with patch.object(runtime.combat, "retreat_action", side_effect=signal_retreat) as retreat:
                        task = asyncio.create_task(runtime.run(start, finish))
                        try:
                            await asyncio.wait_for(world.reacted.wait(), 6)
                        finally:
                            task.cancel()
                            await asyncio.gather(task, return_exceptions=True)

                    combat = [(name, args) for name, args in world.calls if name in {"equip", "attack", "move_to"}]
                    self.assertEqual(combat[0], ("equip", {"item": "diamond_sword", "slot": "hand"}))
                    if lag is None:
                        self.assertEqual(len(combat), 1)
                        retreat.assert_awaited_once()
                    else:
                        self.assertEqual([name for name, _ in combat], ["equip", "attack"])
                        self.assertEqual(combat[1][1]["entity_id"], 7)
                        retreat.assert_not_awaited()

    async def test_retreat_checks_mining_shelter_before_starting(self):
        class MineWorld(DemoWorld):
            def __init__(self, *, name, distance, obstruction):
                super().__init__()
                self.bag["oak_log"] = 1
                self.mob = {"id": 7, "name": name, "pos": [distance + 0.5, 64, 0.5], "dist": distance}
                self.blocks = {(x, y, 0): "air" for x in range(distance + 1) for y in (64, 65)}
                if obstruction:
                    self.blocks.update({(distance // 2, y, 0): obstruction for y in (64, 65)})

            def block(self, pos):
                return self.blocks.get(tuple(pos), "stone")

            async def __call__(self, request):
                if request.url.path.endswith("/status"):
                    nearest = {key: self.mob[key] for key in ("id", "name", "dist")}
                    return self.ok(ready=self.online, alive=self.online, dimension="overworld", pos=self.pos,
                                   health=20, food=20, on_ground=True, nearest_hostile=nearest)
                if request.url.path.endswith("/get_entities"):
                    return self.ok(entities=[self.mob])
                if request.url.path.endswith("/get_block"):
                    point = json.loads(request.content)["pos"]
                    if self.block(point) == "unknown":
                        return self.ok()
                return await super().__call__(request)

        async def idle_scan(_):
            await asyncio.Event().wait()

        cases = (("creeper", 6, "stone"), ("creeper", 6, "unknown"), ("creeper", 6, None),
                 ("zombie", 3, "stone"), ("zombie", 3, None),
                 ("skeleton", ARCHER_RANGE, "stone"), ("skeleton", ARCHER_RANGE, None),
                 ("skeleton", ARCHER_RANGE, "oak_fence"))
        for name, distance, obstruction in cases:
            with self.subTest(name=name, distance=distance, obstruction=obstruction), tempfile.TemporaryDirectory() as directory:
                world = MineWorld(name=name, distance=distance, obstruction=obstruction)
                journal = Journal(Path(directory) / "game.sqlite3", "shelter", live_log=lambda *_: None)
                await journal.initialize()
                start, finish = await journal.open_run(time.time(), 1.5, {})
                async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(world)) as api:
                    runtime = Runtime(api, Observer(api, interval=0.025), Probe(api), journal,
                                      goal="oak_log", logger=None)
                    with (patch.object(runtime.probe, "scan_mining_shelter", side_effect=idle_scan),
                          patch.object(runtime.probe, "scan_archer_lanes", side_effect=idle_scan),
                          patch.object(runtime.probe, "shot_lanes", wraps=runtime.probe.shot_lanes) as rays,
                          patch("mc_harness.api.TERRAIN_REQUESTS_PER_SECOND", 10_000),
                          patch.object(runtime.combat, "retreat_action", return_value=None),
                          patch.object(runtime.combat, "start_retreat", wraps=runtime.combat.start_retreat) as retreat):
                        result = await asyncio.wait_for(runtime.run(start, finish), 5)

                    self.assertEqual(rays.called, name == "skeleton" and obstruction != "stone")
                    if obstruction:
                        retreat.assert_not_called()
                        self.assertEqual(result, "目标完成")
                    else:
                        self.assertTrue(retreat.called)
                        self.assertEqual([threat[2] for threat in retreat.call_args_list[0].args[0]], [7])
                    self.assertTrue(any(action == "get_block" for action, _ in world.calls))

    async def test_retreat_shelter_check_yields_to_a_new_environmental_danger(self):
        mob = {"id": 7, "name": "creeper", "pos": [2.5, 64, 0.5]}
        api = SimpleNamespace(session=1, observe=AsyncMock(return_value={"entities": [mob]}))
        observer = Observer(api)
        status = {"ready": True, "alive": True, "pos": (0.5, 64, 0.5), "dimension": "overworld"}
        observer.publish(status)
        await observer.refresh_hostiles(observer.latest)
        probe = Probe(api)
        probe.enter(observer.latest)
        runtime = Runtime(api, observer, probe, None)

        async def refresh(_):
            observer.publish({**status, "in_lava": True})
            await asyncio.Event().wait()

        with (patch.object(probe, "refresh_mining_shelter", side_effect=refresh) as shelter,
              patch("mc_harness.runtime.MINING_SHELTER_TIMEOUT", 5)):
            current, _ = await asyncio.wait_for(runtime.assess_hostile_threats(observer.latest), 1)

        shelter.assert_awaited_once()
        self.assertIs(current, observer.latest)
        self.assertTrue(current.status.get("in_lava"))

    async def test_excavation_invalidates_only_the_changed_snapshot_cell(self):
        changed, adjacent = (1, 64, 0), (1, 63, 0)
        names = {changed: "stone", adjacent: "stone"}
        observe = AsyncMock(side_effect=lambda _, args: {"name": names[tuple(args["pos"])]})
        probe = Probe(SimpleNamespace(session=1, observe=observe))
        snap = SimpleNamespace(scope=(1, "test", "overworld", None), pos=(0.5, 64, 0.5))
        probe.enter(snap)
        await probe.block(snap, changed)
        await probe.block(snap, adjacent)
        probe.cache[snap.scope, adjacent] = time.monotonic() - 10, {"name": "stone"}

        names[changed] = "air"
        probe.invalidate(changed)
        observe.reset_mock()
        self.assertEqual((await probe.block(snap, adjacent))["name"], "stone")
        self.assertEqual((await probe.block(snap, changed))["name"], "air")
        self.assertEqual((await probe.block(snap, changed))["name"], "air")
        observe.assert_awaited_once_with("get_block", {"pos": list(changed)})

    async def test_terrain_requests_leave_inventory_and_entities_available(self):
        saturated = asyncio.Event()
        release = asyncio.Event()
        active = 0

        async def respond(request):
            nonlocal active
            endpoint = request.url.path.rsplit("/", 1)[-1]
            if endpoint in {"get_block", "find_blocks"}:
                active += 1
                if active == TERRAIN_CONNECTIONS:
                    saturated.set()
                await release.wait()
            return httpx.Response(200, json={"ok": True, "result": {"endpoint": endpoint}})

        async with GameClient("http://test/api/v1", "demo", "demo", transport=httpx.MockTransport(respond)) as api:
            terrain = asyncio.gather(*(api.observe("get_block") for _ in range(TERRAIN_CONNECTIONS)),
                                     api.observe("find_blocks"))
            try:
                async with asyncio.timeout(2):
                    await saturated.wait()
                    self.assertEqual(await api.observe("inventory"), {"endpoint": "inventory"})
                    self.assertEqual(await api.observe("get_entities"), {"endpoint": "get_entities"})
                    self.assertEqual(active, TERRAIN_CONNECTIONS)
            finally:
                release.set()
                await terrain

    async def test_reconnect_respects_the_server_retry_interval_after_rate_limiting(self):
        async def login():
            raise GameError("rate_limited", details={"retry_after_s": 90})

        api = SimpleNamespace(token=None, login=login)
        observer = Observer(api)
        runtime = Runtime(api, observer, Probe(api), None)
        start = time.monotonic()
        with self.assertRaisesRegex(GameError, "rate_limited"):
            await runtime.ready()
        self.assertGreaterEqual(runtime.next_reconnect, start + 90)
        self.assertFalse(await runtime.ready())

    async def test_score_run_stops_when_every_implemented_route_is_complete(self):
        world = DemoWorld()
        for advancement in ROUTES:
            world.progress[advancement] = int(time.time() * 1000)

        result = await run_demo(goal=None, world=world)

        self.assertEqual(result["结果"], "全部计分路线完成")

    async def test_water_recovery_does_not_start_or_wait_for_an_enemy_retreat(self):
        class SubmergedWorld(DemoWorld):
            submerged = True

            async def __call__(self, request):
                path = request.url.path
                if path.endswith("/status") and self.submerged:
                    return self.ok(ready=self.online, alive=self.online, dimension="overworld",
                                   pos=[0.5, 59, 0.5], health=20, food=20, busy=None, on_ground=False,
                                   in_water=True, submerged=True, oxygen=None)
                if path.endswith("/control"):
                    self.submerged = False
                    self.bag["oak_log"] = 1
                    return self.ok()
                return await super().__call__(request)

        world = SubmergedWorld()
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "game.sqlite3", "submerged", live_log=lambda *_: None)
            await journal.initialize()
            start, finish = await journal.open_run(time.time(), 5, {})
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(world)) as api:
                runtime = Runtime(api, Observer(api, interval=0.025), Probe(api), journal,
                                  goal="oak_log", logger=None)
                with patch.object(runtime.combat, "start_retreat", wraps=runtime.combat.start_retreat) as start_retreat:
                    result = await asyncio.wait_for(runtime.run(start, finish), 6)
                start_retreat.assert_not_called()
            events = await journal.export()

        self.assertEqual(result, "目标完成")
        self.assertTrue(any(event["类型"] == "生存接管" and event["数据"]["原因"] == "水下换气"
                            for event in events))
        self.assertFalse(any(event["类型"] == "等待" and event["数据"]["原因"] == "确认脱离追击范围后再继续任务"
                             for event in events))

    async def test_rule_planning_stops_at_the_first_executable_advancement(self):
        mine_stone = "minecraft:story/mine_stone"
        upgrade_tools = "minecraft:story/upgrade_tools"
        smelt_iron = "minecraft:story/smelt_iron"
        scores = dict.fromkeys((mine_stone, upgrade_tools, smelt_iron), 5)
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        strategy = Strategy(api, Probe(api))
        walking = move((1, 64, 0), "朝已观察到的原木走")

        with patch.object(strategy, "need", return_value=walking) as need:
            candidates = await strategy.candidates(snap, {}, set(), scores)
            self.assertEqual([candidate.objective for candidate in candidates], [mine_stone])
            self.assertEqual(need.await_count, 1)

            need.reset_mock()
            candidates = await strategy.candidates(snap, {}, set(), scores, compare_advancements=True)
            self.assertEqual([candidate.objective for candidate in candidates], [mine_stone, upgrade_tools, smelt_iron])
            self.assertEqual(need.await_count, 3)

            need.reset_mock()
            need.side_effect = [None, walking]
            candidates = await strategy.candidates(snap, {}, set(), scores)
            self.assertEqual([candidate.objective for candidate in candidates], [upgrade_tools])
            self.assertEqual(need.await_count, 2)

    async def test_cube_scanner_uses_get_block_and_reuses_overlap_after_moving(self):
        self.assertEqual(len(SCAN_OFFSETS), 25 ** 3)
        self.assertIn((12, -12, 12), SCAN_OFFSETS)
        self.assertEqual(SCAN_OFFSETS[0], (0, 0, 0))
        self.assertGreater(cube_scan_interval(16), cube_scan_interval(4))
        self.assertAlmostEqual(cube_scan_interval(16), 0.5)
        calls = []

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            calls.append(tuple(args["pos"]))
            return {"name": "diamond_ore" if args["pos"][0] == 12 else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        status = {"state": "play", "ready": True, "alive": True, "pos": [0.5, 64, 0.5]}
        observer = Observer(api)
        observer.publish(status)
        probe = Probe(api, cube_batch=16)
        probe.enter(observer.latest)
        with patch("mc_harness.probe.SCAN_OFFSETS", [(0, 0, 0), (1, 0, 0), (12, -12, 12)]):
            scanner = asyncio.create_task(probe.scan_cube(observer))
            try:
                await asyncio.sleep(0.05)
                self.assertEqual(calls, [])
                probe.cube_requested.set()
                async with asyncio.timeout(2):
                    while len(calls) < 3:
                        await asyncio.sleep(0.01)
                    self.assertEqual(probe.mineral_hits(observer.latest, {"diamond_ore"}),
                                     [("diamond_ore", (12, 52, 12))])
                    self.assertEqual(set(probe.cube_stones), {(0, 64, 0), (1, 64, 0)})
                    observer.publish({**status, "pos": [1.5, 64, 0.5]})
                    while len(calls) < 5:
                        await asyncio.sleep(0.01)
                    self.assertEqual(calls.count((1, 64, 0)), 1)
                    self.assertIn((13, 52, 12), calls)
                    self.assertNotIn((13, 52, 12), probe.cube_stones)
                    probe.invalidate((12, 52, 12))
                    self.assertEqual(probe.mineral_hits(observer.latest, {"diamond_ore"}), [])
            finally:
                scanner.cancel()
                await asyncio.gather(scanner, return_exceptions=True)

    async def test_ore_candidates_merge_exposed_and_buried_locations_by_distance(self):
        buried, exposed = (1, 64, 0), (4, 64, 0)

        async def observe(name, args):
            if name == "get_block":
                return {"name": "diamond_ore"}
            self.assertEqual(name, "find_blocks")
            return {"blocks": [{"name": "diamond_ore", "pos": exposed}]}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), scope=(1, "mock", "overworld", None))
        probe = Probe(api, cube_batch=16)
        probe.enter(snap)
        await probe.block(snap, buried)
        self.assertEqual(await probe.ore_candidates(snap, {"diamond_ore"}),
                         ([("diamond_ore", buried), ("diamond_ore", exposed)], {exposed}))
        self.assertIn(exposed, probe.cube_seen)
        self.assertEqual(await probe.ore_candidates(snap, {"diamond_ore"}),
                         ([("diamond_ore", buried), ("diamond_ore", exposed)], {exposed}))

    async def test_ore_search_expands_only_when_the_requested_ore_is_missing_nearby(self):
        coal = (1, 64, 0)
        diamond = (100, 64, 0)
        scans = []

        async def observe(name, args):
            self.assertEqual(name, "find_blocks")
            scans.append(args)
            if args["radius"] == 23:
                return {"blocks": [{"name": "coal_ore", "pos": coal}]}
            return {"blocks": [{"name": "diamond_ore", "pos": diamond}]}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api, cube_batch=4)
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), scope=(1, "mock", "overworld", None))
        probe.enter(snap)

        nearby = {"coal_ore", "diamond_ore"}
        self.assertEqual(await probe.ore_candidates(snap, nearby, scout_types={"coal_ore"}),
                         ([("coal_ore", coal)], {coal}))
        self.assertEqual(await probe.ore_candidates(snap, nearby, scout_types={"diamond_ore"}),
                         ([("coal_ore", coal), ("diamond_ore", diamond)], {coal, diamond}))
        self.assertEqual(scans[1], {"types": ["diamond_ore"], "radius": 128, "limit": 16})
        self.assertEqual(len(scans), 2)
        self.assertEqual(probe.recent_visible(snap, "diamond_ore"), [])
        self.assertEqual(await probe.visible(snap, set()), [])
        self.assertEqual(len(scans), 2)

    async def test_wooden_pickaxe_can_approach_visible_stone_across_surface_plants(self):
        stone = (8, 64, 0)

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "stone", "pos": stone}]}
            x, y, z = args["pos"]
            if (x, y, z) == stone:
                return {"name": "stone"}
            return {"name": {63: "grass_block", 64: "wildflowers" if x % 2 else "bush"}.get(y, "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        current = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(current)
        inventory = {"held": {"name": "wooden_pickaxe"}}
        action = await Strategy(api, probe, allow_pickup=False).gather(
            current, inventory, Counter(wooden_pickaxe=1), "@stone",
        )
        self.assertEqual(action.name, "move_to")
        self.assertGreater(action.evidence[0], 0)
        self.assertTrue((await probe.floor_check(current, action.evidence)).safe)

    async def test_searches_farther_for_logs_and_detours_around_surface_wall(self):
        async def observe(name, args):
            if name == "find_blocks":
                self.assertEqual(args["radius"], 64)
                return {"blocks": [{"name": "birch_log", "pos": [8, 64, -48]}]}
            x, y, z = args["pos"]
            if (x, z) in {(1, 0), (0, -1)} and 64 <= y <= 66:
                return {"name": "stone"}
            return {"name": "grass_block" if y == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        current = observer.latest
        probe = Probe(api)
        probe.enter(current)
        action = await Strategy(api, probe, allow_pickup=False).gather(current, {}, Counter(), "@log")
        self.assertEqual((action.name, action.evidence), ("move_to", (-1, 64, 0)))

    async def test_wood_gather_moves_to_a_checked_stand_before_cutting_lower_logs(self):
        log = (2, 62, 0)
        landing = (1, 62, 0)
        blocks = {(0, 63, 0): "oak_leaves", (1, 61, 0): "grass_block"}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "oak_log", "pos": log}]}
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        current = {"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True}
        observer.publish(current)
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, allow_pickup=False, continuous_approach=True)

        action = await strategy.gather(observer.latest, {}, Counter(), "@log")
        self.assertEqual((action.name, action.evidence), ("move_to", landing))
        observer.publish({**current, "pos": (1.5, 62, 0.5)})
        action = await strategy.gather(observer.latest, {}, Counter(), "@log")
        self.assertEqual((action.name, action.evidence), ("dig", log))

    async def test_log_pickup_follows_the_drop_to_a_checked_stand_below_the_cut(self):
        log = (2, 68, 0)

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": [{"item": "oak_logx1", "pos": [1.5, 64.1, 0.5]}]}
            self.assertEqual(name, "get_block")
            return {"name": "grass_block" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        strategy.enter(snap)
        action = strategy.dig_action(log, "oak_log", "oak_log", "采木")
        self.assertEqual((action.verify, action.args["collect"]), ("break_block", False))
        self.assertTrue(await Executor(api, observer, probe, None, strategy).verify(action, {}, {}, snap))
        strategy.record_mined_drop(action, 0)

        candidate, = await strategy.candidates(snap, {}, set(), {})
        self.assertEqual(candidate.objective, "回收刚砍下的原木")
        self.assertEqual((candidate.action.name, candidate.action.evidence), ("move_to", (1, 64, 0)))

    async def test_wood_planning_clears_only_dry_leaves_that_block_a_safe_route(self):
        log, leaf = (2, 65, 0), (1, 65, 0)
        blocks = {(1, 63, 0): "grass_block", leaf: "oak_leaves"}
        drops = []

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "oak_log", "pos": log}]}
            if name == "get_entities":
                return {"entities": drops}
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)

        cut = await strategy.gather(observer.latest, {}, Counter(), "@log", pick_up=False)
        self.assertEqual((cut.name, cut.evidence, cut.args["collect"]), ("dig", leaf, False))
        executor = Executor(api, observer, probe, None, strategy)
        self.assertTrue(await executor.precheck(cut, observer.latest))
        drops.append({"id": 11, "item": "oak_logx1", "pos": [2.5, 64.1, 0.5]})
        clear = await strategy.pickup(observer.latest, "@log")
        self.assertEqual((clear.name, clear.evidence), ("dig", leaf))
        blocks.pop(leaf)
        probe.invalidate()
        move_to_drop = await strategy.pickup(observer.latest, "@log")
        self.assertEqual((move_to_drop.name, move_to_drop.evidence), ("move_to", (1, 64, 0)))
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "原木拾取")
            await journal.initialize()
            executor = Executor(api, observer, probe, journal, strategy)
            ident = await journal.start_action({"action": move_to_drop.serialize()})
            await executor.finish(ident, move_to_drop, "已确认")
            drops[:] = [{**drops[0], "id": 12}]
            next_drop = await strategy.pickup(observer.latest, "@log")
            self.assertEqual((next_drop.evidence, next_drop.drop_entity), (move_to_drop.evidence, 12))
            ident = await journal.start_action({"action": next_drop.serialize()})
            await executor.finish(ident, next_drop, "未确认效果")
            self.assertIsNone(await strategy.pickup(observer.latest, "@log"))
            drops[:] = [{**drops[0], "id": 13}]
            observer.publish(observer.latest.status)
            fresh_drop = await strategy.pickup(observer.latest, "@log")
            self.assertEqual((fresh_drop.evidence, fresh_drop.drop_entity), (move_to_drop.evidence, 13))

        blocks[leaf] = "oak_leaves"
        blocks.pop((1, 63, 0))
        probe.invalidate()
        self.assertIsNone(await strategy.pickup(observer.latest, "@log"))

    async def test_wood_search_descends_from_leaves_before_cutting_more_logs(self):
        lower = (1, 62, 0)
        blocks = {(0, 63, 0): {"name": "oak_leaves", "properties": {"distance": 2}},
                  (1, 61, 0): {"name": "grass_block"}}

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": []}
            self.assertEqual(name, "get_block")
            return blocks.get(tuple(args["pos"]), {"name": "air"})

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        for item in ("@log", "oak_log"):
            action = await strategy.gather(observer.latest, {}, Counter(), item)
            self.assertEqual((action.name, action.evidence), ("move_to", lower))

    async def test_log_pickup_can_detour_around_a_gap_and_aim_inside_the_drop_cell(self):
        drop = (2.78, 64, 0.42)
        supports = {(x, 63, z): "grass_block" for x, z in
                    ((0, 0), (0, 1), (1, 1), (2, 1), (2, 0))}
        leaf = (0, 65, 1)

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": [{"id": 11, "item": "oak_logx1", "pos": drop}]}
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": supports.get(point, "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"dimension": "overworld", "on_ground": True}
        observer.publish({**status, "pos": [0.5, 64, 0.5]})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)

        supports[leaf] = "oak_leaves"
        clear = await strategy.pickup(observer.latest, "oak_log")
        self.assertEqual((clear.name, clear.evidence), ("dig", leaf))
        supports.pop(leaf)
        probe.invalidate()
        detour = await strategy.pickup(observer.latest, "oak_log")
        self.assertEqual((detour.name, detour.evidence, detour.verify), ("move_to", (0, 64, 1), "move"))

        observer.publish({**status, "pos": [2.5, 64, 1.5]})
        final = await strategy.pickup(observer.latest, "oak_log")
        self.assertEqual((final.evidence, final.verify), ((2, 64, 0), "gain"))
        self.assertEqual((final.args["x"], final.args["z"], final.args["range"]), (2.75, 0.42, 0.15))

    async def test_log_pickup_does_not_reverse_between_two_adjacent_stands(self):
        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": "stone" if args["pos"][1] < 94 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (-5.5, 94, 12.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        probe.walked.extend(((-6, 94, 12), (-5, 94, 12)))
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)

        action = await strategy.pickup_route(
            observer.latest, (-5, 94.1, 14), "拾取原木", item="oak_log", wood=True, drop_entity=1)

        self.assertIsNotNone(action)
        self.assertNotEqual(action.evidence, (-6, 94, 12))

    async def test_log_pickup_aligns_in_place_and_uses_inventory_as_evidence(self):
        async def observe(name, args=None):
            if name == "get_entities":
                return {"entities": [{"id": 11, "item": "oak_logx1", "pos": (0.95, 64.1, 0.95)}]}
            if name == "inventory":
                return {"items": [{"name": "oak_log", "count": 1}]}
            self.assertEqual(name, "get_block")
            return {"name": "grass_block" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.15, 64, 0.15), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)

        action = await strategy.gather(snap, {}, Counter(), "@log")
        self.assertEqual((action.evidence, action.verify, action.drop_entity), ((0, 64, 0), "gain", 11))
        self.assertEqual((action.args["x"], action.args["z"], action.args["range"]), (0.75, 0.75, 0.15))
        executor = Executor(api, observer, probe, None, strategy)
        self.assertTrue(await executor.precheck(action, snap))
        self.assertTrue(await executor.verify(action, {"count": 0}, {}, snap))

    async def test_recent_log_pickup_reuses_the_route_search_within_one_observation(self):
        async def observe(name, args):
            if name == "get_entities":
                return {"entities": [{"id": 11, "item": "oak_logx1", "pos": (2.5, 64, 0.5)}]}
            if name == "find_blocks":
                return {"blocks": []}
            return {"name": "grass_block" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True}
        observer.publish(status)
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(observer.latest)
        strategy.mined_drop = ("oak_log", (2, 65, 0), 0, time.monotonic() - 1)

        with patch.object(strategy, "pickup_route", return_value=None) as route:
            await strategy.candidates(observer.latest, {}, set(), {}, goal="oak_log")
            self.assertEqual(route.await_count, 1)
            observer.publish(status)
            await strategy.candidates(observer.latest, {}, set(), {}, goal="oak_log")
            self.assertEqual(route.await_count, 2)

    async def test_autonomous_wood_search_uses_only_short_approach_steps(self):
        logs = [(9, 64, 0)]
        scans = []

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": []}
            if name == "find_blocks":
                scans.append(args["radius"])
                return {"blocks": [{"name": "oak_log", "pos": point} for point in logs]}
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": "oak_log" if point in logs else "grass_block" if point[1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        action = await strategy.gather(snap, {}, Counter(), "@log")
        self.assertEqual(action.name, "move_to")
        self.assertEqual(action.route["reason"], "找到可交互站位")
        self.assertEqual(action.evidence, action.route["goal"])
        self.assertEqual(action.route["waypoints"][-1], action.evidence)

        logs[:] = [(30, 64, 0)]
        probe.invalidate()
        action = await strategy.gather(snap, {}, Counter(), "@log")
        self.assertEqual(action.name, "move_to")
        self.assertGreater(action.evidence[0], 6)
        self.assertEqual(action.route["waypoints"], [(x, 64, 0) for x in range(1, action.evidence[0] + 1)])
        self.assertEqual(action.route["target"], (30, 64, 0))
        self.assertEqual(scans, [12, 12, 128])
        with patch.object(probe, "scout", side_effect=AssertionError("已锁定原木时无需再做广域搜索")):
            refreshed = await strategy.gather(snap, {}, Counter(), "@log")
        self.assertEqual(refreshed.route["target"], (30, 64, 0))

    async def test_wood_search_skips_floating_logs_and_scouts_for_a_digging_stand(self):
        floating = [(x, 70, 0) for x in range(2, 9)]
        reachable = (24, 64, 0)
        logs = {*floating, reachable}

        async def observe(name, args):
            if name == "find_blocks":
                visible = [point for point in logs if math.dist(observer.latest.pos, point) <= args["radius"]]
                return {"blocks": [{"name": "oak_log", "pos": point} for point in visible]}
            if name == "get_entities":
                return {"entities": []}
            point = tuple(args["pos"])
            return {"name": "oak_log" if point in logs else "grass_block" if point[1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True}
        observer.publish(status)
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True, buried_routes=True)
        for _ in range(4):
            action = await strategy.gather(observer.latest, {}, Counter(), "@log")
            if action.name == "dig":
                self.assertEqual(action.evidence, reachable)
                break
            self.assertEqual((action.name, action.route["target"], action.route["kind"]),
                             ("move_to", reachable, "walk"))
            observer.publish({**status, "pos": (action.args["x"], action.args["y"], action.args["z"])})
        else:
            self.fail("未走到可采的原木")

    async def test_lan_wood_scout_uses_checked_dry_segments(self):
        log = (58, 64, 0)
        canopy = set()

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": []}
            if name == "find_blocks":
                blocks = [{"name": "oak_log", "pos": log}] if args["radius"] >= log[0] else []
                return {"blocks": blocks}
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            if point in canopy:
                return {"name": "oak_leaves", "properties": {"distance": 2}}
            return {"name": "oak_log" if point == log else "grass_block" if point[1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True}
        observer.publish(status)
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, buried_routes=True, enclosed_mining=True, continuous_approach=True)
        executor = Executor(api, observer, probe, None, strategy)

        action = await strategy.gather(snap, {}, Counter(), "@log")
        self.assertEqual((action.name, action.route["kind"], action.route["target"]), ("move_to", "walk", log))
        self.assertGreater(action.evidence[0], 6)
        self.assertLess(action.evidence[0], log[0])
        self.assertEqual(action.route["waypoints"][-1], action.evidence)
        self.assertTrue(await executor.precheck(action, snap))
        observer.publish({**status, "in_water": True})
        self.assertTrue(executor.left_planned_movement(action, observer.latest))
        observer.publish(status)
        snap = observer.latest
        canopy.update((x, y, z) for x in range(55, 62) for y in (64, 65) for z in range(-3, 4)
                      if (x, y, z) != log)
        probe.invalidate()
        approach = await strategy.gather(snap, {}, Counter(), "@log")
        self.assertEqual((approach.name, approach.route["kind"], approach.route["target"]),
                         ("move_to", "walk", log))
        self.assertGreater(approach.evidence[0], 6)
        self.assertEqual(approach.route["waypoints"][-1], approach.evidence)
        self.assertTrue(await executor.precheck(approach, snap))

    async def test_remote_wood_crosses_to_the_shore_before_walking_to_the_log(self):
        log = (54, 63, 0)

        async def observe(name, args):
            if name == "find_blocks":
                found = abs(observer.latest.pos[0] - log[0]) <= args["radius"]
                return {"blocks": [{"name": "oak_log", "pos": log}] if found else []}
            if name == "get_entities":
                return {"entities": []}
            point = tuple(args["pos"])
            x, y, _ = point
            if point == log:
                return {"name": "oak_log"}
            if y == 62:
                return {"name": "water" if 1 <= x < 32 else "sand"}
            return {"name": "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"pos": (0.5, 63, 0.5), "dimension": "overworld", "on_ground": True,
                  "move_to_require_full_path": True, "move_to_path_corridor": True}
        observer.publish(status)
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, buried_routes=True, enclosed_mining=True, continuous_approach=True)

        crossing = await strategy.gather(observer.latest, {}, Counter(), "@log")
        self.assertEqual((crossing.name, crossing.verify, crossing.evidence),
                         ("move_to", "surface_move", (32, 63, 0)))
        self.assertEqual(strategy.wood_scout_target, ("oak_log", log))

        observer.publish({**status, "pos": (32.5, 63, 0.5)})
        self.assertIsNone(await strategy.continue_surface_crossing(observer.latest))
        route = await strategy.gather(observer.latest, {}, Counter(), "@log")
        self.assertEqual((route.name, route.route["target"]), ("move_to", log))

        observer.publish({**status, "pos": (32.5, 64, 0.5), "on_ground": False})
        with patch.object(api, "observe", side_effect=AssertionError("应在落地后再查询地形")):
            self.assertEqual(await strategy.candidates(observer.latest, {}, set(), {}, goal="cobblestone"), [])
        self.assertEqual(strategy.blocked_reason, "等待落地后再选路")

    async def test_wood_seventeen_blocks_away_crosses_at_the_first_checked_shore(self):
        for log_x, shore_x in ((17, 7), (10, 6)):
            with self.subTest(log_x=log_x):
                log = (log_x, 63, 0)

                async def observe(name, args):
                    if name == "find_blocks":
                        return {"blocks": [{"name": "oak_log", "pos": log}]} if log_x <= args["radius"] else {}
                    if name == "get_entities":
                        return {"entities": []}
                    x, y, z = args["pos"]
                    if (x, y, z) == log:
                        return {"name": "oak_log"}
                    if y == 62:
                        return {"name": "water" if 1 <= x < shore_x else "sand"}
                    return {"name": "air"}

                api = SimpleNamespace(session=1, observe=observe)
                observer = Observer(api)
                status = {"pos": (0.5, 63, 0.5), "dimension": "overworld", "on_ground": True,
                          "move_to_require_full_path": True, "move_to_path_corridor": True}
                observer.publish(status)
                probe = Probe(api)
                probe.enter(observer.latest)
                strategy = Strategy(api, probe, buried_routes=True, enclosed_mining=True, continuous_approach=True)
                action = await strategy.gather(observer.latest, {}, Counter(), "@log")
                self.assertEqual((action.name, action.verify, action.evidence),
                                 ("move_to", "surface_move", (shore_x, 63, 0)))

    async def test_ore_search_uses_the_remote_approach_radius_and_scan_fallback(self):
        distant, flooded = (31, 64, 0), (4, 64, 0)
        scans = []
        ores = {distant}
        wet = {(4, 64, 1), (4, 64, -1), (5, 64, 0), (3, 64, 0)}

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": []}
            if name == "find_blocks":
                scans.append(args["radius"])
                return {"blocks": [{"name": "iron_ore", "pos": point} for point in ores
                                   if abs(point[0]) <= args["radius"] and "iron_ore" in args["types"]]}
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            block = "iron_ore" if point in ores else "water" if flooded in ores and point in wet else (
                "stone" if point[1] == 63 else "air")
            return {"name": block}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True,
                          "food": 20, "health": 20})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        inventory = {"held": {"name": "stone_pickaxe"}}
        bag = Counter(stone_pickaxe=1, coal=2)
        strategy.mining_wood_checked = True

        with patch.object(strategy, "plan_mining_approach", return_value=None):
            for nearby in (False, True):
                with self.subTest(nearby=nearby):
                    if nearby:
                        ores.add(flooded)
                        probe.invalidate()
                    scans.clear()
                    self.assertIsNone(await strategy.gather(snap, inventory, bag, "raw_iron"))
                    self.assertEqual(scans, [23] if nearby else [23, 128])

    async def test_bulk_wood_crafts_a_local_axe_and_small_collection_keeps_chopping(self):
        table, log = (-1, 64, 0), (1, 64, 0)

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": []}
            if name == "find_blocks":
                return {"blocks": [entry for entry in ({"name": "crafting_table", "pos": table},
                                                       {"name": "oak_log", "pos": log})
                                   if entry["name"] in args["types"]]}
            pos = tuple(args["pos"])
            return {"name": {table: "crafting_table", log: "oak_log"}.get(
                pos, "grass_block" if pos[1] == 63 else "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        bag = Counter(cobblestone=3, stick=2)

        bulk = await strategy.gather(snap, {}, bag, "@log", remaining=32)
        self.assertEqual((bulk.name, bulk.item, bulk.evidence), ("craft", "stone_axe", table))
        single = await strategy.gather(snap, {}, bag, "@log", remaining=1)
        self.assertEqual((single.name, single.evidence), ("dig", log))
        bag["stone_axe"] = 1
        next_log = await strategy.gather(snap, {}, bag, "@log", remaining=32)
        self.assertEqual((next_log.name, next_log.evidence), ("dig", log))

    async def test_high_log_in_eye_reach_does_not_trigger_implicit_api_pathfinding(self):
        log = (0, 68, 0)

        async def observe(name, args):
            self.assertNotEqual(name, "get_block")
            return {"blocks": []}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        action = strategy.dig_action(log, "oak_log", "oak_log", "采木")
        self.assertFalse(await Executor(api, observer, probe, None, strategy).precheck(action, observer.latest))

    async def test_wood_search_prioritizes_safe_climb_out_of_mine(self):
        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "birch_log", "pos": [8, 70, 0]}]}
            point = tuple(args["pos"])
            return {"name": "stone" if point in {(0, 63, 0), (1, 62, 0), (-1, 64, 0)} else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        current = observer.latest
        probe = Probe(api)
        probe.enter(current)
        action = await Strategy(api, probe, allow_pickup=False).gather(current, {}, Counter(), "@log")
        self.assertEqual((action.name, action.evidence), ("move_to", (-1, 65, 0)))

    async def test_exposes_shallow_stone_without_breaking_own_support(self):
        stone, soil = (1, 62, 0), (1, 63, 0)
        blocks = {stone: "stone", soil: "grass_block", (0, 63, 0): "grass_block"}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True, "health": 20})
        current = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(current)
        await probe.block(current, stone)
        inventory = {"held": {"name": "wooden_pickaxe"}}
        bag = Counter(wooden_pickaxe=1, oak_log=16)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        action = await strategy.gather(current, inventory, bag, "@stone")
        self.assertEqual((action.name, action.evidence, action.block), ("dig", soil, "grass_block"))
        blocks[soil] = "air"
        probe.invalidate(soil)
        action = await strategy.gather(current, inventory, bag, "@stone")
        self.assertEqual((action.name, action.evidence, action.item), ("dig", stone, "@stone"))

    async def test_resource_approach_uses_continuous_control_on_verified_flat_ground(self):
        async def observe(name, args):
            return {"name": "grass_block" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True, "food": 20})
        current = observer.latest
        probe = Probe(api)
        probe.enter(current)
        strategy = Strategy(api, probe, continuous_approach=True)
        action = await strategy.move_toward(current, (8, 64, 0), "走近资源")
        self.assertEqual((action.name, action.verify, action.evidence), ("control", "sprint", (6, 64, 0)))
        self.assertEqual(action.route["waypoints"][-1], action.evidence)
        self.assertFalse(action.args["wait"])

    async def test_continuous_approach_paths_to_the_furthest_checked_stand_without_control(self):
        async def observe(name, args):
            x, y, _ = args["pos"]
            return {"name": ("water" if x == 5 else "stone") if y == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, continuous_approach=True)
        for x in range(1, 8):
            probe.defer("control", (x, 64, 0))

        action = await strategy.move_toward(snap, (8, 64, 0), "走近资源")
        self.assertEqual((action.name, action.evidence, action.args["timeout"]), ("move_to", (4, 64, 0), 5000))
        self.assertIs(action.args["allow_partial"], False)

        probe.defer("move_to", (4, 64, 0))
        action = await strategy.move_toward(snap, (8, 64, 0), "走近资源")
        self.assertEqual((action.name, action.evidence), ("move_to", (3, 64, 0)))

        action = await strategy.move_toward(snap, (8, 64, 0), "走近资源", avoid=((3, 64, 0),))
        self.assertEqual((action.name, action.evidence), ("move_to", (2, 64, 0)))

    async def test_prepares_wood_on_the_surface_before_digging_a_mine(self):
        log = (1, 64, 0)
        overhead = {(0, 67, 0): "stone"}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "oak_log", "pos": log}]}
            return {"name": overhead.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True, "food": 20, "health": 20})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        bag = Counter({"stone_pickaxe": 1, "oak_log": 2})
        action = await strategy.tunnel(snap, {}, bag, "raw_iron")
        self.assertEqual((action.name, action.evidence, action.item), ("dig", log, "oak_log"))
        self.assertIn("下矿前备木料", action.summary)
        bag["oak_log"] = 15
        bag["oak_planks"] = 4
        self.assertEqual((await strategy.prepare_mining_wood(snap, {}, bag)).item, "oak_log")
        bag["oak_log"] = 16
        self.assertIsNone(await strategy.prepare_mining_wood(snap, {}, bag))
        self.assertTrue(strategy.mining_wood_checked)
        strategy.mining_wood_checked = False
        with patch.object(strategy, "gather", return_value=None):
            self.assertIsNone(await strategy.prepare_mining_wood(snap, {}, Counter(oak_log=1)))
        self.assertTrue(strategy.mining_wood_checked)
        strategy.mining_wood_checked = False
        overhead[(0, 66, 0)] = "stone"
        probe.invalidate((0, 66, 0))
        self.assertIsNone(await strategy.prepare_mining_wood(snap, {}, Counter(oak_log=1)))

    async def test_enclosed_mining_keeps_the_wall_next_to_an_open_cave(self):
        air = {(0, 55, 0), (0, 56, 0), (1, 54, 1)}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": "air" if tuple(args["pos"]) in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 55, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True}, hostiles=())
        probe = Probe(api)
        probe.enter(snap)
        self.assertFalse(await probe.enclosed_mining_step(snap, (1, 54, 0)))
        strategy = Strategy(api, probe, enclosed_mining=True)
        action = await strategy.descend(snap, {"held": {"name": "stone_pickaxe"}}, Counter(stone_pickaxe=1))
        self.assertEqual((action.name, action.evidence), ("dig", (-1, 56, 0)))

    async def test_surface_entrance_needs_dry_solid_bottom_walls_in_daylight_and_at_night(self):
        blocks = {(1, 69, 0): "stone", (2, 70, 0): "stone", (2, 69, 0): "stone",
                  (1, 70, 1): "stone", (1, 69, 1): "stone",
                   (1, 70, -1): "stone", (1, 69, -1): "stone",
                   (0, 75, 0): "stone", (0, 77, 0): "stone"}

        async def observe(name, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 71, 0.5), scope=(1, "mock", "overworld", None),
                               status={"is_day": True, "on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        target = (1, 70, 0)
        self.assertTrue(await probe.surface_mining_step(snap, target))
        snap.status["is_day"] = False
        self.assertTrue(await probe.surface_mining_step(snap, target))
        blocks[(0, 73, 0)] = "stone"
        probe.invalidate((0, 73, 0))
        self.assertFalse(await probe.surface_mining_step(snap, target))
        blocks.pop((0, 73, 0))
        blocks[(1, 70, -1)] = "cave_air"
        probe.invalidate()
        self.assertFalse(await probe.surface_mining_step(snap, target))

    async def test_surface_stair_clears_snow_from_entrance_and_rejects_powder_snow(self):
        home, landing, entrance = (433, 81, -775), (433, 80, -774), (433, 82, -774)
        blocks = dict.fromkeys(
            ((x, y, z) for x, z in ((432, -774), (434, -774), (433, -773)) for y in (79, 80)),
            "dirt",
        )
        blocks.update({(433, 80, -775): "grass_block", (433, 79, -774): "dirt", entrance: "powder_snow"})

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, allow_pickup=False)
        inventory = {"held": {"name": "wooden_pickaxe"}}
        bag = Counter(wooden_pickaxe=1, oak_log=16)
        self.assertIsNone(await strategy.gather(snap, inventory, bag, "@stone"))

        blocks[entrance] = "snow"
        probe.invalidate(entrance)
        cut = await strategy.gather(snap, inventory, bag, "@stone")
        self.assertEqual((cut.name, cut.evidence, cut.block), ("dig", entrance, "snow"))
        self.assertTrue(await Executor(api, observer, probe, None, strategy).precheck(cut, snap))
        blocks.pop(entrance)
        probe.invalidate(entrance)
        walk = await strategy.gather(snap, inventory, bag, "@stone")
        self.assertEqual((walk.name, walk.evidence), ("move_to", landing))
        floor = (433, 79, -774)
        blocks[floor] = "snow"
        probe.invalidate(floor)
        self.assertIsNone(await strategy.gather(snap, inventory, bag, "@stone"))

    async def test_covered_stone_stair_finishes_passage_before_entering(self):
        home, landing = (0, 64, 0), (1, 63, 0)
        gap, snow = (1, 64, 1), (1, 65, 0)
        step = MiningPassage(home, landing)
        _, floor, sides, roofs, cap = step.layout()
        blocks = dict.fromkeys((floor, *sides, *roofs, *cap, (0, 63, 0), (0, 66, 0), landing), "stone")
        blocks.pop(gap)
        blocks[snow] = "snow"
        next_step = MiningPassage(landing, (2, 62, 0))
        _, floor, sides, roofs, cap = next_step.layout()
        next_gap = (2, 62, 1)
        blocks.update(dict.fromkeys((floor, *sides, *roofs, *cap), "stone"))
        blocks.pop(next_gap)

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, allow_pickup=False)
        strategy.stone_step = (-1, 65, 0), home
        executor = Executor(api, observer, probe, None, strategy)
        inventory = {"held": {"name": "wooden_pickaxe"}}
        bag = Counter(wooden_pickaxe=1, oak_log=16, cobblestone=1)

        for name, point, item in (("place", gap, "cobblestone"), ("dig", snow, ""), ("dig", landing, "@stone")):
            action = await strategy.gather(snap, inventory, bag, "@stone")
            self.assertEqual((action.name, action.evidence, action.item), (name, point, item))
            self.assertTrue(await executor.precheck(action, snap))
            if name == "place":
                blocks[point] = item
                bag[item] -= 1
            else:
                blocks.pop(point)
            probe.invalidate(point)
            strategy.record_passage_action(action, snap.pos)

        action = await strategy.gather(snap, inventory, bag, "@stone")
        self.assertEqual((action.name, action.evidence), ("move_to", landing))
        self.assertTrue(await executor.precheck(action, snap))
        strategy.record_passage_action(action, snap.pos)
        observer.publish({**snap.status, "pos": stand_position(landing)})
        self.assertTrue(await probe.surface_step_open(observer.latest))
        bag["cobblestone"] += 1
        action = await strategy.gather(observer.latest, inventory, bag, "@stone")
        self.assertEqual((action.name, action.evidence), ("place", next_gap))

    async def test_level_mining_detour_keeps_heading_until_it_can_descend_or_is_blocked(self):
        supports = {(0, 63, 0), (1, 63, 0), (2, 63, 0), (1, 63, 1),
                    (1, 66, 0), (2, 66, 0), (1, 66, 1),
                    (0, 64, 1), (0, 65, 1), (2, 64, 1), (2, 65, 1), (1, 64, 2), (1, 65, 2)}

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": []}
            self.assertEqual(name, "get_block")
            return {"name": "stone" if tuple(args["pos"]) in supports else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        snap = SimpleNamespace(
            scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
            status={"on_ground": True, "is_day": False}, hostiles=(),
        )
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        action = await strategy.descend(snap, {}, Counter())
        self.assertEqual(action.evidence, (1, 64, 0))
        snap.pos = (1.5, 64, 0.5)
        action = await strategy.descend(snap, {}, Counter(), toward=(1, 60, 5))
        self.assertEqual(action.evidence, (1, 64, 1))
        _, floor, sides, roofs, cap = MiningPassage((1, 64, 0), (1, 63, -1)).layout()
        supports.update((floor, *sides, *roofs, *cap))
        probe.invalidate()
        action = await strategy.descend(snap, {}, Counter())
        self.assertEqual(action.evidence, (1, 63, -1))
        supports.difference_update({(1, 62, -1), (2, 63, 0)})
        probe.invalidate()
        action = await strategy.descend(snap, {}, Counter())
        self.assertEqual(action.evidence, (1, 64, 1))

    async def test_blocked_targeted_descent_does_not_reenter_the_old_detour(self):
        home, recent = (0, 64, 0), (1, 64, 0)
        blocks = {(0, 63, 0): "stone", (1, 63, 0): "stone", (-1, 63, 0): "stone",
                  (-1, 66, 0): "stone"}

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": []}
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        probe.walked.extend((recent, home))
        strategy = Strategy(api, probe, enclosed_mining=True, buried_routes=True)
        strategy.detour_heading = (64, -1, 0)
        target = (5, 60, 0)

        action = await strategy.descend(snap, {}, Counter(), item="diamond", toward=target)
        self.assertIsNone(action)
        self.assertIn("搭路材料", strategy.blocked_reason)

    async def test_liquid_passage_seals_two_slices_before_opening_or_walking(self):
        for liquid in ("water", "lava"):
            with self.subTest(liquid=liquid):
                await self.check_liquid_passage(liquid)

    async def check_liquid_passage(self, liquid):
        blocks = {(0, 63, 0): "stone"}
        home = (0, 64, 0)

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": blocks.get(point, liquid if point[0] > 0 else "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        probe = Probe(api)
        strategy = Strategy(api, probe, enclosed_mining=True)
        executor = Executor(api, observer, probe, None, strategy)
        bag = Counter(cobblestone=32, stone_pickaxe=1)
        inventory = {"held": {"name": "stone_pickaxe"}}
        toward = (5, 64, 0)
        for x in (1, 2):
            observer.publish({"pos": list(stand_position(home)), "dimension": "overworld", "on_ground": True})
            snap = observer.latest
            probe.enter(snap)
            expected = {(x, 63, 0), (x, 66, 0), *((x, y, z) for y in (64, 65) for z in (-1, 1)),
                        (x + 1, 64, 0), (x + 1, 65, 0)}
            for _ in range(16):
                if strategy.mining_passage and strategy.mining_passage.origin == home:
                    action = await strategy.continue_mining_passage(snap, inventory, bag)
                else:
                    action = await strategy.build_mining_passage(snap, inventory, bag, toward)
                self.assertIsNotNone(action)
                point = action.evidence
                self.assertTrue(await executor.precheck(action, snap))
                if action.name == "place":
                    self.assertTrue(await probe.placement_anchor(snap, point))
                    self.assertFalse(await executor.verify(action, {}, {}, snap))
                    blocks[point] = action.item
                    bag[action.item] -= 1
                    probe.invalidate(point)
                    self.assertTrue(await executor.verify(action, {}, {}, snap))
                else:
                    self.assertTrue(all(blocks.get(p) == "cobblestone" for p in expected))
                    front = (x + 1, 65, 0)
                    blocks[front] = liquid
                    self.assertFalse(await executor.precheck(action, snap))
                    blocks[front] = "cobblestone"
                    probe.invalidate(front)
                    if action.name == "move_to":
                        self.assertEqual(point, (x, 64, 0))
                        self.assertEqual([blocks[x, y, 0] for y in (64, 65)], ["air", "air"])
                        home = point
                        break
                    self.assertEqual(action.name, "dig")
                    self.assertEqual(blocks[point], "cobblestone")
                    blocks[point] = "air"
                    probe.invalidate(point)
            else:
                self.fail("The passage did not open after completing the shell")

    async def test_seals_water_or_lava_next_to_an_exposed_ore(self):
        home, ore, seal = (0, 64, 0), (1, 64, 0), (2, 64, 0)
        blocks = {(0, 63, 0): "stone", ore: "iron_ore"}

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        executor = Executor(api, observer, probe, None, strategy)
        for liquid in ("water", "lava"):
            with self.subTest(liquid=liquid):
                blocks[seal] = liquid
                probe.invalidate(seal)
                action = await strategy.seal_ore_liquid(snap, Counter(cobblestone=1), ore)
                self.assertEqual((action.name, action.evidence, action.verify), ("place", seal, "mining_seal"))
                self.assertTrue(await executor.precheck(action, snap))
                blocks[seal] = "stone"
                self.assertFalse(await executor.precheck(action, snap))

    async def test_passage_descends_into_open_void_using_a_temporary_anchor(self):
        blocks = {(0, 63, 0): "stone"}

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        executor = Executor(api, observer, probe, None, strategy)
        bag = Counter(cobblestone=16, stone_pickaxe=1)
        inventory = {"held": {"name": "stone_pickaxe"}}
        target = (4, 60, 0)
        brace, floor = (1, 63, 0), (1, 62, 0)

        action = await strategy.descend(snap, inventory, bag, toward=target)
        self.assertEqual((action.name, action.evidence), ("place", brace))
        self.assertFalse(await probe.placement_anchor(snap, floor))
        cap = {(2, y, 0) for y in (63, 64, 65)}
        outside = move((0, 64, -2), "leave the construction")
        blocks[0, 63, -2] = "stone"
        probe.invalidate((0, 63, -2))
        self.assertTrue((await probe.floor_check(snap, outside.evidence)).safe)
        self.assertFalse(await executor.precheck(outside, snap))
        for _ in range(20):
            self.assertTrue(await executor.precheck(action, snap))
            point = action.evidence
            if action.name == "move_to":
                self.assertEqual(point, brace)
                self.assertEqual(blocks.get(floor), "cobblestone")
                self.assertNotIn(brace, blocks)
                self.assertEqual(blocks.get((1, 66, 0)), "cobblestone")
                break
            if action.name == "place":
                self.assertTrue(await probe.placement_anchor(snap, point))
                blocks[point] = action.item
                bag[action.item] -= 1
            else:
                self.assertEqual(action.name, "dig")
                self.assertTrue(strategy.mining_passage.contains_body(point))
                self.assertEqual(blocks.get(floor), "cobblestone")
                self.assertEqual(blocks.get((1, 63, 1)), "cobblestone")
                self.assertTrue(all(blocks.get(p) == "cobblestone" for p in cap))
                blocks.pop(point)
            probe.invalidate()
            action = await strategy.descend(snap, inventory, bag, toward=target)
            self.assertIsNotNone(action)
        else:
            self.fail("The Bot did not step down into the constructed passage")

    async def test_new_mining_slice_shares_a_wall_with_the_existing_open_passage(self):
        home, landing, older = (0, 64, 0), (1, 64, 0), (1, 64, -1)
        air = {home, landing, older, *((x, y + 1, z) for x, y, z in (home, landing, older))}

        async def observe(_, args):
            return {"name": "air" if tuple(args["pos"]) in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": list(stand_position(home)), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.record_passage_action(move(older, "进入矿道", purpose="passage_entry"), stand_position((2, 64, -1)))
        work = await strategy.passage_work(snap, MiningPassage(home, landing))
        self.assertEqual(work[1:3], ("move_to", landing))
        strategy.mining_passage = MiningPassage(home, landing)
        strategy.record_passage_action(move(landing, "进入矿道", purpose="passage_entry"), stand_position(home))
        self.assertIsNone(strategy.mining_passage)
        self.assertTrue(strategy.passage_walk_allowed(landing, home))
        self.assertIn(older, strategy.passage_air)

    async def test_nether_passage_reuses_solid_walls_and_clears_obstructions(self):
        home, landing, roots = (0, 64, 0), (1, 63, 0), (1, 64, -1)
        headspace = (1, 64, 0)
        blocks = {
            home: "air", (0, 65, 0): "air", headspace: "soul_sand", (1, 65, 0): "air",
            (1, 63, 1): "warped_wart_block", (1, 64, 1): "nether_wart_block",
            (1, 62, 0): "shroomlight", landing: "warped_nylium", roots: "warped_roots",
        }

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "netherrack")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "nether", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        step = MiningPassage(home, landing)
        bag = Counter(cobblestone=1, diamond_pickaxe=1)

        for expected, point, updated in (("dig", roots, "air"), ("place", roots, "cobblestone"),
                                         ("dig", headspace, "air"), ("dig", landing, "air"),
                                         ("move_to", landing, "air")):
            action = await strategy.continue_mining_passage(snap, {}, bag, step=step)
            self.assertIsNotNone(action)
            self.assertEqual((action.name, action.evidence), (expected, point))
            strategy.record_passage_action(action, snap.pos)
            if action.name == "place":
                bag[action.item] -= 1
            blocks[point] = updated
            probe.invalidate(point)

    async def test_walk_reaches_soul_sand_and_continues_from_the_same_stand(self):
        start, sand, next_stand = (0, 64, 0), (1, 64, 0), (2, 64, 0)
        floors = {(0, 63, 0): "netherrack", (1, 63, 0): "soul_sand", (2, 63, 0): "netherrack"}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": floors.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"dimension": "nether", "on_ground": True, "ready": True, "alive": True}
        observer.publish({**status, "pos": stand_position(start)})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        executor = Executor(api, observer, probe, None, strategy)

        action = await strategy.resource_route(snap, None, {sand}, "走过灵魂沙")
        self.assertIsNotNone(action)
        self.assertEqual((action.name, action.evidence), ("move_to", sand))
        self.assertTrue(await executor.precheck(action, snap))
        landing_status = {**status, "pos": (1.5, 63.9, 0.5)}
        observer.publish({**landing_status, "on_ground": False})
        self.assertFalse(executor.left_planned_movement(action, observer.latest))
        self.assertFalse(await executor.verify(action, {"pos": snap.pos}, {}, snap, observer.latest.at))

        observer.publish(await observer.check_low_floor(landing_status))
        landed = observer.latest
        self.assertEqual(landed.pos, (1.5, 63.9, 0.5))
        self.assertFalse(executor.left_planned_movement(action, landed))
        self.assertTrue(await executor.verify(action, {"pos": snap.pos}, {}, snap, landed.at))

        onward = await strategy.resource_route(landed, None, {next_stand}, "继续走向下一个站位")
        self.assertIsNotNone(onward)
        self.assertEqual((onward.route["origin"], onward.evidence), (sand, next_stand))
        self.assertTrue(await executor.precheck(onward, landed))

    async def test_confirmed_excavation_is_protected_before_entry_and_after_resume(self):
        home, landing, opening = (0, 64, 0), (1, 64, 0), (1, 64, 1)
        air = {home, (0, 65, 0), opening}
        flooded = set()

        async def observe(_, args):
            point = tuple(args["pos"])
            return {"name": "water" if point in flooded else "air" if point in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(snap)
        step = MiningPassage(home, landing)
        action = await strategy.continue_mining_passage(snap, {}, Counter(cobblestone=1), step=step)
        self.assertEqual((action.name, action.evidence), ("place", opening))

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "game.sqlite3", "mining")
            await journal.initialize()
            executor = Executor(api, observer, probe, journal, strategy)
            dig = Action("dig", {"pos": list(opening)}, "开凿矿道", "dig", block="stone",
                         evidence=opening, purpose="passage_clearance")
            entry = {"action": dig.serialize(), "before": {"pos": snap.pos, "dimension": "overworld", "count": 0}}
            ident = await journal.start_action(entry)
            executor.pending[ident] = entry
            await executor.finish(ident, dig, "已确认")

            self.assertFalse(await executor.precheck(action, snap))
            self.assertIsNone(await strategy.passage_work(snap, step))
            flooded.add(opening)
            probe.invalidate(opening)
            self.assertFalse(await strategy.mining_seal_allowed(snap, opening))

            restored_probe = Probe(api)
            restored_probe.enter(snap)
            restored = Strategy(api, restored_probe, enclosed_mining=True)
            await Executor(api, observer, restored_probe, journal, restored).restore_confirmed_state(snap)
            self.assertIsNone(await restored.passage_work(snap, step))
            self.assertFalse(await restored.mining_seal_allowed(snap, opening))

    async def test_earlier_walk_is_protected_after_recent_walks_roll_over(self):
        home, landing, old_stand = (0, 64, 0), (1, 64, 0), (1, 64, 1)
        air = {home, (0, 65, 0), old_stand, (1, 65, 1)}

        async def observe(_, args):
            return {"name": "air" if tuple(args["pos"]) in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"dimension": "overworld", "on_ground": True}
        observer.publish({**status, "pos": stand_position(home)})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(observer.latest)
        step = MiningPassage(home, landing)

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "game.sqlite3", "mining")
            await journal.initialize()
            for point in (old_stand, *((x, 64, 2) for x in range(2, 28)), home):
                observer.publish({**status, "pos": stand_position(point)})
                probe.remember_stand(observer.latest)
                entry = {"action": move(point, "沿已核对路点移动").serialize(),
                         "before": {"dimension": "overworld"}}
                ident = await journal.start_action(entry)
                await journal.finish_action(ident, {"状态": "已确认"})
            snap = observer.latest
            self.assertNotIn(old_stand, probe.walked)
            self.assertIsNone(await strategy.passage_work(snap, step))

            restored_probe = Probe(api)
            restored_probe.enter(snap)
            restored = Strategy(api, restored_probe, enclosed_mining=True)
            await Executor(api, observer, restored_probe, journal, restored).restore_confirmed_state(snap)
            self.assertNotIn(old_stand, restored_probe.walked)
            self.assertIsNone(await restored.passage_work(snap, step))

    async def test_blocked_vein_yields_to_an_available_smelting_action(self):
        ore = (2, 64, 0)
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld",
                          "on_ground": True, "health": 20, "food": 20})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(snap)
        strategy.vein_item = "raw_iron"
        strategy.vein_frontier.add(ore)
        inventory = {"items": [{"name": "raw_iron", "count": 1}]}
        smelt = Action("window/view", {}, "查看熔炉", "window")

        with (patch.object(strategy, "finish_vein", return_value=None),
              patch.object(strategy, "smelt", return_value=smelt)):
            candidate, = await strategy.candidates(snap, inventory, set(), {}, goal="iron_ingot")

        self.assertEqual(candidate.action, smelt)
        self.assertFalse(strategy.vein_frontier)
        self.assertFalse(probe.deferred("mining_target", ore))

    async def test_mining_checks_another_known_stand_then_exits_when_no_action_remains(self):
        world = DemoWorld()
        world.blocks.clear()
        world.bag["stone_pickaxe"] = 1
        world.held = "stone_pickaxe"
        home, other = (0, 64, 0), (1, 64, 0)

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "game.sqlite3", "mining",
                              live_log=lambda *_: None)
            await journal.initialize()
            start, finish = await journal.open_run(time.time(), 30, {})
            historical_walk = move(other, LEGACY_PASSAGE_SUMMARY)
            ident = await journal.start_action({
                "action": historical_walk.serialize(),
                "before": {"dimension": "overworld", "pos": stand_position(home)},
            })
            await journal.finish_action(ident, {"状态": "已确认"})
            async with GameClient("http://demo/api/v1", "demo", "demo",
                                  transport=httpx.MockTransport(world)) as api:
                runtime = Runtime(api, Observer(api, interval=0.025), Probe(api), journal,
                                  goal="raw_iron", logger=None)
                outcome = await asyncio.wait_for(runtime.run(start, finish), 6)
            events = await journal.export()

        movements = [args for name, args in world.calls if name == "move_to"]
        self.assertEqual([(m["x"], m["y"], m["z"]) for m in movements], [stand_position(other)])
        self.assertTrue(outcome.startswith("采矿停止"))
        self.assertEqual([event["数据"]["原因"] for event in events if event["类型"] == "结束"], [outcome])
        self.assertNotIn("当前位置没有可封闭的新矿道",
                         [event["数据"]["原因"] for event in events if event["类型"] == "等待"])

    async def test_full_score_run_explores_after_a_local_stone_route_is_blocked(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        strategy = Strategy(api, probe)
        target = (2, 64, 0)
        walking = move(target, "换一个方向寻找石料")

        async def blocked_need(_snap, _inventory, _bag, item, _quantity, *_args, **_kwargs):
            if item == "@stone":
                strategy.mining_route_blocked = True
                strategy.blocked_reason = "附近没有通过检查的下行台阶或可就地开采的石料"
            return None

        with (patch.object(strategy, "need", side_effect=blocked_need),
              patch.object(strategy, "change_mining_stand", return_value=None),
              patch.object(probe, "explore", return_value=target),
              patch.object(strategy, "explore_action", return_value=walking)):
            candidates = await strategy.candidates(
                snap, {}, set(), {"minecraft:story/mine_stone": 5})
            score_route_blocked = strategy.mining_route_blocked
            bounded = await strategy.candidates(
                snap, {}, set(), {"minecraft:story/mine_stone": 5},
                goal="@stone")

        self.assertEqual([(candidate.objective, candidate.action) for candidate in candidates],
                         [("探路", walking)])
        self.assertFalse(score_route_blocked)
        self.assertTrue(strategy.mining_route_blocked)
        self.assertEqual(bounded, [])

    async def test_ore_planner_opens_a_new_slice_without_returning_to_old_passages(self):
        home, old_room, target = (0, 64, 0), (-1, 64, 0), (-3, 64, 0)
        air = {home, old_room, (0, 65, 0), (-1, 65, 0)}
        distant = (6, 65, 0)

        async def observe(_, args):
            point = tuple(args["pos"])
            return {"name": "iron_ore" if point in {target, distant} else "air" if point in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": list(stand_position(home)), "dimension": "overworld",
                          "on_ground": True, "food": 20, "health": 20})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.record_passage_action(move(old_room, "进入矿道", purpose="passage_entry"), stand_position(home))
        self.assertTrue(strategy.passage_walk_allowed(home, old_room))
        inventory = {"held": {"name": "stone_pickaxe"}}
        bag = Counter(stone_pickaxe=1)
        self.assertIsNone(await strategy.plan_mining_approach(snap, {}, Counter(), (target,)))
        action = await strategy.plan_mining_approach(snap, inventory, bag, (distant,))
        self.assertEqual((action.name, action.route["kind"], action.route["target"]), ("dig", "passage", distant))
        self.assertNotEqual(action.route["landing"], old_room)
        self.assertNotEqual(action.route["reason"], "找到可交互站位")

    async def test_passage_precheck_protects_the_floor_under_a_confirmed_return_route(self):
        home, upper, lower = (0, 64, 0), (1, 64, 0), (1, 63, 0)
        air = {home, upper, (0, 65, 0), (1, 65, 0)}

        async def observe(_, args):
            return {"name": "air" if tuple(args["pos"]) in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": list(stand_position(home)), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.record_passage_action(move(upper, "进入矿道", purpose="passage_entry"), stand_position(home))
        cut = Action("dig", {"pos": list(lower)}, "开凿矿道", "dig", block="stone", evidence=lower)
        self.assertFalse(await Executor(api, observer, probe, None, strategy).precheck(cut, snap))

    async def test_abandoned_vein_stays_dropped_on_resume_without_losing_other_minerals(self):
        entry, home = (0, 64, 0), (1, 64, 0)
        iron, lapis, new_lapis = (1, 64, 1), (1, 64, -1), (4, 64, 0)
        blocks = {iron: "iron_ore", lapis: "lapis_ore"}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"server": "mock", "dimension": "overworld", "on_ground": True, "health": 20, "food": 20,
                  "pos": stand_position(home)}
        observer.publish(status)
        inventory = {"items": [{"name": "stone_pickaxe", "count": 1}]}

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "runtime.sqlite3", "abandoned-vein")
            await journal.initialize()

            async def record(action, origin, **result):
                ident = await journal.start_action({"action": action.serialize(), "before": {
                    "pos": stand_position(origin), "server": "mock", "dimension": "overworld", "count": 0,
                }})
                await journal.finish_action(ident, {"状态": "已确认", **result})

            async def start():
                api.session += 1
                observer.publish(status)
                probe = Probe(api)
                probe.enter(observer.latest)
                runtime = Runtime(api, observer, probe, journal, logger=None)
                await runtime.executor.restore_confirmed_state(observer.latest)
                return runtime.strategy

            await record(move(home, "进入矿道", purpose="passage_entry"), entry)
            old_dig = Action("dig", {}, "采铁", "break_block", "raw_iron", block="iron_ore", evidence=entry)
            await record(old_dig, entry, 矿脉={"item": "raw_iron", "points": [iron], "pending": {"lapis_lazuli": [lapis]}})
            strategy = await start()

            lapis_dig = Action("dig", {}, "采青金石", "break_block", "lapis_lazuli", block="lapis_ore", evidence=lapis)

            async def finish_vein(*_):
                return lapis_dig if strategy.vein_item == "lapis_lazuli" else None

            with patch.object(strategy, "finish_vein", side_effect=finish_vein):
                candidate, = await strategy.candidates(observer.latest, inventory, set(), {}, allow_supplies=False)
            self.assertEqual(candidate.action, lapis_dig)

            resumed = await start()
            self.assertFalse(resumed.vein_frontier)
            self.assertEqual(resumed.pending_veins, {"lapis_lazuli": {lapis}})
            self.assertIn(iron, resumed.passage_ore_sites[home])
            await resumed.queue_passage_ores(observer.latest, Counter())
            self.assertEqual(resumed.vein_item, "lapis_lazuli")
            self.assertEqual(resumed.vein_frontier, {lapis})
            self.assertFalse(resumed.pending_veins)

            with patch.object(resumed, "finish_vein", return_value=None):
                self.assertFalse(await resumed.candidates(observer.latest, inventory, set(), {}, allow_supplies=False))
            empty = await start()
            await empty.queue_passage_ores(observer.latest, Counter())
            self.assertFalse(empty.has_vein_work(observer.latest))

            await record(lapis_dig, home, 矿脉={"item": "lapis_lazuli", "points": [new_lapis]})
            newer = await start()
            self.assertEqual(newer.vein_item, "lapis_lazuli")
            self.assertEqual(newer.vein_frontier, {new_lapis})

    async def test_restored_miner_protects_built_walls_after_a_legacy_pickup(self):
        back, home, mined = (-1, 64, 0), (0, 64, 0), (1, 64, 0)
        wall, opening = (1, 64, 1), (1, 64, -1)
        air = {back, home, mined, opening, (1, 65, 0), (1, 65, -1), (1, 64, -2)}

        async def observe(_, args):
            point = tuple(args["pos"])
            return {"name": "cobblestone" if point == wall else "air" if point in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(mined), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "runtime.sqlite3", "legacy-wall")
            await journal.initialize()
            actions = (
                (back, move(home, "进入矿道", purpose="passage_entry"), {"mine_walk": True}),
                (home, Action("place", {}, "侧壁", "mining_passage", "cobblestone", evidence=wall), {}),
                (home, strategy.dig_action(mined, "redstone_ore", "redstone", "采矿", purpose="vein_collection"), {}),
                (home, replace(move(mined, "拾取矿物"), verify="gain", item="redstone",
                               route={"origin": home, "waypoints": [mined]}), {"mine_walk": True}),
            )
            for origin, action, result in actions:
                ident = await journal.start_action({"action": action.serialize(), "before": {
                    "pos": stand_position(origin), "count": 0, "dimension": "overworld"}})
                await journal.finish_action(ident, {"状态": "已确认", **result})
            executor = Executor(api, observer, probe, journal, strategy)
            await executor.restore_confirmed_state(snap)
            self.assertIn(mined, strategy.mine_exit.links)
            self.assertIn(mined, strategy.passage_rooms)
            self.assertIn(wall, strategy.passage_shell)
            self.assertIn(wall, strategy.passage_built)
            cut = strategy.dig_action(wall, "cobblestone", "cobblestone", "采石")
            self.assertFalse(await executor.precheck(cut, snap))
            self.assertIsNone(await strategy.pickup_route(snap, stand_position(opening), "拾取", item="cobblestone"))

    async def test_finishes_the_vein_across_a_dry_return_opening_and_replaces_each_floor(self):
        entrance, first, second, home = (-79, 111, 56), (-79, 111, 57), (-80, 111, 57), (-80, 110, 58)
        path = (entrance, first, second, home)
        side = (-79, 110, 58)
        floors = {(-79, 110, 57), (-80, 110, 57)}
        world = DemoWorld()
        world.blocks = {(x, y, z): "stone" for x in range(-83, -75) for y in range(108, 115)
                        for z in range(54, 62)}
        for x, y, z in (*path, side):
            world.blocks[(x, y, z)] = world.blocks[(x, y + 1, z)] = "air"
        world.blocks[(-80, 112, 58)] = "air"
        world.blocks.update(dict.fromkeys({side, *floors}, "iron_ore"))
        world.pos = list(stand_position(home))
        world.bag.update(raw_iron=3, stone_pickaxe=1, cobblestone=2)
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "runtime.sqlite3", "floor-replacement")
            await journal.initialize()
            for origin, landing in zip(path, path[1:]):
                move_entry = {"action": move(landing, "下矿").serialize(),
                              "before": {"pos": stand_position(origin), "dimension": "overworld"}}
                if origin == entrance:
                    move_entry["mine_exit_entrance"] = entrance
                ident = await journal.start_action(move_entry)
                await journal.finish_action(ident, {"状态": "已确认", "mine_walk": True})
            dig = Action("dig", {"pos": list(home)}, "采铁", "break_block", "raw_iron",
                         block="iron_ore", evidence=home, purpose="vein_collection")
            ident = await journal.start_action({"action": dig.serialize(), "before": {
                "pos": stand_position(second), "count": 2, "dimension": "overworld"}})
            await journal.finish_action(ident, {"状态": "已确认", "矿脉": {"item": "raw_iron", "points": sorted({side, *floors})}})

            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(world)) as api:
                runtime = Runtime(api, Observer(api, interval=0.01), Probe(api), journal, goal="raw_iron", logger=None)
                first_cut = asyncio.Event()
                perform = runtime.executor.perform

                async def pause_between_cut_and_fill(action, *args, **kwargs):
                    result = await perform(action, *args, **kwargs)
                    if result == "success" and action.name == "dig" and action.purpose == MINE_FLOOR_REPLACEMENT:
                        first_cut.set()
                        await asyncio.Future()
                    return result

                start, finish = time.time(), time.time() + 90
                with patch.object(runtime.executor, "perform", side_effect=pause_between_cut_and_fill):
                    run = asyncio.create_task(runtime.run(start, finish))
                    try:
                        await asyncio.wait_for(first_cut.wait(), 15)
                        self.assertEqual(world.block(side), "air")
                        self.assertEqual(sum(world.block(point) == "air" for point in floors), 1)
                        self.assertEqual(world.bag["cobblestone"], 2)
                    finally:
                        run.cancel()
                        await asyncio.gather(run, return_exceptions=True)

                resumed = Runtime(api, Observer(api, interval=0.01), Probe(api), journal, goal="raw_iron", logger=None)
                self.assertEqual(await asyncio.wait_for(resumed.run(start, finish), 20), "目标完成")
                self.assertEqual(cell(world.pos), entrance)
                self.assertEqual(world.bag["raw_iron"], 6)
                self.assertTrue(all(world.block(point) == "cobblestone" for point in floors))
                self.assertEqual(world.block(first), "air")
                actions = [(name, tuple(args["pos"])) for name, args in world.calls if name in {"dig", "place"}]
                self.assertEqual(actions[0], ("dig", side))
                self.assertEqual({point for name, point in actions[1:] if name == "dig"}, floors)
                self.assertEqual(actions[1:], [(name, point) for point in (actions[1][1], actions[3][1])
                                               for name in ("dig", "place")])

    async def test_diamond_route_preserves_previous_step_and_retreats_if_blocked(self):
        previous, home = (57, -11, -24), (57, -12, -23)
        return_floor, branch, ore = (57, -12, -24), (58, -13, -23), (57, -20, -23)
        blocks = dict.fromkeys((previous, home, (57, -10, -24), (57, -11, -23), (57, -10, -23)), "air")
        blocks.update({return_floor: "deepslate", ore: "deepslate_diamond_ore"})
        branch_body, *_ = MiningPassage(home, branch).layout()
        blocks.update(dict.fromkeys(branch_body, "deepslate"))

        async def observe(name, args):
            if name == "get_block":
                return {"name": blocks.get(tuple(args["pos"]), "bedrock")}
            if name == "find_blocks":
                return {"blocks": [{"pos": ore, "name": blocks[ore]}]}
            self.assertEqual(name, "get_entities")
            return {"entities": []}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"dimension": "overworld", "on_ground": True, "food": 20, "health": 20}
        observer.publish({**status, "pos": stand_position(home)})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(snap)
        executor = Executor(api, observer, probe, None, strategy)
        entry = move(home, "进入矿道", purpose="passage_entry")
        strategy.record_passage_action(entry, stand_position(previous))
        strategy.mine_exit.record(entry, previous, entrance=previous)
        probe.walked.extend((previous, home))
        pick = {"name": "iron_pickaxe", "count": 1}
        inventory = {"held": pick, "items": [pick]}

        unsafe_step = MiningPassage(home, return_floor)
        self.assertIn(return_floor, strategy.mine_exit.protected)
        self.assertIsNone(await strategy.passage_work(snap, unsafe_step, terrain=Terrain(probe, snap)))
        self.assertIsNone(await strategy.passage_work(snap, unsafe_step))
        candidates = await strategy.candidates(snap, inventory, set(), {}, goal="diamond")
        self.assertEqual(len(candidates), 1)
        action = candidates[0].action
        self.assertEqual((action.name, action.route["landing"]), ("dig", branch))
        self.assertIn(action.evidence, branch_body)
        self.assertTrue(await executor.precheck(action, snap))

        blocks.update(dict.fromkeys(branch_body, "bedrock"))
        probe.invalidate()
        candidates = await strategy.candidates(snap, inventory, set(), {}, goal="diamond")
        self.assertEqual(len(candidates), 1)
        action = candidates[0].action
        self.assertEqual((action.purpose, action.evidence), ("mine_retreat", previous))
        self.assertTrue(probe.deferred("blocked_mining_pocket", home))
        self.assertTrue(await executor.precheck(action, snap))

        observer.publish({**status, "pos": stand_position(previous)})
        self.assertIsNone(await strategy.change_mining_stand(observer.latest))

    async def test_ore_below_an_old_stand_can_be_mined_from_a_supported_side(self):
        home, ore, old_stand = (0, 64, 0), (1, 64, 0), (1, 65, 0)
        blocks = {home: "air", (0, 65, 0): "air", ore: "deepslate_diamond_ore",
                  old_stand: "air", (1, 66, 0): "air", (1, 63, 0): "gravel"}

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "stone")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": list(stand_position(home)), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.record_passage_action(move(old_stand, "进入矿道", purpose="passage_entry"), stand_position(home))
        self.assertTrue(await strategy.passage_ore_face(snap, ore))
        blocks[1, 62, 0] = "air"
        probe.invalidate((1, 62, 0))
        self.assertFalse(await strategy.passage_ore_face(snap, ore))

    async def test_diamond_passage_uses_dry_cave_blocks_through_to_the_ore(self):
        home, stand, ore = (0, -54, 0), (1, -54, 0), (2, -54, 0)
        head, vein_wall, vine_wall = (1, -53, 0), (1, -54, 1), (1, -53, -1)
        blocks = {
            home: "air", (0, -53, 0): "air", stand: "sculk_sensor", head: "glow_lichen",
            (1, -55, 0): "sculk", (1, -52, 0): "sculk_catalyst",
            vein_wall: "sculk_vein", vine_wall: "vine", ore: "deepslate_diamond_ore", (2, -53, 0): "cave_vines",
        }
        waterlogged = {head}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": blocks[ore], "pos": ore}]}
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": blocks.get(point, "bedrock"), "properties": {"waterlogged": point in waterlogged}}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"dimension": "overworld", "on_ground": True, "health": 20, "food": 20}
        observer.publish({**status, "pos": stand_position(home)})
        probe = Probe(api, cube_batch=1)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        strategy.passage_rooms.add(home)
        strategy.passage_air.add((2, -53, 0))
        executor = Executor(api, observer, probe, None, strategy)
        pick = {"name": "iron_pickaxe", "count": 1}
        inventory = {"held": pick, "items": [pick]}
        bag = Counter(iron_pickaxe=1, cobblestone=2)
        self.assertIsNone(await strategy.passage_work(observer.latest, MiningPassage(home, stand)))
        waterlogged.clear()
        probe.invalidate(head)

        expected = [("dig", vein_wall), ("place", vein_wall), ("place", vine_wall),
                    ("dig", stand), ("move_to", stand), ("dig", ore)]
        for kind, point in expected:
            snap = observer.latest
            action = await strategy.gather(snap, inventory, bag, "diamond")
            self.assertIsNotNone(action, (kind, point))
            self.assertEqual((action.name, action.evidence), (kind, point))
            self.assertTrue(await executor.precheck(action, snap), action)
            if action.route:
                self.assertTrue(action.route["complete"], action.route)
            if kind == "place":
                blocks[point] = action.item
                bag[action.item] -= 1
            elif kind == "dig":
                blocks[point] = "air"
            else:
                observer.publish({**status, "pos": stand_position(point)})
            probe.invalidate(point)
            strategy.record_passage_action(action, snap.pos)
        self.assertEqual(action.item, "diamond")
        self.assertEqual(blocks[head], "glow_lichen")

    async def test_exposed_vein_ore_is_sealed_before_digging_after_pickup(self):
        home, ore = (-79, -9, 171), (-78, -10, 171)
        floor, wall, roof, cap = (-78, -11, 171), (-78, -10, 170), (-78, -7, 171), (-77, -10, 171)
        gaps = {floor, wall, roof, cap}
        blocks = dict.fromkeys({home, (-79, -8, 171), (-78, -9, 171), (-78, -8, 171), *gaps}, "air")
        blocks[ore] = "deepslate_diamond_ore"

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "deepslate")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.vein_item = "diamond"
        strategy.vein_frontier = {ore}
        probe.visited_stands.add(home)
        executor = Executor(api, observer, probe, None, strategy)
        dig = strategy.dig_action(ore, blocks[ore], "diamond", "采钻石")
        self.assertFalse(await executor.precheck(dig, snap))

        bag = Counter(iron_pickaxe=1, cobblestone=len(gaps))
        for _ in range(len(gaps)):
            action = await strategy.finish_vein(snap, {}, bag)
            self.assertEqual(action.name, "place")
            self.assertIn(action.evidence, gaps)
            self.assertTrue(await executor.precheck(action, snap))
            blocks[action.evidence] = action.item
            bag[action.item] -= 1
            gaps.remove(action.evidence)
            probe.invalidate(action.evidence)

        action = await strategy.finish_vein(snap, {}, bag)
        self.assertEqual((action.name, action.evidence, action.purpose), ("dig", ore, "vein_collection"))
        self.assertTrue(await executor.precheck(action, snap))
        blocks[ore] = "air"
        probe.invalidate(ore)
        strategy.record_passage_action(action, snap.pos)
        self.assertIsNone(strategy.mining_passage)
        entry = await strategy.continue_mining_passage(snap, {}, bag, step=MiningPassage.for_ore(home, ore))
        self.assertEqual((entry.name, entry.evidence), ("move_to", ore))
        self.assertTrue(await executor.precheck(entry, snap))

    async def test_mining_bridge_fills_supported_lower_stair_before_cutting_foot_space(self):
        floor, feet = (1, 62, 0), (1, 63, 0)
        blocks = {(0, 63, 0): "stone", feet: "stone", (1, 66, 0): "stone"}
        blocks.update({(x, y, z): "stone" for x, z in ((2, 0), (1, 1), (1, -1)) for y in (63, 64, 65)})

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, buried_routes=True)
        bag = Counter(cobblestone=3, stone_pickaxe=1)
        inventory = {"held": {"name": "stone_pickaxe"}}
        target = (4, 60, 0)
        action = await strategy.descend(snap, inventory, bag, toward=target)
        self.assertEqual((action.name, action.evidence), ("place", floor))
        blocks[floor] = "cobblestone"
        probe.invalidate(floor)
        action = await strategy.descend(snap, inventory, bag, toward=target)
        self.assertEqual((action.name, action.evidence), ("dig", feet))
        blocks.pop(feet)
        probe.invalidate(feet)
        action = await strategy.descend(snap, inventory, bag, toward=target)
        self.assertEqual((action.name, action.evidence), ("move_to", feet))

    async def test_mining_bridge_gathers_nearby_stone_when_bridge_material_runs_out(self):
        home, landing, source = (0, 64, 0), (0, 64, 1), (1, 65, 0)
        built, behind = (-1, 65, 0), (2, 65, 0)
        blocks = {home: "air", (0, 65, 0): "air", (0, 63, 1): "air", landing: "water",
                  (0, 65, 1): "air", built: "cobblestone", source: "tuff"}

        async def observe(name, args):
            return {"name": blocks.get(tuple(args["pos"]), "bedrock")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "on_ground": True, "pos": stand_position(home)})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, allow_pickup=False)
        strategy.enter(snap)
        strategy.passage_shell.add(source)
        strategy.record_passage_action(Action("place", {}, "侧壁", "mining_passage", "cobblestone", evidence=built),
                                       snap.pos)
        inventory = {"held": {"name": "iron_pickaxe"}}
        bag = Counter(iron_pickaxe=1, cobblestone=1)
        executor = Executor(api, observer, probe, None, strategy)
        action = await strategy.continue_mining_passage(snap, inventory, bag, step=MiningPassage(home, landing),
                                                        supply_target=(2, 64, 0))

        self.assertEqual((action.name, action.item, action.evidence), ("dig", "tuff", source))
        self.assertEqual(action.purpose, "passage_material")
        self.assertTrue(await executor.precheck(action, snap))
        self.assertFalse(await executor.precheck(replace(action, block="cobblestone", evidence=built), snap))
        blocks[behind] = "water"
        self.assertFalse(await executor.precheck(action, snap))

    async def test_mining_route_replenishes_materials_on_known_passage_then_resumes_same_ore(self):
        back, home, landing, ore = (-1, 64, 0), (0, 64, 0), (1, 64, 0), (2, 64, 0)
        bridge = ((1, 63, 0), (1, 64, 1), (1, 65, 1), (1, 66, 0), (2, 65, 0))

        async def observe(name, args):
            if name == "get_block":
                point = tuple(args["pos"])
                return {"name": "diamond_ore" if point == ore else "stone" if point[1] < 64 else "air"}
            self.assertEqual(name, "get_entities")
            return {"entities": []}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"dimension": "overworld", "on_ground": True, "health": 20, "food": 20}
        observer.publish({**status, "pos": stand_position(home)})
        probe = Probe(api, cube_batch=4)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(observer.latest)
        strategy.record_passage_action(move(home, "进入矿道", purpose="passage_entry"), stand_position(back))
        executor = Executor(api, observer, probe, None, strategy)
        dropped = Action("move_to", {}, "拾取石料", "gain", "diorite", evidence=back)
        stone = Action("dig", {}, "采石", "break_block", "@stone", block="stone", evidence=(0, 65, 0))
        drop_present = True

        async def pickup(snap, item, **_):
            return dropped if item == "@bridge_blocks" and cell(snap.pos) == back and drop_present else None

        async def gather_material(snap, inventory, bag, target, step):
            return stone if cell(snap.pos) == back else None

        async def work(_snap, step, *, terrain=None, **_):
            if step == MiningPassage(home, landing):
                return (bridge, (), frozenset({landing})) if terrain else (step, "place", bridge[0], "底板", 5)
            if step == MiningPassage(landing, ore) and terrain:
                return (), ((ore, "diamond_ore"),), frozenset({ore})
            return None

        async def choose(stones, diorite=0):
            contents = {"iron_pickaxe": 1, "cobblestone": stones, "diorite": diorite}
            inventory = {"items": [{"name": item, "count": count} for item, count in contents.items()]}
            return (await strategy.candidates(observer.latest, inventory, set(), {}, goal="diamond"))[0].action

        with (patch.object(strategy, "passage_work", side_effect=work),
              patch.object(strategy, "pickup", side_effect=pickup),
              patch.object(strategy, "cut_passage_material", side_effect=gather_material),
              patch.object(probe, "ore_candidates", return_value=([("diamond_ore", ore)], {ore}))):
            retreat = await choose(2)
            self.assertEqual(retreat.evidence, back)
            self.assertIn("缺 30 块", retreat.summary)
            self.assertTrue(await executor.precheck(retreat, observer.latest))
            self.assertEqual(strategy.mining_targets["diamond"], ("diamond_ore", ore))

            observer.publish({**status, "pos": stand_position(back)})
            self.assertEqual((await choose(2)).item, "diorite")
            drop_present = False
            digging = await choose(2, diorite=1)
            self.assertEqual(digging.item, "@stone")
            self.assertIn("缺 29 块", digging.summary)
            self.assertIn("缺 27 块", (await choose(4, diorite=1)).summary)
            self.assertIn("缺 1 块", (await choose(30, diorite=1)).summary)

            with patch.object(strategy, "plan_mining_approach", side_effect=AssertionError("补料站位不能开辟新矿道")):
                resume = await choose(31, diorite=1)
            self.assertEqual((resume.purpose, resume.evidence, resume.route["target"]),
                             (MINE_SUPPLY_RETURN, home, home))
            self.assertTrue(await executor.precheck(resume, observer.latest))
            self.assertEqual(strategy.mining_supply.origin, home)

            observer.publish({**status, "pos": stand_position(home)})
            resume = await choose(31, diorite=1)
            self.assertIsNone(strategy.mining_supply)
            self.assertEqual((resume.name, resume.evidence), ("place", bridge[0]))
            self.assertEqual(strategy.mining_targets["diamond"], ("diamond_ore", ore))

    async def test_restarted_miner_returns_to_the_recorded_supply_origin(self):
        origin, back, landing, ore = (0, 64, 0), (-1, 64, 0), (1, 64, 0), (2, 64, 0)

        async def observe(_, args):
            point = tuple(args["pos"])
            return {"name": "stone" if point[1] < 64 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "on_ground": True, "pos": stand_position(back)})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        supply = PassageSupply(origin, 3, ore, MiningPassage(origin, landing))
        with tempfile.TemporaryDirectory() as folder:
            journal = Journal(Path(folder) / "runtime.sqlite3", "supply-resume")
            await journal.initialize()
            walk = move(back, "返回补料", purpose="passage_entry")
            entry = {"action": walk.serialize(), "before": {"pos": stand_position(origin), "dimension": "overworld"},
                     "mining_supply": asdict(supply)}
            ident = await journal.start_action(entry)
            await journal.finish_action(ident, {"状态": "已确认", "mine_walk": True})
            executor = Executor(api, observer, probe, journal, strategy)
            await executor.restore_confirmed_state(snap)
            self.assertEqual(strategy.mining_supply, supply)
            self.assertEqual(strategy.mining_supply.stock_target, 32)
            inventory = {"items": [{"name": "cobblestone", "count": 32}]}
            action = (await strategy.candidates(snap, inventory, set(), {}))[0].action
            self.assertEqual((action.evidence, action.purpose), (origin, MINE_SUPPLY_RETURN))
            self.assertTrue(await executor.precheck(action, snap))

    async def test_miner_extends_same_level_floor_under_dry_rock_before_cutting_forward(self):
        floor, feet, head = (1, 63, 0), (1, 64, 0), (1, 65, 0)
        blocks = {(0, 63, 0): "stone", feet: "stone", head: "stone", (1, 66, 0): "stone"}
        blocks.update({(x, y, z): "stone" for x, z in ((2, 0), (1, 1), (1, -1)) for y in (64, 65)})

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, buried_routes=True)
        bag = Counter(cobblestone=3, stone_pickaxe=1)
        inventory = {"held": {"name": "stone_pickaxe"}}
        target = (4, 62, 0)

        expected = [("place", floor), ("dig", head), ("dig", feet), ("move_to", feet)]
        for name, point in expected:
            action = await strategy.descend(snap, inventory, bag, toward=target)
            self.assertEqual((action.name, action.evidence), (name, point))
            if name == "place":
                blocks[point] = action.item
            elif name == "dig":
                blocks.pop(point)
            probe.invalidate(point)

    async def test_miner_can_move_into_existing_dry_covered_passage_with_an_open_side(self):
        blocks = {(1, 63, 0): "deepslate", (1, 66, 0): "stone"}

        async def observe(name, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
                               status={"on_ground": True, "is_day": False}, hostiles=())
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        self.assertFalse(await probe.enclosed_mining_step(snap, (1, 64, 0)))
        action = await strategy.descend(snap, {}, Counter())
        self.assertEqual((action.name, action.evidence), ("move_to", (1, 64, 0)))
        blocks[(1, 63, 0)] = "water"
        probe.invalidate()
        self.assertIsNone(await strategy.descend(snap, {}, Counter()))

    async def test_missing_torch_can_continue_down_a_confirmed_enclosed_stair(self):
        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            pos = tuple(args["pos"])
            return {"name": "air" if pos in {(0, 22, 0), (0, 23, 0)} else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 22, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True, "food": 20, "health": 20}, hostiles=())
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        action = await strategy.tunnel(snap, {"held": {"name": "stone_pickaxe"}}, Counter(stone_pickaxe=1), "raw_iron")
        self.assertEqual(action.summary, "开凿有支撑的下行台阶")

    async def test_enclosed_branch_continues_past_the_previous_segment_limit(self):
        async def observe(name, args):
            pos = tuple(args["pos"])
            return {"name": "air" if pos in {(14, 14, 0), (14, 15, 0)} else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(14.5, 14, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True, "food": 20, "health": 20})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.tunnel_anchor = (0, 14, 0)
        bag = Counter({"torch": 1, "stone_pickaxe": 1})
        action = await strategy.tunnel(snap, {"held": {"name": "stone_pickaxe"}}, bag, "raw_iron")
        self.assertEqual((action.name, action.evidence), ("dig", (15, 15, 0)))

    async def test_mining_light_follows_the_walked_tunnel_without_crossing_walls(self):
        torch = (0, 14, 1)

        async def observe(name, args):
            return {"name": "torch" if tuple(args["pos"]) == torch else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 14, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        await probe.block(snap, torch)
        for x, z in ((0, 0), (1, 0), (2, 0), (2, 1), (2, 2)):
            snap.pos = (x + 0.5, 14, z + 0.5)
            probe.remember_stand(snap)
        self.assertTrue(probe.has_mining_light(snap))
        probe.walked.clear()
        self.assertFalse(probe.has_mining_light(snap))
        snap.pos = (0.5, 14, 0.5)
        self.assertTrue(probe.has_mining_light(snap))
        probe.invalidate(torch)
        self.assertFalse(probe.has_mining_light(snap))

    async def test_late_run_can_finish_an_available_armor_advancement(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        advancement = "minecraft:story/obtain_armor"
        boots = Action("craft", {"item": "iron_boots", "count": 1}, "制作铁靴", "gain", "iron_boots")

        for goal in (None, advancement):
            with self.subTest(advancement=goal), patch.object(strategy, "need", return_value=boots):
                candidate, = await strategy.candidates(snap, {}, set(), {advancement: 5},
                                                        advancement=goal, remaining=10)
                self.assertEqual((candidate.objective, candidate.action), (advancement, boots))

    async def test_iron_vein_is_finished_before_other_goals_after_the_inventory_target_is_met(self):
        start, second, third = (1, 64, 0), (1, 65, 0), (2, 65, 0)
        separate = (2, 64, 0)
        blocks = {second: "iron_ore", third: "iron_ore", separate: "iron_ore"}
        air = {(0, 64, 0), (0, 65, 0), start}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": blocks.get(point, "air" if point in air else "stone")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        strategy.enter(snap)
        inventory = {"held": {"name": "stone_pickaxe"},
                     "items": [{"name": "raw_iron", "count": 4}, {"name": "stone_pickaxe", "count": 1}]}
        strategy.record_mined_drop(strategy.dig_action(start, "iron_ore", "raw_iron", "采铁"), 3)
        candidate, = await strategy.candidates(snap, inventory, set(), {})
        self.assertEqual((candidate.objective, candidate.action.evidence), ("采相邻矿物", second))
        self.assertFalse(candidate.action.args["collect"])

        blocks.pop(second)
        air.add(second)
        probe.invalidate(second)
        strategy.record_mined_drop(candidate.action, 3)
        entry = await strategy.continue_mining_passage(snap, inventory, Counter(stone_pickaxe=1))
        self.assertEqual((entry.name, entry.evidence), ("move_to", start))
        strategy.record_passage_action(entry, snap.pos)
        observer.publish({**snap.status, "pos": stand_position(start)})
        snap = observer.latest
        candidate, = await strategy.candidates(snap, inventory, set(), {})
        self.assertEqual((candidate.action.name, candidate.action.evidence), ("dig", third))
        blocks.pop(third)
        air.add(third)
        probe.invalidate(third)
        strategy.record_mined_drop(candidate.action, 3)
        candidate, = await strategy.candidates(snap, inventory, set(), {})
        self.assertEqual((candidate.action.name, candidate.action.evidence), ("dig", separate))
        blocks.pop(separate)
        air.add(separate)
        probe.invalidate(separate)
        strategy.record_mined_drop(candidate.action, 3)
        self.assertEqual(await strategy.candidates(snap, inventory, set(), {}), [])

    async def test_vanilla_minerals_use_the_right_drops_and_follow_their_vein_rules(self):
        first, second, mixed = (1, 65, 0), (1, 64, 0), (1, 64, 1)
        air = {(0, 64, 0), (0, 65, 0), first}
        families = (
            ("coal_ore", "deepslate_coal_ore", "coal", "golden_pickaxe"),
            ("copper_ore", "deepslate_copper_ore", "raw_copper", "copper_pickaxe"),
            ("iron_ore", "deepslate_iron_ore", "raw_iron", "stone_pickaxe"),
            ("gold_ore", "deepslate_gold_ore", "raw_gold", "iron_pickaxe"),
            ("lapis_ore", "deepslate_lapis_ore", "lapis_lazuli", "copper_pickaxe"),
            ("redstone_ore", "deepslate_redstone_ore", "redstone", "iron_pickaxe"),
            ("emerald_ore", "deepslate_emerald_ore", "emerald", "iron_pickaxe"),
            ("diamond_ore", "deepslate_diamond_ore", "diamond", "iron_pickaxe"),
            ("nether_gold_ore", "nether_gold_ore", "gold_nugget", "wooden_pickaxe"),
            ("nether_quartz_ore", "nether_quartz_ore", "quartz", "wooden_pickaxe"),
            ("ancient_debris", "ancient_debris", "ancient_debris", "diamond_pickaxe"),
        )
        for block, neighbor, item, tool in families:
            with self.subTest(mineral=item):
                other = "diamond_ore" if item != "diamond" else "copper_ore"
                blocks = {first: block, second: neighbor, mixed: other}

                async def observe(name, args):
                    if name == "find_blocks":
                        return {"blocks": [{"pos": p, "name": b} for p, b in blocks.items() if b in args["types"]]}
                    self.assertEqual(name, "get_block")
                    point = tuple(args["pos"])
                    return {"name": blocks.get(point, "air" if point in air else "stone")}

                api = SimpleNamespace(session=1, observe=observe)
                observer = Observer(api)
                observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
                snap = observer.latest
                probe = Probe(api)
                probe.enter(snap)
                strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
                strategy.enter(snap)
                stock = Counter({tool: 1, item: 4})
                inventory = {"held": {"name": tool}, "items": [{"name": tool, "count": 1},
                                                              {"name": item, "count": 4}]}
                opened = await strategy.gather(snap, inventory, stock, item, pick_up=False)
                self.assertEqual((opened.name, opened.evidence, opened.item, opened.verify),
                                 ("dig", first, item, "break_block"))
                blocks.pop(first)
                probe.invalidate(first)
                strategy.record_mined_drop(opened, 3)

                candidates = await strategy.candidates(snap, inventory, set(), {})
                if item in {"raw_copper", "redstone", "quartz"}:
                    self.assertEqual(candidates, [])
                    self.assertFalse(strategy.vein_frontier)
                    continue
                candidate, = candidates
                self.assertEqual((candidate.action.evidence, candidate.action.item), (second, item))
                self.assertEqual(strategy.vein_frontier, {second})
                self.assertFalse(candidate.action.args["collect"])

    async def test_adjacent_collection_stops_at_one_stack(self):
        first, second = (1, 64, 0), (1, 65, 0)
        air = {(0, 64, 0), (0, 65, 0), first}
        api = SimpleNamespace(session=1)

        async def observe(name, args):
            point = tuple(args["pos"])
            return {"name": "iron_ore" if point == second else "air" if point in air else "stone"}

        api.observe = observe
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
                               status={"on_ground": True}, hostiles=())
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(snap)
        pick = {"name": "stone_pickaxe", "count": 1}
        iron = {"name": "raw_iron", "count": 31}
        inventory = {"items": [pick, iron], "held": pick}
        strategy.record_mined_drop(strategy.dig_action(first, "iron_ore", "raw_iron", "采铁"), 30)
        candidate, = await strategy.candidates(snap, inventory, set(), {})
        self.assertEqual(candidate.action.evidence, second)
        for count in (32, 33):
            iron["count"] = count
            strategy.vein_item = "raw_iron"
            strategy.vein_frontier.add(second)
            self.assertEqual(await strategy.candidates(snap, inventory, set(), {}), [])
            self.assertFalse(strategy.vein_frontier)
            self.assertFalse(probe.deferred("mining_target", second))

    def test_adjacent_collection_uses_one_shared_stock_policy(self):
        self.assertTrue(follows_vein("raw_iron", 31))
        self.assertFalse(follows_vein("raw_iron", 32))
        self.assertFalse(follows_vein("raw_copper", 0))
        self.assertTrue(follows_vein("diamond", 4096))

    def test_opportunistic_lapis_still_opens_the_full_adjacent_vein(self):
        ore = (4, 64, 0)
        strategy = Strategy(SimpleNamespace(), SimpleNamespace(), enclosed_mining=True)
        action = Action("dig", {"pos": list(ore), "collect": False}, "采青金石",
                        "break_block", "lapis_lazuli", block="lapis_ore", evidence=ore,
                        purpose="opportunistic_mining")

        strategy.record_mined_drop(action, 0)

        self.assertEqual(strategy.vein_item, "lapis_lazuli")
        self.assertIn((5, 64, 0), strategy.vein_frontier)
        self.assertIn((5, 65, 1), strategy.vein_frontier)
        self.assertNotIn(ore, strategy.vein_frontier)

    def test_clearance_ore_queues_its_vein_behind_the_active_mineral(self):
        strategy = Strategy(SimpleNamespace(), SimpleNamespace(), enclosed_mining=True)
        strategy.queue_vein("raw_iron", {(1, 64, 0)})
        point = (2, 64, 0)
        action = strategy.dig_action(point, "coal_ore", "coal", "采煤", purpose="passage_clearance")
        strategy.record_mined_drop(action, 0)
        self.assertEqual(strategy.vein_item, "raw_iron")
        self.assertEqual(len(strategy.pending_veins["coal"]), 26)
        self.assertIn((3, 65, 1), strategy.pending_veins["coal"])
        self.assertNotIn(point, strategy.pending_veins["coal"])

    async def test_new_passage_side_ores_share_the_vein_stock_rules(self):
        home, stand = (0, 64, 0), (1, 64, 0)
        iron = (1, 64, -1)
        blocks = {home: "air", (0, 65, 0): "air", stand: "air", (1, 65, 0): "air",
                  iron: "iron_ore", (1, 65, -1): "air", (1, 64, 1): "coal_ore", (1, 65, 1): "copper_ore"}

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "stone")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(stand), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(snap)
        entry = move(stand, "进入已核对的矿道", purpose="passage_entry")
        strategy.record_passage_action(entry, stand_position(home))
        self.assertTrue(strategy.has_vein_work(snap))
        inventory = {"held": {"name": "iron_pickaxe"}}
        bag = Counter(iron_pickaxe=1, coal=32)
        await strategy.queue_passage_ores(snap, bag)
        self.assertEqual(strategy.vein_item, "raw_iron")
        self.assertEqual(strategy.vein_frontier, {iron})
        self.assertFalse(strategy.pending_veins)
        action = await strategy.finish_vein(snap, inventory, bag)
        self.assertEqual((action.name, action.evidence, action.purpose), ("dig", iron, "vein_collection"))
        self.assertTrue(await Executor(api, observer, probe, None, strategy).precheck(action, snap))
        strategy.record_passage_action(entry, stand_position(home))
        self.assertFalse(strategy.passage_ore_sites)

    async def test_new_descending_step_mines_lapis_from_its_roof_and_replaces_its_floor(self):
        upper, lower = (0, 64, 0), (1, 63, 0)
        body, floor, _, (roof,), _ = MiningPassage(upper, lower).layout()
        above = (roof[0], roof[1] + 1, roof[2])
        blocks = dict.fromkeys((upper, (0, 65, 0), *body), "air")
        blocks.update({floor: "lapis_ore", roof: "lapis_ore", (1, 63, -1): "redstone_ore",
                       (1, 63, 1): "nether_quartz_ore"})

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "stone")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"dimension": "overworld", "on_ground": True, "health": 20, "food": 20}
        observer.publish({**status, "pos": stand_position(lower)})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(snap)
        self.assertFalse(await strategy.safe_overhead_ore(snap, roof))
        entry = move(lower, "进入已核对的矿道", purpose="passage_entry")
        strategy.mine_exit.record(entry, upper, entrance=upper)
        strategy.record_passage_action(entry, stand_position(upper))
        pick = {"name": "iron_pickaxe", "count": 1}
        inventory = {"held": pick, "items": [pick, {"name": "cobblestone", "count": 1}]}
        executor = Executor(api, observer, probe, None, strategy)

        candidate, = await strategy.candidates(snap, inventory, set(), {})
        cut = candidate.action
        self.assertEqual((cut.name, cut.evidence, cut.item), ("dig", roof, "lapis_lazuli"))
        self.assertEqual(strategy.vein_frontier, {roof, floor})
        self.assertFalse(strategy.pending_veins)
        self.assertTrue(await executor.precheck(cut, snap))
        for block in ("water", "lava", "gravel", None):
            with self.subTest(block=block):
                blocks[above] = block
                probe.invalidate(above)
                self.assertFalse(await executor.precheck(cut, snap))
        blocks.pop(above)
        probe.invalidate(above)

        blocks[roof] = "air"
        probe.invalidate(roof)
        strategy.record_passage_action(cut, snap.pos)
        strategy.record_mined_drop(cut, 0)
        inventory["items"].append({"name": "lapis_lazuli", "count": 1})
        candidate, = await strategy.candidates(snap, inventory, set(), {})
        self.assertEqual((candidate.action.name, candidate.action.evidence), ("move_to", upper))
        observer.publish({**status, "pos": stand_position(upper)})
        snap = observer.latest
        candidate, = await strategy.candidates(snap, inventory, set(), {})
        cut = candidate.action
        self.assertEqual((cut.name, cut.evidence, cut.purpose), ("dig", floor, MINE_FLOOR_REPLACEMENT))
        self.assertTrue(await executor.precheck(cut, snap))

        blocks[floor] = "air"
        probe.invalidate(floor)
        strategy.record_passage_action(cut, snap.pos)
        candidate, = await strategy.candidates(snap, inventory, set(), {})
        fill = candidate.action
        self.assertEqual((fill.name, fill.evidence, fill.item), ("place", floor, "cobblestone"))
        self.assertTrue(await executor.precheck(fill, snap))

    async def test_stack_of_ore_can_use_a_previous_cut_as_new_floor(self):
        home, ore, floor = (28, 45, -36), (28, 45, -37), (28, 44, -37)
        blocks = {home: "air", (28, 46, -36): "air", (28, 46, -37): "air", ore: "iron_ore", floor: "air"}

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "stone")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        cut = strategy.dig_action(floor, "iron_ore", "raw_iron", "采铁", purpose="vein_collection")
        strategy.record_passage_action(cut, stand_position(home))
        strategy.queue_vein("raw_iron", {ore})
        inventory = {"held": {"name": "stone_pickaxe"}}
        bag = Counter(stone_pickaxe=1, cobblestone=1)
        executor = Executor(api, observer, probe, None, strategy)
        fill = await strategy.finish_vein(snap, inventory, bag)
        self.assertEqual((fill.name, fill.evidence, fill.item), ("place", floor, "cobblestone"))
        self.assertTrue(await executor.precheck(fill, snap))
        blocks[floor] = fill.item
        probe.invalidate(floor)
        action = await strategy.finish_vein(snap, inventory, bag)
        self.assertEqual((action.name, action.evidence, action.purpose), ("dig", ore, "vein_collection"))
        self.assertTrue(await executor.precheck(action, snap))

    async def test_stack_of_ore_routes_to_the_side_stand_even_when_it_needs_backfill(self):
        path = [(28, 210, -26), (28, 210, -25), (28, 211, -24), (29, 212, -24), (29, 212, -25)]
        floor, ore = (29, 211, -26), (29, 212, -26)
        air = {(x, y + dy, z) for x, y, z in path for dy in (0, 1)} | {
            (28, 212, -25), (28, 213, -24), (29, 210, -26), floor, (29, 213, -26)
        }
        blocks = {ore: "iron_ore"}

        async def observe(_, args):
            point = tuple(args["pos"])
            return {"name": blocks.get(point, "air" if point in air else "bedrock")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(path[0]), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        for origin, landing in zip(path, path[1:]):
            strategy.record_passage_action(move(landing, "进矿道", purpose="passage_entry"), stand_position(origin))
        cut = strategy.dig_action(floor, "iron_ore", "raw_iron", "采铁", purpose="vein_collection")
        strategy.record_passage_action(cut, stand_position(path[0]))
        strategy.queue_vein("raw_iron", {ore})
        inventory = {"held": {"name": "iron_pickaxe"}}
        bag = Counter(iron_pickaxe=1, cobblestone=1, raw_iron=1)
        executor = Executor(api, observer, probe, None, strategy)
        for landing in path[1:]:
            action = await strategy.finish_vein(snap, inventory, bag)
            self.assertEqual((action.name, action.evidence), ("move_to", landing))
            self.assertTrue(action.route["complete"])
            self.assertEqual(tuple(action.route["goal"]), path[-1])
            self.assertTrue(await executor.precheck(action, snap))
            strategy.record_passage_action(action, snap.pos)
            observer.publish({**snap.status, "pos": stand_position(landing)})
            snap = observer.latest

        action = await strategy.finish_vein(snap, inventory, bag)
        self.assertEqual((action.name, action.evidence, action.item), ("place", floor, "cobblestone"))
        self.assertTrue(await executor.precheck(action, snap))
        blocks[floor] = action.item
        bag["cobblestone"] -= 1
        probe.invalidate(floor)
        action = await strategy.finish_vein(snap, inventory, bag)
        self.assertEqual((action.name, action.evidence), ("dig", ore))
        self.assertTrue(await executor.precheck(action, snap))

    async def test_overhead_ore_requires_a_dry_closed_pocket_and_a_supported_stand(self):
        home, ore = (29, 210, -26), (29, 212, -26)
        pocket, cap = (29, 213, -26), (29, 214, -26)
        known_hall = {(29, 212, -25), (29, 213, -25)}
        blocks = {p: "air" for p in {home, (29, 211, -26), pocket} | known_hall}
        blocks[ore] = "iron_ore"

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "bedrock")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.passage_air.update(known_hall)
        strategy.queue_vein("raw_iron", {ore})
        inventory = {"held": {"name": "iron_pickaxe"}}
        bag = Counter(iron_pickaxe=1)
        executor = Executor(api, observer, probe, None, strategy)
        action = await strategy.finish_vein(snap, inventory, bag)
        self.assertEqual((action.name, action.evidence, action.purpose), ("dig", ore, "vein_collection"))
        self.assertTrue(await executor.precheck(action, snap))

        for barrier in ("water", "gravel", "air", None):
            with self.subTest(barrier=barrier):
                blocks[cap] = barrier
                probe.invalidate(cap)
                self.assertFalse(await strategy.safe_overhead_ore(snap, ore))
                self.assertFalse(await executor.precheck(action, snap))
        blocks[cap] = "bedrock"
        probe.invalidate(cap)
        probe.visited_stands.add(pocket)
        self.assertFalse(await executor.precheck(action, snap))

    async def test_minerals_that_skip_vein_collection_can_still_be_cleared_from_a_required_passage(self):
        home, blocker, target = (0, 64, 0), (1, 65, 0), (6, 64, 0)
        for ore, item, count in (("copper_ore", "raw_copper", 0), ("iron_ore", "raw_iron", 64),
                                 ("redstone_ore", "redstone", 0), ("nether_quartz_ore", "quartz", 0)):
            with self.subTest(ore=ore):
                air = {home, (0, 65, 0)}

                async def observe(name, args):
                    point = tuple(args["pos"])
                    blocks = {blocker: ore, target: "diamond_ore"}
                    return {"name": blocks.get(point, "air" if point in air else "stone")}

                api = SimpleNamespace(session=1, observe=observe)
                snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=stand_position(home),
                                       status={"on_ground": True}, hostiles=())
                probe = Probe(api)
                probe.enter(snap)
                strategy = Strategy(api, probe, enclosed_mining=True)
                strategy.enter(snap)
                bag = Counter({"iron_pickaxe": 1, item: count})
                action = await strategy.build_mining_passage(snap, {}, bag, target)
                self.assertEqual((action.name, action.evidence, action.item, action.route["target"]),
                                 ("dig", blocker, item, target))
                self.assertTrue(await strategy.passage_precheck(snap, "dig", blocker))
                strategy.record_mined_drop(action, count)
                self.assertFalse(strategy.vein_frontier)

    async def test_mineral_approach_keeps_a_verified_target_until_it_disappears(self):
        initial, replacement = (6, 64, 0), (1, 64, 0)
        blocks = {initial: "diamond_ore", replacement: "diamond_ore"}
        air = {(0, 64, 0), (0, 65, 0), (1, 65, 0)}

        async def observe(_, args):
            point = tuple(args["pos"])
            return {"name": blocks.get(point, "air" if point in air else "stone")}

        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
                                status={"on_ground": True, "food": 20, "health": 20}, hostiles=())
        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        inventory = {"held": {"name": "iron_pickaxe"}}
        bag = Counter(iron_pickaxe=1, coal=2)
        with (patch.object(probe, "ore_candidates", return_value=([("diamond_ore", initial)], set())) as scan,
              patch.object(strategy, "plan_mining_approach", return_value=Action(
                  "move_to", {}, "开路", "move", evidence=(1, 64, 0), route={"target": initial})) as route,
              patch.object(strategy, "direct_ore_approach", return_value=None),
              patch.object(strategy, "safe_ore_face", return_value=True)):
            await strategy.gather(snap, inventory, bag, "diamond")
            scan.return_value = ([("diamond_ore", replacement), ("diamond_ore", initial)], set())
            await strategy.gather(snap, inventory, bag, "diamond")
            self.assertEqual(route.call_args.args[-1], [initial])
            self.assertEqual(scan.await_count, 1)
            blocks.pop(initial)
            probe.invalidate(initial)
            action = await strategy.gather(snap, inventory, bag, "diamond")
            self.assertEqual((action.name, action.evidence), ("dig", replacement))
            self.assertEqual(scan.await_count, 2)

    async def test_requested_mineral_run_finishes_the_vein_after_collecting_the_first_drop(self):
        world = DemoWorld()
        gold = {(1, 64, 0): "gold_ore", (1, 65, 0): "deepslate_gold_ore"}
        world.blocks = {**gold, (1, 64, 1): "redstone_ore"}
        world.add_mining_face((0, 64, 0), (1, 64, 0))
        world.bag["iron_pickaxe"] = 1
        world.held = "iron_pickaxe"

        async def respond(request):
            result = await world(request)
            if request.url.path.endswith("/dig"):
                point = tuple(json.loads(request.content)["pos"])
                if point in gold:
                    world.bag[gold[point]] -= 1
                    world.bag["raw_gold"] += 1
                    return world.ok(dug=gold[point], gained={"raw_gold": 1})
            return result

        @asynccontextmanager
        async def connect(args, settings):
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(respond)) as api:
                yield api

        with tempfile.TemporaryDirectory() as directory:
            args = options(["--state-dir", directory, "run", "--practice", "--goal-item", "raw_gold", "--duration", "15"])
            settings = {"MC_AGENT_API_URL": "http://demo/api/v1", "MC_AGENT_USERNAME": "demo",
                        "MC_AGENT_PASSWORD": "demo"}
            with (patch("mc_harness.__main__.load_settings", return_value=settings),
                  patch("mc_harness.__main__.game_connection", connect),
                  patch("mc_harness.__main__.Observer", side_effect=lambda api: Observer(api, interval=0.025)),
                  redirect_stdout(io.StringIO())):
                self.assertEqual(await asyncio.wait_for(main(args), 10), 0)
            rows = await Journal(Path(directory) / "runtime.sqlite3", "competition").export()
            self.assertIn({"物品": "raw_gold", "数量": 2},
                          [row["数据"] for row in rows if row["类型"] == "目标入包"])
        self.assertEqual(world.bag["raw_gold"], 2)
        self.assertEqual(world.blocks[(1, 64, 1)], "redstone_ore")

    async def test_adjacent_iron_vein_clears_a_nearby_stone_blocking_the_mining_face(self):
        obstacle, ore = (1, 65, 0), (2, 64, 0)
        stand = (1, 64, 0)
        air = {(0, 64, 0), (0, 65, 0), stand, obstacle, (2, 65, 0)}
        blocks = {obstacle: "stone", ore: "iron_ore"}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": blocks.get(point, "air" if point in air else "stone")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        probe.visited_stands.add(stand)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        strategy.vein_item = "raw_iron"
        strategy.vein_frontier.add(ore)
        inventory = {"held": {"name": "stone_pickaxe"}}
        with patch.object(strategy, "direct_ore_approach", return_value=None):
            action = await strategy.finish_vein(snap, inventory, Counter(stone_pickaxe=1))
            self.assertEqual((action.name, action.evidence, action.args["collect"]), ("dig", obstacle, False))
            blocks.pop(obstacle)
            probe.invalidate(obstacle)
            action = await strategy.finish_vein(snap, inventory, Counter(stone_pickaxe=1))
            self.assertEqual((action.name, action.evidence), ("move_to", stand))
            observer.publish({**snap.status, "pos": stand_position(stand)})
            action = await strategy.finish_vein(observer.latest, inventory, Counter(stone_pickaxe=1))
            self.assertEqual((action.name, action.evidence, action.item), ("dig", ore, "raw_iron"))

    async def test_vein_approach_avoids_recent_stands_when_the_mining_face_is_unreachable(self):
        ore = (3, 63, 0)

        async def observe(name, args):
            return {"name": "iron_ore"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        probe.walked.extend(((1, 64, 0), (0, 64, 0)))
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        strategy.vein_item = "raw_iron"
        strategy.vein_frontier.add(ore)
        with (patch.object(strategy, "safe_ore_face", return_value=False),
              patch.object(strategy, "direct_ore_approach") as approach):
            planned = replace(move((2, 64, 1), "走向相邻矿面"),
                              route={"waypoints": [(2, 64, 1)]})
            approach.return_value = planned
            self.assertIs(await strategy.finish_vein(snap, {}, Counter(stone_pickaxe=1)), planned)
        approach.assert_awaited_once_with(snap, ore, avoid=((1, 64, 0), (0, 64, 0)), materials=0)

    async def test_vein_continues_from_a_checked_stand_when_next_ore_is_out_of_reach(self):
        first, adjacent = (4, 64, 0), (5, 64, 0)
        _, floor, walls, roofs, cap = MiningPassage.for_ore(first, adjacent).layout()
        shell = {floor, *walls, *roofs, *cap}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            if point == adjacent:
                return {"name": "iron_ore"}
            return {"name": "stone" if point[1] < 64 or point in shell else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.9, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.enter(snap)
        strategy.record_mined_drop(strategy.dig_action(first, "iron_ore", "raw_iron", "采矿"), 0)
        inventory = {"items": [{"name": "stone_pickaxe", "count": 1}, {"name": "raw_iron", "count": 1}]}

        candidate, = await strategy.candidates(snap, inventory, set(), {}, goal="raw_iron")

        self.assertEqual(candidate.action.name, "move_to")
        self.assertEqual(candidate.action.route["target"], adjacent)
        self.assertEqual(tuple(candidate.action.route["waypoints"][-1]), candidate.action.evidence)
        self.assertIn(adjacent, strategy.vein_frontier)

    async def test_vein_returns_to_a_walked_step_to_mine_its_current_support_safely(self):
        home, prior, ore = (0, 64, 0), (1, 63, 0), (0, 63, 0)
        open_cells = {home, (0, 65, 0), prior, (1, 64, 0), (1, 65, 0)}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": "iron_ore" if point == ore else "air" if point in open_cells else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"dimension": "overworld", "on_ground": True, "health": 20, "food": 20}
        observer.publish({**status, "pos": stand_position(home)})
        probe = Probe(api, cube_batch=4)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        strategy.enter(observer.latest)
        strategy.record_passage_action(move(home, "进入矿道", purpose="passage_entry"), stand_position(prior))
        strategy.vein_item = "raw_iron"
        strategy.vein_frontier.add(ore)
        inventory = {"held": {"name": "stone_pickaxe"},
                     "items": [{"name": "stone_pickaxe", "count": 1}, {"name": "raw_iron", "count": 1}]}

        candidate, = await strategy.candidates(observer.latest, inventory, set(), {}, goal="raw_iron")
        self.assertEqual((candidate.action.name, candidate.action.evidence), ("move_to", prior))
        self.assertTrue(candidate.action.route["complete"])
        self.assertEqual(candidate.action.route["target"], ore)

        observer.publish({**status, "pos": stand_position(prior)})
        candidate, = await strategy.candidates(observer.latest, inventory, set(), {}, goal="raw_iron")
        self.assertEqual((candidate.action.name, candidate.action.evidence, candidate.action.purpose),
                         ("dig", ore, "vein_collection"))

    async def test_blocked_nearest_buried_ore_does_not_hide_a_reachable_target(self):
        home, near, reachable = (0, 64, 0), (2, 64, 0), (-3, 64, 0)
        air = {home, (0, 65, 0)}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            if point == (1, 64, 0):
                return {"name": "lava"}
            return {"name": "iron_ore" if point in {near, reachable} else "air" if point in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True,
                          "health": 20, "food": 20})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        probe.cube_ores.update({near: "iron_ore", reachable: "iron_ore"})
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        strategy.mining_wood_checked = True

        action = await strategy.gather(snap, {}, Counter(stone_pickaxe=1, coal=2), "raw_iron")

        self.assertEqual((action.name, action.route["target"]), ("dig", reachable))
        self.assertEqual(strategy.mining_targets["raw_iron"], ("iron_ore", reachable))

    async def test_mining_reuses_a_checked_old_passage_to_reach_the_ore(self):
        rooms = [(x, 64, 0) for x in range(5)]
        ore = (5, 64, 0)
        air = {(x, y + dy, z) for x, y, z in rooms for dy in (0, 1)}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "iron_ore", "pos": ore}]}
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": "iron_ore" if point == ore else "air" if point in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(rooms[0]), "dimension": "overworld", "on_ground": True,
                          "health": 20, "food": 20})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        for origin, landing in zip(rooms, rooms[1:]):
            strategy.record_passage_action(move(landing, "进入矿道", purpose="passage_entry"), stand_position(origin))

        action = await strategy.gather(snap, {}, Counter(stone_pickaxe=1, coal=2), "raw_iron")

        self.assertEqual((action.name, action.evidence), ("move_to", rooms[1]))
        self.assertEqual((action.route["kind"], action.route["target"]), ("walk", ore))

    async def test_mining_passage_action_without_route_keeps_its_optional_target(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        strategy = Strategy(api, Probe(api, cube_batch=1), enclosed_mining=True)
        ore = (8, 63, 0)
        passage = Action("dig", {"pos": [1, 64, 0], "collect": False}, "开采下一步矿道",
                         "break_block", block="stone", evidence=(1, 64, 0))

        async def no_approach(*args, **kwargs):
            return None

        async def direct_passage(*args, **kwargs):
            return passage

        with (patch.object(strategy, "direct_ore_approach", no_approach),
              patch.object(strategy, "prepare_mining_wood", no_approach),
              patch.object(strategy, "plan_mining_approach", direct_passage)):
            action, selected = await strategy.mine_candidates(
                snap, {}, Counter(stone_pickaxe=1), "raw_iron", [("iron_ore", ore)], set())

        self.assertIs(action, passage)
        self.assertIsNone(selected)

    def test_action_destination_uses_the_route_goal_instead_of_a_partial_step(self):
        action = Action("move_to", {}, "接近矿面", "move", evidence=(1, 64, 0),
                        route={"target": (8, 45, 0), "waypoints": [(1, 64, 0)]})

        self.assertEqual(action.destination, (8, 45, 0))
        self.assertEqual(replace(action, route=None).destination, (1, 64, 0))

    async def test_new_water_scan_waits_until_the_bot_leaves_the_landing(self):
        strategy = Strategy(SimpleNamespace(), SimpleNamespace())
        strategy.surface_landing = (0, 64, 0)
        snap = SimpleNamespace(pos=(1.0, 64, 0.5), status={"on_ground": True})

        action = await strategy.approach_over_water(snap, (20, 64, 20))

        self.assertIsNone(action)
        self.assertEqual(strategy.surface_landing, (0, 64, 0))

    async def test_surface_climb_uses_the_same_step_pipeline_for_dig_and_scaffold(self):
        home, toward = (0, 64, 0), (4, 68, 0)
        blocks = {
            (1, 64, 0): "grass_block",
            (1, 65, 0): "air",
            (1, 66, 0): "air",
        }

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": blocks.get(point, "stone" if point[1] < 64 else "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)

        action = await strategy.climb_surface(observer.latest, {}, Counter(), toward)
        self.assertEqual((action.name, action.verify, action.evidence), ("move_to", "move", (1, 65, 0)))

        blocks[(1, 65, 0)] = "dirt"
        probe.invalidate((1, 65, 0))
        action = await strategy.climb_surface(observer.latest, {}, Counter(), toward)
        self.assertEqual((action.name, action.evidence, action.block), ("dig", (1, 65, 0), "dirt"))

        blocks[(1, 65, 0)] = "air"
        blocks[(1, 64, 0)] = "air"
        blocks[(1, 63, 0)] = "air"
        blocks[(0, 63, -1)] = blocks[(0, 63, 1)] = "air"
        blocks[(-1, 63, 0)] = "air"
        blocks[(2, 64, 0)] = "stone"
        probe.invalidate()
        action = await strategy.climb_surface(observer.latest, {}, Counter(cobblestone=1), toward)
        self.assertEqual((action.name, action.verify, action.evidence), ("place", "scaffold", (1, 64, 0)))
        executor = Executor(api, observer, probe, None, strategy)
        self.assertTrue(await executor.precheck(action, observer.latest))

    async def test_surface_climb_exits_a_known_passage_and_replans_a_rejected_step(self):
        lower, home = (-20, 88, 37), (-19, 89, 37)
        exit_step, alternative = (-19, 90, 38), (-18, 90, 37)
        toward = (-19, 97, 42)
        floor = {(x, y - 1, z): "stone" for x, y, z in (lower, home, exit_step, alternative)}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": floor.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe, act=AsyncMock())
        observer = Observer(api)
        status = {"ready": True, "alive": True, "dimension": "overworld", "on_ground": True, "health": 20}
        observer.publish({**status, "pos": stand_position(lower)})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.record_passage_action(move(lower, "进入已核对矿道", purpose="passage_entry"), stand_position(home))
        executor = Executor(api, observer, probe, SimpleNamespace(event=AsyncMock()), strategy)

        known = await strategy.climb_surface(observer.latest, {}, Counter(), toward)
        self.assertEqual((known.name, known.evidence), ("move_to", home))
        self.assertTrue(await executor.precheck(known, observer.latest))

        observer.publish({**status, "pos": stand_position(home)})
        offered = await strategy.climb_surface(observer.latest, {}, Counter(), toward)
        self.assertEqual((offered.name, offered.evidence, offered.route["waypoints"]), ("move_to", exit_step, [exit_step]))
        self.assertNotIn(exit_step, strategy.climb_visited)
        self.assertTrue(await executor.precheck(offered, observer.latest))
        self.assertFalse(await executor.precheck(replace(offered, purpose=""), observer.latest))

        head = (exit_step[0], exit_step[1] + 1, exit_step[2])
        floor[head] = "stone"
        probe.invalidate(head)
        self.assertEqual(await executor.perform(offered, observer.latest, {}, time.monotonic() + 5), "blocked")
        api.act.assert_not_awaited()
        self.assertTrue(probe.edge_deferred(home, exit_step))

        del floor[head]
        new_step = await strategy.climb_surface(observer.latest, {}, Counter(), toward)
        self.assertEqual(new_step.evidence, alternative)
        self.assertTrue(await executor.precheck(new_step, observer.latest))

    def test_elevated_path_failure_requests_a_surface_climb(self):
        strategy = Strategy(SimpleNamespace(), SimpleNamespace())
        action = Action("move_to", {}, "走近原木", "move", evidence=(1, 64, 0),
                        route={"kind": "pathfinder", "target": (4, 68, 0)})

        strategy.note_navigation_failure(action, (0.5, 64, 0.5), "path_not_found")

        self.assertEqual(strategy.climb_target, (4, 68, 0))
        self.assertGreater(strategy.climb_retry_until, time.monotonic())

    async def test_surface_climb_walks_toward_a_wall_when_no_step_is_open(self):
        toward = (4, 68, 0)

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": "stone" if point[1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)

        action = await strategy.climb_surface(observer.latest, {}, Counter(), toward)

        self.assertEqual((action.name, action.verify, action.evidence), ("move_to", "move", (1, 64, 0)))

    async def test_surface_climb_finishes_once_the_high_target_is_in_dig_reach(self):
        strategy = Strategy(SimpleNamespace(), SimpleNamespace())
        observer = Observer(SimpleNamespace(session=1))
        observer.publish({"pos": (0.5, 65, 0.5), "dimension": "overworld", "on_ground": True})
        strategy.climb_target = (1, 68, 0)
        strategy.climb_visited.add((0, 65, 0))

        action = await strategy.climb_surface(observer.latest, {}, Counter(), (1, 68, 0))

        self.assertIsNone(action)
        self.assertIsNone(strategy.climb_target)
        self.assertFalse(strategy.climb_visited)

    async def test_visible_high_wood_requests_a_climb_when_no_stand_is_reachable(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True, continuous_approach=True)
        high_log = (2, 68, 0)

        with (patch.object(probe, "visible", return_value=[("oak_log", high_log)]),
              patch.object(strategy, "wood_descent", return_value=None),
              patch.object(strategy, "move_toward", return_value=None),
              patch.object(strategy, "approach_scouted_wood", return_value=None)):
            action = await strategy.gather(snap, {}, Counter(), "@log")

        self.assertIsNone(action)
        self.assertEqual(strategy.climb_target, high_log)

    async def test_surface_climb_does_not_oscillate_back_along_a_narrow_ledge(self):
        toward = (4, 68, 0)
        ledges = {(-1, 63, 0), (0, 63, 0), (1, 63, 0), (1, 63, 1)}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": "stone" if point in ledges else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)

        first = await strategy.climb_surface(observer.latest, {}, Counter(), toward)
        self.assertEqual(first.evidence, (1, 64, 0))
        observer.publish({"pos": (1.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        second = await strategy.climb_surface(observer.latest, {}, Counter(), toward)

        self.assertIsNotNone(second)
        self.assertNotEqual(second.evidence, (0, 64, 0))

    async def test_surface_climb_opens_a_two_block_wall_from_the_top_down(self):
        toward = (4, 68, 0)
        blocks = {
            (1, 64, 0): "stone",
            (1, 65, 0): "dirt",
            (1, 66, 0): "dirt",
        }

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": blocks.get(point, "stone" if point[1] == 63 else "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)

        upper = await strategy.climb_surface(observer.latest, {}, Counter(), toward)
        self.assertEqual((upper.name, upper.evidence), ("dig", (1, 66, 0)))
        blocks[(1, 66, 0)] = "air"
        probe.invalidate((1, 66, 0))
        lower = await strategy.climb_surface(observer.latest, {}, Counter(), toward)

        self.assertEqual((lower.name, lower.evidence), ("dig", (1, 65, 0)))

    async def test_surface_climb_waits_for_its_pending_edit_instead_of_replanning_lower_ground(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        strategy = Strategy(api, Probe(api))
        strategy.enter(observer.latest)
        strategy.climb_target = (4, 68, 0)
        strategy.climb_retry_until = time.monotonic() + 30

        with (patch.object(strategy, "climb_surface", return_value=None),
              patch.object(strategy, "supplies", return_value=None)):
            candidates = await strategy.candidates(observer.latest, {}, set(), {"minecraft:story/mine_stone": 5})

        self.assertEqual(candidates, [])
        self.assertEqual(strategy.climb_target, (4, 68, 0))
        self.assertEqual(strategy.blocked_reason, "等待上行施工面刷新")

    async def test_surface_climb_searches_from_another_stand_when_its_local_wall_is_exhausted(self):
        toward, staging = (4, 68, 0), (2, 64, 0)
        walking = move(staging, "换一个落脚点寻找上行面")

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)

        with (patch.object(probe, "explore", return_value=staging),
              patch.object(strategy, "explore_action", return_value=walking)):
            action = await strategy.climb_surface(observer.latest, {}, Counter(), toward)

        self.assertEqual((action.summary, action.evidence), ("沿山沟寻找可上行岩壁", staging))
        self.assertNotIn(staging, strategy.climb_visited)

    async def test_surface_climb_can_pillar_up_when_no_side_support_is_available(self):
        toward = (4, 68, 0)

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": "stone" if point == (0, 63, 0) else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)

        action = await strategy.climb_surface(observer.latest, {}, Counter(dirt=1), toward)
        executor = Executor(api, observer, probe, None, strategy)

        self.assertEqual((action.name, action.verify, action.evidence),
                         ("place", "pillar", (0, 64, 0)))
        self.assertTrue(await executor.precheck(action, observer.latest))

    async def test_pillar_jumps_before_placing_and_releases_jump_afterward(self):
        calls = []

        async def observe(name, args):
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        async def act(name, args):
            calls.append((name, args))
            if name == "posture" and args.get("jump"):
                observer.publish({**observer.latest.status, "pos": (0.5, 65.2, 0.5),
                                  "on_ground": False})
                return {"jumping": True}
            return {"placed": args.get("item"), "pos": args.get("pos")}

        api = SimpleNamespace(session=1, observe=observe, act=act)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)
        executor = Executor(api, observer, probe, None, strategy)
        action = Action("place", {"item": "dirt", "pos": [0, 64, 0]},
                        "原地起跳向上垫高", "pillar", "dirt", evidence=(0, 64, 0))

        await executor.perform_pillar(action, observer.latest)

        self.assertEqual([name for name, _ in calls], ["posture", "place", "posture"])
        self.assertEqual(calls[1][1], {"item": "dirt", "pos": [0, 64, 0]})
        self.assertEqual(calls[-1][1], {})

    async def test_tool_fallback_clears_terrain_but_does_not_pretend_to_collect_ore(self):
        point = (1, 65, 0)

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            name = "stone" if tuple(args["pos"]) == point else "air"
            return {"name": name, "diggable": name != "air", "harvest_tool_ok": False}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)

        with (patch.object(strategy, "passage_cut_allowed", return_value=True),
              patch.object(strategy, "safe_ore_face", return_value=True)):
            stone = await strategy.climb_cut(observer.latest, {}, Counter(), point, "stone", "开路")
            coal = await strategy.dry_cut(observer.latest, {}, Counter(), (2, 65, 0),
                                          "coal_ore", "采煤")

        self.assertEqual((stone.name, stone.item, stone.purpose), ("dig", "", "tool_fallback"))
        self.assertTrue(await Executor(api, observer, probe, None, strategy).precheck(stone, observer.latest))
        self.assertIsNone(coal)

    async def test_unconfirmed_stair_edit_is_retried_before_the_general_obstacle_cooldown(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        point = (1, 65, 0)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)
        executor = Executor(api, observer, probe, SimpleNamespace(finish_action=AsyncMock()), strategy)
        action = Action("dig", {"pos": list(point), "collect": True}, "挖开上行台阶",
                        "dig", "dirt", block="dirt", evidence=point, purpose="stair_clearance")
        executor.pending[1] = {"before": {"count": 0, "pos": observer.latest.pos}}

        await executor.finish(1, action, "未确认效果")

        self.assertLessEqual(probe.defer_remaining("dig", point), 3)

    async def test_coal_mining_uses_a_backpack_pick_without_swapping_offhand(self):
        ore = (1, 64, 0)
        air = {(0, 64, 0), (0, 65, 0), (1, 65, 0)}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "coal_ore", "pos": ore}]}
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": "coal_ore" if point == ore else "air" if point in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        wood, iron = {"name": "wooden_pickaxe", "count": 1}, {"name": "iron_pickaxe", "count": 1}

        for held, offhand in ((wood, iron), (iron, wood)):
            with self.subTest(pick=held["name"]):
                action = await strategy.gather(
                    snap, {"held": held, "offhand": offhand}, Counter({held["name"]: 1}), "coal", pick_up=False)
                self.assertEqual((action.name, action.evidence), ("dig", ore))
                self.assertNotIn("tool", action.args)

    async def test_exposed_ore_uses_a_dry_mining_stand_before_opening_a_tunnel(self):
        ore = (8, 64, 0)
        stand = (7, 64, 0)
        _, floor, walls, roofs, cap = MiningPassage.for_ore(stand, ore).layout()
        shell = {floor, *walls, *roofs, *cap}

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": []}
            if name == "find_blocks":
                return {"blocks": [{"name": "iron_ore", "pos": ore}]}
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            if point == ore:
                return {"name": "iron_ore"}
            return {"name": "stone" if point[1] <= 63 or point in shell else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        probe = Probe(api, cube_batch=4)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        with patch.object(strategy, "plan_mining_approach", side_effect=AssertionError("可直达矿面时不应开巷")):
            action = await strategy.gather(observer.latest, {"held": {"name": "stone_pickaxe"}},
                                           Counter(stone_pickaxe=1), "raw_iron")
        self.assertEqual((action.name, action.evidence), ("move_to", stand))
        self.assertIs(action.args["allow_partial"], False)

    async def test_directed_tunnel_skips_a_side_branch_when_the_ore_direction_is_blocked(self):
        async def observe(name, args):
            return {"name": "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 12, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True, "food": 20, "health": 20}, hostiles=())
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        ore = (5, 12, 0)
        with patch.object(probe, "enclosed_mining_step", side_effect=lambda s,p: p == (0, 12, 1)) as checked:
            action = await strategy.tunnel(snap, {"held": {"name": "stone_pickaxe"}},
                                          Counter(stone_pickaxe=1), "raw_iron", toward=ore)
        self.assertIsNone(action)
        self.assertEqual({call.args[1] for call in checked.await_args_list}, {(1, 12, 0)})
        self.assertTrue(probe.deferred("mining_target", ore))

    async def test_same_level_diamond_guides_a_horizontal_branch_above_the_default_depth(self):
        async def observe(name, args):
            pos = tuple(args["pos"])
            return {"name": "air" if pos in {(0, -12, 0), (0, -11, 0)} else "deepslate"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, -12, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True, "food": 20, "health": 20})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        bag = Counter({"torch": 1, "iron_pickaxe": 1})
        action = await strategy.tunnel(snap, {"held": {"name": "iron_pickaxe"}}, bag, "diamond",
                                       toward=(5, -12, 0))
        self.assertEqual((action.name, action.evidence), ("dig", (1, -11, 0)))
        bag = Counter({"oak_log": 1, "oak_planks": 2, "stone_pickaxe": 1})
        action = await strategy.tunnel(snap, {"held": {"name": "stone_pickaxe"}}, bag, "raw_iron",
                                       toward=(5, -12, 0))
        self.assertEqual((action.name, action.evidence, action.args["collect"]), ("dig", (1, -11, 0), False))

    async def test_digging_ordinary_rock_lets_the_api_equip_the_pickaxe(self):
        async def observe(name, args):
            return {"name": "deepslate"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, -12, 0.5), scope=(1, "mock", "overworld", None))
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        bag = Counter({"stone_pickaxe": 1, "iron_pickaxe": 1})
        action = await strategy.dry_cut(snap, {"held": {"name": "torch"}}, bag,
                                        (1, -12, 0), "deepslate", "开凿台阶")
        self.assertEqual((action.name, action.block), ("dig", "deepslate"))

    async def test_low_durability_prepares_a_spare_and_leaves_it_in_the_backpack(self):
        strategy = Strategy(None, Probe(None))
        pick = "iron_pickaxe"
        old = {"name": pick, "count": 1, "slot": 36, "durability_used": 205}
        fresh = {"name": pick, "count": 1, "slot": 37}
        snap = object()
        craft = Action("craft", {"item": pick, "count": 1}, "制作铁镐", "gain", pick)
        with patch.object(strategy, "need", return_value=craft) as need:
            bag = Counter({pick: 1})
            action = await strategy.prepare_spare_pickaxe(snap, {"held": old, "items": [old]}, bag, "diamond")
            self.assertEqual(action.name, "craft")
            need.assert_awaited_once_with(snap, {"held": old, "items": [old]}, bag, pick, 2)

        bag[pick] = 2
        for items in ([old, fresh], [fresh, old]):
            with self.subTest(items=items):
                inventory = {"held": old, "offhand": {"name": "shield"}, "items": items}
                self.assertIsNone(await strategy.prepare_spare_pickaxe(snap, inventory, bag, "diamond"))

    async def test_iron_upgrade_keeps_its_sticks_while_the_stone_pick_can_still_mine(self):
        strategy = Strategy(None, Probe(None))
        old = {"name": "stone_pickaxe", "count": 1, "durability_used": 119}
        inventory = {"held": old, "items": [old]}
        bag = Counter(stone_pickaxe=1, stick=2, iron_ingot=1)
        snap = object()
        craft = Action("craft", {"item": "stone_pickaxe", "count": 1}, "制作石镐", "gain", "stone_pickaxe")
        with patch.object(strategy, "need", return_value=craft) as need:
            self.assertIsNone(await strategy.prepare_spare_pickaxe(snap, inventory, bag, "diamond"))
            need.assert_not_awaited()
            old["durability_used"] = 126
            action = await strategy.prepare_spare_pickaxe(snap, inventory, bag, "diamond")
            self.assertEqual((action.name, action.item), ("craft", "stone_pickaxe"))

    async def test_mining_avoids_a_low_step_above_one_block_of_dry_rock(self):
        blocks = {(1, 52, 0): "water", (1, 53, 0): "stone", (-1, 54, 0): "stone"}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 55, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        action = await strategy.descend(snap, {"held": {"name": "stone_pickaxe"}}, Counter(stone_pickaxe=1))
        self.assertEqual((action.name, action.evidence), ("move_to", (-1, 55, 0)))

    async def test_safe_buried_ore_is_exposed_before_mining_it(self):
        blocks = {(0, 54, 0): "stone", (-1, 53, 0): "stone", (1, 53, 0): "stone",
                  (1, 54, 0): "iron_ore", (1, 55, 0): "stone", (2, 54, 0): "stone",
                  (1, 54, 1): "stone", (1, 54, -1): "stone"}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 55, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, buried_routes=True)
        iron = (1, 54, 0)
        inv, bag = {"held": {"name": "stone_pickaxe"}}, Counter({"stone_pickaxe": 1})
        self.assertFalse(await strategy.safe_ore_face(snap, iron))
        first = await strategy.descend(snap, inv, bag)
        self.assertEqual((first.name, first.evidence), ("dig", (1, 55, 0)))
        blocks.pop((1, 55, 0))
        probe.invalidate()
        second = await strategy.descend(snap, inv, bag)
        self.assertEqual((second.name, second.evidence, second.item), ("dig", iron, "raw_iron"))
        self.assertTrue(second.args["collect"])
        blocks[(1, 54, -1)] = "water"
        probe.invalidate()
        self.assertFalse(await strategy.safe_ore_face(snap, iron))
        alternative = await strategy.descend(snap, inv, bag)
        self.assertEqual((alternative.name, alternative.evidence), ("move_to", (-1, 54, 0)))
        snap.status["in_water"] = True
        self.assertFalse(await strategy.safe_ore_face(snap, iron, exposed=False))

    async def test_mining_detours_on_the_dry_level_without_breaking_the_water_barrier(self):
        blocks = {(1, 53, 0): "water", (1, 54, 0): "andesite", (1, 55, 0): "andesite",
                  (1, 56, 0): "andesite", (1, 57, 0): "andesite"}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 55, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        inv, bag = {"held": {"name": "stone_pickaxe"}}, Counter({"stone_pickaxe": 1})
        for y in (56, 55):
            action = await strategy.descend(snap, inv, bag)
            self.assertEqual((action.name, action.evidence), ("dig", (1, y, 0)))
            blocks.pop((1, y, 0))
            probe.invalidate()
        action = await strategy.descend(snap, inv, bag)
        self.assertEqual((action.name, action.evidence), ("move_to", (1, 55, 0)))
        self.assertEqual(blocks[(1, 54, 0)], "andesite")

    async def test_descending_can_open_a_step_without_mining_the_current_support(self):
        blocks = {(1, 69, 0): "stone", (1, 70, 0): "dirt", (1, 71, 0): "grass_block", (1, 72, 0): "dirt"}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 71, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        inventory, bag = {"held": {"name": "stone_pickaxe"}}, Counter({"stone_pickaxe": 1})
        for y in (72, 71, 70):
            action = await strategy.descend(snap, inventory, bag)
            self.assertEqual((action.name, action.evidence), ("dig", (1, y, 0)))
            blocks.pop((1, y, 0))
            probe.invalidate()
        step = await strategy.descend(snap, inventory, bag)
        self.assertEqual((step.name, step.evidence), ("move_to", (1, 70, 0)))

    async def test_leaf_litter_keeps_a_supported_forest_waypoint_walkable(self):
        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": {70: "grass_block", 71: "leaf_litter", 72: "air"}[args["pos"][1]]}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 71, 0.5), scope=(1, "mock", "overworld", None))
        probe = Probe(api)
        probe.enter(snap)
        self.assertTrue((await probe.floor_check(snap, (1, 71, 0))).safe)

    async def test_wood_approach_uses_a_supported_step_with_one_snow_layer(self):
        stand, log = (1, 65, 0), (2, 68, 0)
        blocks = {
            (0, 63, 0): {"name": "grass_block"},
            (1, 64, 0): {"name": "grass_block"},
            stand: {"name": "snow", "properties": {"layers": "1"}},
            log: {"name": "spruce_log"},
        }

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"pos": log, **blocks[log]}]}
            self.assertEqual(name, "get_block")
            return blocks.get(tuple(args["pos"]), {"name": "air"})

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        executor = Executor(api, observer, probe, None, strategy)

        approach = await strategy.gather(snap, {}, Counter(), "@log", pick_up=False)
        self.assertIsNotNone(approach)
        self.assertEqual((approach.name, approach.evidence), ("move_to", stand))
        self.assertTrue(await executor.precheck(approach, snap))
        climb = await strategy.climb_surface(snap, {}, Counter(dirt=1), log)
        self.assertEqual((climb.name, climb.evidence), ("move_to", stand))

        for block, safe in (
            ({"name": "snow", "properties": {"layers": 1}}, True),
            ({"name": "snow", "properties": {"layers": 2}}, False),
            ({"name": "snow"}, False),
            ({"name": "powder_snow"}, False),
        ):
            with self.subTest(block=block):
                blocks[stand] = block
                probe.invalidate(stand)
                self.assertEqual((await probe.floor_check(snap, stand)).safe, safe)
                self.assertEqual(await executor.precheck(approach, snap), safe)

    async def test_waiting_for_furnace_keeps_the_bot_near_the_input(self):
        async def observe(name, args):
            if name == "get_block":
                return {"name": "air"}
            self.assertEqual((name, args["types"]), ("find_blocks", ["furnace"]))
            return {"blocks": [{"name": "furnace", "pos": [1, 64, 0]}]}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), scope=(1, "mock", "overworld", None),
                               status={"food": 20, "health": 20})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        strategy.enter(snap)
        strategy.furnaces[(1, 64, 0)] = time.monotonic(), {
            "sections": {"input": [{"name": "raw_iron", "count": 1}]}, "info": {"burning": True},
        }
        self.assertEqual(await strategy.candidates(snap, {"items": []}, set(), {}, goal="iron_ingot"), [])
        self.assertEqual(strategy.blocked_reason, "等待熔炉完成熔炼")

    async def test_canopy_descent_requires_clear_column_and_observed_landing(self):
        blocks = {(0, 75, 0): "oak_leaves", (1, 72, 0): "grass_block", (0, 72, 1): "grass_block",
                  (1, 75, 0): "oak_leaves"}

        async def observe(name, args):
            block = blocks.get(tuple(args["pos"]), "air")
            return {"name": block, "properties": {"distance": 2, "persistent": False}}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 76, 0.5), scope=(1, "mock", "overworld", None))
        probe = Probe(api)
        probe.enter(snap)
        self.assertEqual(await probe.canopy_descent(snap), (0, 73, 1))
        blocks[(0, 75, 0)] = "oak_log"
        blocks[(0, 77, 1)] = "oak_leaves"
        probe.invalidate()
        self.assertIsNone(await probe.canopy_descent(snap))
        self.assertEqual(await probe.canopy_descent(snap, obstruction=True), ((0, 77, 1), "oak_leaves"))

    async def test_four_block_canopy_exit_requires_healthy_bot_and_dry_ground(self):
        blocks = {(0, 74, 0): "oak_leaves", (1, 70, 0): "grass_block"}

        async def observe(name, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 75, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True, "health": 20})
        probe = Probe(api)
        probe.enter(snap)
        self.assertIsNone(await probe.canopy_descent(snap))
        self.assertEqual(await probe.canopy_descent(snap, max_drop=4), (1, 71, 0))
        snap.status["health"] = 12
        self.assertIsNone(await probe.canopy_descent(snap, max_drop=4))
        snap.status["health"] = 20
        blocks[(1, 71, 0)] = "water"
        probe.invalidate()
        self.assertIsNone(await probe.canopy_descent(snap, max_drop=4))

    async def test_wood_descent_uses_the_shared_four_block_canopy_limit(self):
        landing = (1, 70, 0)
        snap = SimpleNamespace(pos=(0.5, 75, 0.5), status={"on_ground": True, "health": 20})
        strategy = Strategy(SimpleNamespace(), SimpleNamespace(
            block=AsyncMock(return_value={"name": "oak_leaves"}),
            canopy_descent=AsyncMock(return_value=landing),
        ))

        with patch("mc_harness.strategy.unsafe_destination", return_value=False):
            action = await strategy.wood_descent(snap, cell(snap.pos))

        self.assertEqual((action.name, action.evidence), ("move_to", landing))
        strategy.probe.canopy_descent.assert_awaited_once_with(snap, max_drop=4)

    async def test_exploration_prefers_a_supported_step_down_over_a_flat_walk(self):
        blocks = {(0, 63, 0): "grass_block", (1, 63, 0): "stone", (-1, 62, 0): "dirt"}

        async def observe(name, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), scope=(1, "mock", "overworld", None))
        probe = Probe(api)
        probe.enter(snap)
        self.assertEqual(await probe.explore(snap), (-1, 63, 0))
        blocks[(-1, 63, 0)] = "water"
        probe.invalidate()
        self.assertEqual(await probe.explore(snap), (1, 64, 0))

    async def test_exploration_can_choose_adjacent_cell_near_an_edge(self):
        async def observe(name, args):
            return {"name": "stone" if tuple(args["pos"]) == (11, 63, 0) else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(10.9, 64, 0.5), scope=(1, "mock", "overworld", None))
        probe = Probe(api)
        probe.enter(snap)

        self.assertFalse(probe.waypoint_available(snap, (10, 64, 0)))
        self.assertEqual(await probe.explore(snap), (11, 64, 0))

    async def test_flat_exploration_links_checked_waypoints_and_stops_at_obstruction(self):
        filled = {(x, 63, 0): "stone" for x in range(9)}
        filled[(5, 64, 0)] = "stone"

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": filled.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, continuous_approach=True)
        point = await probe.explore(snap)
        action = await strategy.explore_action(snap, point)
        self.assertEqual(action.evidence, (4, 64, 0))
        self.assertEqual(action.route["waypoints"], [(x, 64, 0) for x in range(1, 5)])

    async def test_move_receipt_does_not_verify_an_unchanged_position(self):
        status = {"ready": True, "alive": True, "pos": [114.5, 75, -123.6], "on_ground": True}

        async def observe(name):
            self.fail(f"应复用观察通道的状态：{name}")

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api, clock=lambda: 1)
        observer.publish(status, 0)
        snap = observer.latest
        executor = Executor(api, observer, None, None, None)
        action = move((114, 75, -123), "走近资源")
        before = {"pos": tuple(status["pos"])}
        self.assertEqual((action.args["x"], action.args["z"]), (114.5, -122.5))
        self.assertEqual(action.args["range"], 0.3)
        self.assertEqual(action.args["timeout"], 5000)
        self.assertIs(action.args["allow_partial"], False)
        self.assertFalse(await executor.verify(action, before, {}, snap, 0))
        check = asyncio.create_task(executor.verify(action, before, {}, snap, 1))
        await asyncio.sleep(0)
        self.assertFalse(check.done())
        self.assertTrue(observer.wake_status.is_set())
        status["pos"] = [114.5, 75, -122.5]
        observer.publish(status, 1)
        self.assertTrue(await check)

    async def test_move_to_confirms_only_a_grounded_arrival_in_the_target_cell(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api, clock=lambda: 1)
        status = {"ready": True, "alive": True, "server": "mock", "on_ground": True}
        observer.publish({**status, "pos": [0.5, 64, 0.5]})
        snap = observer.latest
        executor = Executor(api, observer, None, None, None)
        before = {"pos": snap.pos, "server": "mock"}
        action = move((1, 63, 0), "走下台阶")
        receipt = {"pos": [1.5, 63, 0.5], "dist": 0}

        for pos, on_ground, expected in (
            ([1.5, 64, 0.5], True, False),
            ([1.5, 63.2, 0.5], False, False),
            ([1.5, 63, 0.5], True, True),
        ):
            with self.subTest(pos=pos, on_ground=on_ground):
                observer.publish({**status, "pos": pos, "on_ground": on_ground})
                self.assertIs(await executor.verify(action, before, receipt, snap), expected)
        self.assertFalse(await executor.verify(action, {**before, "server": "other"}, receipt, snap))

    async def test_resume_reconciles_legacy_move_with_exploration_fields(self):
        api = SimpleNamespace(session=2, stop=AsyncMock(return_value={"released": True}))
        observer = Observer(api, clock=lambda: 1)
        arrival = (1, 64, 0)
        observer.publish({"server": "mock", "dimension": "overworld", "ready": True, "alive": True,
                          "on_ground": True, "pos": stand_position(arrival)})
        snap = observer.latest
        action = move(arrival, "循有支撑的低处入口探路").serialize()
        action.pop("purpose")
        action.update(mine_entrance=True, mine_return_from=[])

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "runtime.sqlite3", "legacy")
            await journal.initialize()
            await journal.start_action({"action": action, "before": {
                "server": "mock", "dimension": "overworld", "pos": (0.5, 64, 0.5), "count": 0,
            }})
            probe = Probe(api)
            probe.enter(snap)
            strategy = Strategy(api, probe)
            executor = Executor(api, observer, probe, journal, strategy)
            await executor.load()
            await executor.reconcile(snap)

            self.assertEqual(await journal.pending_actions(), [])
            record, = (entry for entry in await journal.export() if entry["类型"] == "动作")
            self.assertEqual(record["结果"]["状态"], "已确认")
            self.assertIs(record["意图"]["action"]["mine_entrance"], True)
            self.assertIn(arrival, probe.visited_stands)
            self.assertFalse(strategy.passage_rooms)
            api.stop.assert_awaited_once()

    async def test_pending_dig_is_discarded_after_switching_servers(self):
        api = SimpleNamespace(session=2)
        observer = Observer(api)
        observer.publish({"server": "new", "dimension": "overworld", "ready": True, "busy": "move_to",
                          "alive": True, "pos": [0.5, 64, 0.5]})
        executor = Executor(api, observer, Probe(api), None, None)
        snap = observer.latest
        action = Action("dig", {}, "采铁", "break_ore", "raw_iron", block="iron_ore", evidence=(1, 64, 0))
        executor.pending[1] = {"action": action.serialize(), "before": {
            "server": "old", "dimension": snap.scope[2], "death": snap.scope[3],
        }}
        with (patch.object(executor, "finish") as finish,
              patch.object(executor, "verify", return_value=True) as verify,
              patch.object(executor, "interrupt", return_value=True) as interrupt):
            await executor.reconcile(snap)
        finish.assert_awaited_once_with(1, action, "世界变化后重新规划")
        verify.assert_not_awaited()
        interrupt.assert_not_awaited()

    async def test_pending_dig_replans_after_block_state_remains_unavailable(self):
        home, target = (0, 64, 0), (1, 64, 0)
        api = SimpleNamespace(session=1, stop=AsyncMock(return_value={"released": True}),
                              observe=AsyncMock(side_effect=GameError("transport_error")))
        observer = Observer(api)
        observer.publish({"server": "mock", "dimension": "overworld", "ready": True,
                          "alive": True, "on_ground": True, "pos": stand_position(home)})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        step = MiningPassage(home, target)
        strategy.mining_passage = step
        action = Action("dig", {"pos": target, "collect": False}, "开出封闭矿道的通行空间", "dig",
                        block="deepslate", evidence=target, purpose="passage_clearance",
                        route={"origin": home, "landing": target, "target": target, "kind": "passage"})

        async def stalled_observation(*_):
            await asyncio.Event().wait()

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "runtime.sqlite3", "recheck")
            await journal.initialize()
            ident = await journal.start_action({"action": action.serialize(),
                                                "before": {"pos": stand_position(home), "count": 0}})
            executor = Executor(api, observer, probe, journal, strategy)
            await executor.load()
            await executor.reconcile(snap)

            self.assertIn(ident, executor.pending)
            self.assertEqual(len(await journal.pending_actions()), 1)
            self.assertEqual(strategy.mining_passage, step)

            api.observe = AsyncMock(side_effect=stalled_observation)
            executor.recovery_started[ident] = time.monotonic()
            with patch("mc_harness.execution.PENDING_RECHECK_TIMEOUT", 0.05):
                await asyncio.wait_for(executor.reconcile(snap), 1)

            self.assertFalse(executor.pending)
            self.assertFalse(executor.recovery_started)
            self.assertEqual(await journal.pending_actions(), [])
            self.assertIsNone(strategy.mining_passage)
            self.assertTrue(probe.edge_deferred(home, target, "passage"))
            api.stop.assert_awaited_once()
            api.observe.assert_awaited_once_with("get_block", {"pos": list(target)})
            record, = (entry for entry in await journal.export() if entry["类型"] == "动作")
            self.assertEqual(record["结果"]["状态"], "中断后未确认效果")
            self.assertEqual(record["结果"]["原因"], "核对超时")

    async def test_pending_legacy_spare_pick_swap_is_settled_on_resume(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"server": "test", "dimension": "overworld", "ready": True, "busy": None,
                          "alive": True, "pos": [0.5, 64, 0.5]})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        journal = SimpleNamespace(finish_action=AsyncMock())
        executor = Executor(api, observer, probe, journal, Strategy(api, probe))
        action = Action("equip", {"item": "iron_pickaxe", "slot": "off-hand"}, "暂存备用镐",
                        "stash_spare_pick", "iron_pickaxe")
        executor.pending[1] = {"action": action.serialize(), "before": {
            "server": snap.scope[1], "dimension": snap.scope[2], "death": snap.scope[3],
        }}
        executor.recovery_started[1] = time.monotonic() - 2

        await executor.reconcile(snap)

        self.assertFalse(executor.pending)
        self.assertEqual(journal.finish_action.await_args.args[1]["状态"], "中断后未确认效果")

    async def test_move_failure_invalidates_stale_terrain_and_defers_by_cause(self):
        cases = (
            ("path_not_found", {}, False, 30),
            ("path_not_found", {"target_solid": True}, True, 30),
            ("path_not_found", {"target_unloaded": True}, True, 1),
            ("timeout", {"target_unloaded": True}, True, 1),
        )
        for code, details, refresh, cooldown in cases:
            with self.subTest(code=code, details=details):
                async def act(name, args):
                    raise GameError(code, details={**details, "dist_left": 1})

                api = SimpleNamespace(session=1, act=act)
                observer = Observer(api)
                observer.publish({"ready": True, "alive": True, "pos": [0.5, 64, 0.5], "on_ground": True})
                snap = observer.latest
                probe = Probe(api)
                probe.enter(snap)
                point = (1, 64, 0)
                probe.cache[snap.scope, point] = time.monotonic(), {"name": "air"}
                with tempfile.TemporaryDirectory() as directory:
                    journal = Journal(Path(directory) / "test.sqlite3", "寻路失败")
                    await journal.initialize()
                    executor = Executor(api, observer, probe, journal, Strategy(api, probe))
                    with (patch.object(executor, "can_send", return_value=True),
                          patch.object(executor, "precheck", return_value=True),
                          patch.object(journal, "trace", wraps=journal.trace) as trace):
                        result = await executor.perform(move(point, "走近石料"), snap, {}, time.monotonic() + 3)
                    trace.assert_any_call("移动回执", 编号=1, dist_left=1, **details)
                self.assertEqual(result, "failed")
                self.assertEqual((snap.scope, point) not in probe.cache, refresh)
                self.assertAlmostEqual(probe.defer_remaining("move_to", point), cooldown, delta=0.5)

    async def test_stationary_move_failure_remains_excluded_after_the_short_cooldown(self):
        status = {"ready": True, "alive": True, "pos": [0.5, 65, 0.5], "on_ground": True}

        async def act(name, args):
            return {"pos": status["pos"]}

        api = SimpleNamespace(session=1, act=act)
        observer = Observer(api)
        observer.publish(status)
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        point = (1, 65, 0)
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "卡点")
            await journal.initialize()
            executor = Executor(api, observer, probe, journal, Strategy(api, probe))
            with (patch.object(executor, "can_send", return_value=True),
                  patch.object(executor, "precheck", return_value=True),
                  patch.object(observer, "status_after", return_value=status)):
                outcome = await executor.perform(move(point, "走近石料"), snap, {}, time.monotonic() + 3)
            self.assertEqual(outcome, "failed")
        probe.failed.clear()
        self.assertFalse(probe.waypoint_available(snap, point))
        probe.clear_stalled_moves()
        self.assertTrue(probe.waypoint_available(snap, point))

    async def test_inventory_snapshot_is_shared_until_an_action_changes_it(self):
        requests = 0

        async def observe(name):
            nonlocal requests
            self.assertEqual(name, "inventory")
            requests += 1
            return {"items": [{"name": "raw_iron", "count": requests}]}

        observer = Observer(SimpleNamespace(session=1, observe=observe))
        observer.publish({"ready": True, "alive": True, "pos": [0, 64, 0]})
        first = await observer.inventory(observer.latest)
        self.assertIs(await observer.inventory(observer.latest), first)
        observer.invalidate_inventory()
        second = await observer.inventory(observer.latest)
        self.assertEqual((requests, second["items"][0]["count"]), (2, 2))

    async def test_smelt_clears_a_dry_furnace_nook_when_no_placement_is_open(self):
        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            point = tuple(args["pos"])
            return {"name": "air" if point in {(0, 64, 0), (0, 65, 0)} else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        bag = Counter({"raw_iron": 1, "coal": 1, "furnace": 1, "stone_pickaxe": 1})
        action = await Strategy(api, probe).smelt(snap, {"held": {"name": "stone_pickaxe"}},
                                                   bag, "iron_ingot", 1, ())
        self.assertEqual((action.name, action.summary), ("dig", "开凿干燥的熔炉位"))

    async def test_workbench_placement_keeps_the_walked_retreat_open(self):
        air = {(x, y, 0) for x in (-1, 0, 1) for y in (64, 65)}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            return {"name": "air" if tuple(args["pos"]) in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        probe.walked.append((-1, 64, 0))
        action = await Strategy(api, probe).station(snap, {}, Counter(crafting_table=1), "crafting_table")
        self.assertEqual((action.name, action.evidence), ("place", (1, 64, 0)))

    async def test_workstations_leave_cleared_treads_and_known_paths_open(self):
        home, tread = (0, 64, 0), (1, 63, 0)
        walked, planned, nook = (-1, 64, 0), (0, 64, -1), (0, 64, 1)
        open_cells = {home, (0, 65, 0), tread, (1, 64, 0), (1, 65, 0),
                      walked, (-1, 65, 0), planned, (0, 65, -1), nook}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            return {"name": "air" if tuple(args["pos"]) in open_cells else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "on_ground": True, "pos": stand_position(home)})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        probe.visited_stands.add(walked)
        strategy = Strategy(api, probe)
        strategy.mining_passage = MiningPassage(home, planned)
        executor = Executor(api, observer, probe, None, strategy)

        for item in ("crafting_table", "furnace"):
            action = await strategy.station(snap, {}, Counter({item: 1}), item)
            self.assertEqual((action.name, action.evidence), ("place", nook))
            self.assertTrue(await executor.precheck(action, snap))
            for point in (walked, planned, tread):
                obsolete = replace(action, evidence=point, args={**action.args, "pos": list(point)})
                self.assertFalse(await executor.precheck(obsolete, snap))

    async def test_workbench_uses_an_exposed_side_under_the_roof_of_its_nook(self):
        home, nook = (0, 58, 0), (0, 58, 1)
        air = {home, (0, 59, 0), nook}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            point = tuple(args["pos"])
            return {"name": "air" if point in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "on_ground": True, "pos": stand_position(home)})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)

        self.assertFalse(await probe.clear_mining_face(snap, nook))
        action = await strategy.station(snap, {}, Counter(crafting_table=1), "crafting_table")
        self.assertEqual((action.name, action.evidence), ("place", nook))
        executor = Executor(api, observer, probe, None, strategy)
        self.assertTrue(await executor.precheck(action, snap))
        craft = Action("craft", {"item": "stone_pickaxe"}, "制作石镐", "gain", "stone_pickaxe", evidence=nook)
        self.assertTrue(await executor.precheck(craft, snap))

    async def test_mineral_drops_are_queued_and_collected_before_adjacent_ore(self):
        first, second = (1, 63, 0), (2, 63, 0)
        strategy = Strategy(SimpleNamespace(), SimpleNamespace())
        first_action = strategy.dig_action(first, "diamond_ore", "diamond", "采钻石")
        second_action = strategy.dig_action(second, "diamond_ore", "diamond", "采钻石")
        strategy.record_mined_drop(first_action, 0)
        strategy.record_mined_drop(second_action, 0)
        pickup = Action("move_to", {}, "拾取钻石", "gain", "diamond", evidence=second)

        async def collect(snap, item, *, near=None):
            self.assertEqual(item, "diamond")
            return pickup if near == second else None

        with patch.object(strategy, "pickup", collect):
            action, waiting = await strategy.recover_mined_drops(
                SimpleNamespace(), Counter(diamond=1))

        self.assertIs(action, pickup)
        self.assertFalse(waiting)
        self.assertEqual([entry[1] for entry in strategy.mined_drops], [second])

    async def test_reuses_a_confirmed_workbench_missed_by_scan_before_placing_another(self):
        home, corner, stand, table = (0, 64, 0), (0, 64, 1), (1, 64, 1), (3, 64, 0)
        wall = (1, 65, 0)

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            point = tuple(args["pos"])
            block = "crafting_table" if point == table else "stone" if point == wall or point[1] == 63 else "air"
            return {"name": block}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"dimension": "overworld", "on_ground": True}
        observer.publish({**status, "pos": list(stand_position(home))})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.record_passage_action(move(corner, "进入矿道", purpose="passage_entry"), stand_position(home))
        strategy.record_passage_action(move(stand, "进入矿道", purpose="passage_entry"), stand_position(corner))
        strategy.record_station_action(Action("place", {}, "", "place", "crafting_table", evidence=table))
        bag = Counter(crafting_table=1, iron_ingot=3, stick=2)

        self.assertFalse(await strategy.work_block_reachable(snap, table))
        action = await strategy.need(snap, {}, bag, "iron_pickaxe", 1)
        self.assertEqual((action.name, action.evidence), ("move_to", corner))
        self.assertTrue(await Executor(api, observer, probe, None, strategy).precheck(action, snap))
        observer.publish({**status, "pos": list(stand_position(stand))})
        action = await strategy.need(observer.latest, {}, bag, "iron_pickaxe", 1)
        self.assertEqual((action.name, action.evidence), ("craft", table))

    async def test_does_not_make_or_place_another_workbench_when_its_first_is_blocked(self):
        table = (13, 64, 0)
        block_at_table = "crafting_table"

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            if name == "get_entities":
                return {"entities": []}
            return {"name": block_at_table if tuple(args["pos"]) == table else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "on_ground": True, "pos": [0.5, 64, 0.5]})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        strategy.enter(snap)
        strategy.record_station_action(Action("place", {}, "", "place", "crafting_table", evidence=table))
        probe.defer("approach", table)
        bag = Counter(iron_ingot=3, stick=2, oak_planks=4)
        self.assertIsNone(await strategy.need(snap, {}, bag, "iron_pickaxe", 1))
        self.assertIsNone(await strategy.need(snap, {}, bag | Counter(crafting_table=1), "iron_pickaxe", 1))

        block_at_table = "air"
        action = await strategy.need(snap, {}, bag, "iron_pickaxe", 1)
        self.assertEqual((action.name, action.item), ("craft", "crafting_table"))

    async def test_workstations_share_approach_and_recovery_after_retreat(self):
        station = (0, 64, 1)
        origin = (0, 64, 0)
        retreat = (8, 64, 0)
        routes = {}
        for name, goal in (("crafting_table", "diamond_boots"), ("furnace", "iron_ingot")):
            with self.subTest(station=name), tempfile.TemporaryDirectory() as directory:
                world = DemoWorld()
                world.blocks = {}
                world.pos = list(stand_position(origin))
                world.bag.update({name: 1, "stone_pickaxe": 1, "diamond": 4})
                if name == "furnace":
                    world.output[goal] = 1
                journal = Journal(Path(directory) / "runtime.sqlite3", "工作站")
                await journal.initialize()
                transport = httpx.MockTransport(world)
                async with GameClient("http://demo/api/v1", "demo", "demo", transport=transport) as api:
                    await api.login()
                    observer = Observer(api, interval=0.01)
                    observer.publish(await api.observe("status"))
                    polling = asyncio.create_task(observer.status_loop())
                    try:
                        probe = Probe(api)
                        probe.enter(observer.latest)
                        strategy = Strategy(api, probe, enclosed_mining=True)
                        executor = Executor(api, observer, probe, journal, strategy)
                        await executor.restore_confirmed_state(observer.latest)

                        async def perform(action):
                            return await executor.perform(action, observer.latest, await api.observe("inventory"),
                                                          time.monotonic() + 10)

                        placement = Action("place", {"pos": list(station), "item": name}, "放置工作站",
                                           "place", name, evidence=station)
                        self.assertEqual(await perform(placement), "success")
                        self.assertEqual(await perform(move(retreat, "紧急撤离", emergency=True)), "success")

                        await api.logout()
                        await api.login()
                        observer.publish(await api.observe("status"))
                        probe = Probe(api)
                        probe.enter(observer.latest)
                        strategy = Strategy(api, probe, enclosed_mining=True)
                        executor = Executor(api, observer, probe, journal, strategy)
                        await executor.restore_confirmed_state(observer.latest)
                        self.assertEqual(strategy.placed_stations[station], name)
                        self.assertEqual(strategy.station_stands[station], origin)

                        movements = []
                        for _ in range(16):
                            if world.bag[goal]:
                                break
                            snap = observer.latest
                            inventory = await api.observe("inventory")
                            candidates = await strategy.candidates(snap, inventory, set(), {}, goal=goal,
                                                                    allow_supplies=False)
                            self.assertTrue(candidates, strategy.blocked_reason)
                            action = candidates[0].action
                            if action.name == "move_to":
                                self.assertEqual(tuple(action.route["target"]), station)
                                movements.append(action.evidence)
                            self.assertEqual(await perform(action), "success")
                        self.assertTrue(movements)
                        routes[name] = movements
                        self.assertEqual(world.bag[goal], 1)

                        inventory = await api.observe("inventory")
                        reclaim = await strategy.reclaim_station(observer.latest, inventory, finishing=True)
                        self.assertEqual((reclaim.name, reclaim.item, reclaim.evidence), ("dig", name, station))
                        self.assertEqual(await perform(reclaim), "success")
                        self.assertEqual(world.bag[name], 1)
                    finally:
                        polling.cancel()
                        await asyncio.gather(polling, return_exceptions=True)

        self.assertEqual(routes["crafting_table"], routes["furnace"])

    async def test_goal_in_mine_finishes_at_the_recorded_entrance_after_restart(self):
        stands = ((0, 75, 0), *((x, 75 - x, 0) for x in range(1, 15)),
                  *((14, 61 - z, z) for z in range(1, 15)))
        entrance, bottom = stands[0], stands[-1]
        table = (bottom[0] + 1, bottom[1], bottom[2])
        world = DemoWorld()
        world.blocks = {(x, y + height, z): "air" for x, y, z in stands for height in range(4)}
        world.blocks.update({(x, y - 1, z): "stone" for x, y, z in stands})
        world.blocks[table] = "crafting_table"
        world.blocks[(entrance[0], entrance[1] + 16, entrance[2])] = "stone"
        world.pos = list(stand_position(entrance))
        world.bag["diamond"] = 4
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "runtime.sqlite3", "mine-exit")
            await journal.initialize()
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(world)) as api:
                await api.login()
                observer = Observer(api, interval=0.01)
                observer.publish(await api.observe("status"))
                polling = asyncio.create_task(observer.status_loop())
                try:
                    snap = observer.latest
                    probe = Probe(api)
                    probe.enter(snap)
                    strategy = Strategy(api, probe, enclosed_mining=True)
                    strategy.enter(snap)
                    executor = Executor(api, observer, probe, journal, strategy)
                    for origin, stand in zip(stands, stands[1:]):
                        action = move(stand, "下矿", purpose="mine_descent" if origin == entrance else "")
                        self.assertEqual(await executor.perform(action, observer.latest, {},
                                                                time.monotonic() + 12), "success")
                    self.assertEqual(strategy.mine_exit.entrance, entrance)
                    self.assertEqual(strategy.mine_exit.distances(entrance)[bottom], len(stands) - 1)
                    protected_floor = (stands[2][0], stands[2][1] - 1, stands[2][2])
                    self.assertIn(protected_floor, strategy.mine_exit.protected)
                finally:
                    polling.cancel()
                    await asyncio.gather(polling, return_exceptions=True)
                    await api.logout()

                runtime = Runtime(api, Observer(api, interval=0.01), Probe(api), journal,
                                  goal="diamond_boots", logger=None)
                first_step = asyncio.Event()
                perform = runtime.executor.perform

                async def stop_after_first_return(action, *args, **kwargs):
                    result = await perform(action, *args, **kwargs)
                    if action.purpose == "mine_exit" and result == "success":
                        first_step.set()
                        await asyncio.Future()
                    return result

                start, finish = time.time(), time.time() + 75
                with patch.object(runtime.executor, "perform", side_effect=stop_after_first_return):
                    running = asyncio.create_task(runtime.run(start, finish))
                    try:
                        await asyncio.wait_for(first_step.wait(), 18)
                        self.assertEqual(world.bag["diamond_boots"], 1)
                        self.assertEqual(cell(world.pos), stands[-2])
                        request = await journal.pending_mine_return()
                        self.assertEqual(tuple(request["entrance"]), entrance)
                        self.assertEqual(request["outcome"], "目标完成")
                    finally:
                        running.cancel()
                        await asyncio.gather(running, return_exceptions=True)

                resumed = Runtime(api, Observer(api, interval=0.01), Probe(api), journal,
                                  goal="diamond_boots", logger=None)
                self.assertEqual(await resumed.run(start, finish), "目标完成")
                self.assertEqual(cell(world.pos), entrance)
                self.assertIsNone(await journal.pending_mine_return())
                all_moves = [cell((args["x"], args["y"], args["z"])) for name, args in world.calls
                             if name == "move_to"]
                self.assertEqual(all_moves, [*stands[1:], *reversed(stands[:-1])])

    async def test_mine_entrance_uses_the_first_downward_step_under_cover(self):
        home, lower, next_step = (-22, 63, 26), (-21, 62, 26), (-20, 61, 26)
        blocks = {
            (-22, 62, 26): {"name": "grass_block"},
            (-21, 61, 26): {"name": "stone"},
            (-20, 60, 26): {"name": "stone"},
            (-22, 65, 26): {"name": "stone"},
            home: {"name": "snow", "properties": {"layers": 2}},
        }

        async def observe(_, args):
            return blocks.get(tuple(args["pos"]), {"name": "air"})

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=stand_position(home), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        mine = Strategy(api, probe).mine_exit
        action = move(lower, "下矿", purpose="mine_descent")
        approach = replace(action, purpose="mine_approach")
        self.assertIsNone(await mine.entrance_for(probe, snap, approach))
        blocks[(-21, 65, 26)] = {"name": "stone"}
        self.assertEqual(await mine.entrance_for(probe, snap, approach), home)

        entrance = await mine.entrance_for(probe, snap, action)
        self.assertEqual(entrance, home)
        self.assertIsNone(mine.entrance)
        mine.record(action, home, entrance)
        self.assertEqual(mine.entrance, home)
        self.assertIn((-21, 61, 26), mine.protected)
        next_descent = move(next_step, "继续下矿", purpose="mine_descent")
        snap.pos = stand_position(lower)
        self.assertIsNone(await mine.entrance_for(probe, snap, next_descent))
        mine.record(next_descent, lower)
        self.assertEqual(mine.distances(home)[next_step], 2)

    async def test_mine_return_can_take_another_confirmed_branch_when_the_shortest_step_is_blocked(self):
        entrance, direct, bottom = (0, 70, 0), (1, 70, 0), (2, 69, 0)
        detour = ((0, 70, 1), (1, 70, 1), (2, 69, 1))
        stands = (entrance, direct, bottom, *detour)
        blocks = {(x, y - 1, z): "stone" for x, y, z in stands}

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(bottom), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        strategy.mine_exit.record(move(direct, "下矿"), entrance, entrance)
        strategy.mine_exit.record(move(bottom, "下矿"), direct)
        for origin, stand in zip((entrance, *detour), (*detour, bottom)):
            strategy.mine_exit.record(move(stand, "走过矿道"), origin)

        first = await strategy.return_to_mine_entrance(snap)
        self.assertEqual((first.evidence, first.route["goal"]), (direct, entrance))
        blocks[direct] = "stone"
        alternate = await strategy.return_to_mine_entrance(snap)
        self.assertEqual((alternate.evidence, alternate.route["goal"]), (detour[-1], entrance))

    async def test_direct_mine_return_retries_only_after_a_timeout_at_a_new_stand(self):
        entrance, middle, previous, home = ((x, 70, 0) for x in range(4))
        cases = (
            ("arrives", ((middle, "timeout"), (entrance, None))),
            ("stationary", ((home, "timeout"),)),
            ("revisited", ((middle, "timeout"), (home, "timeout"))),
            ("no_path", ((home, "path_not_found"),)),
        )
        for scenario, stops in cases:
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as directory:
                remaining = iter(stops)
                requests = []

                def publish(stand):
                    observer.publish({"ready": True, "alive": True, "busy": None, "on_ground": True,
                                      "pos": stand_position(stand), "dimension": "overworld"})

                async def observe(name, args):
                    self.assertEqual(name, "get_block")
                    return {"name": "stone" if args["pos"][1] == 69 else "air"}

                async def act(name, args):
                    requests.append((name, args))
                    stand, error = next(remaining)
                    publish(stand)
                    if error:
                        raise GameError(error, details={"pos": stand_position(stand)})
                    return {"pos": stand_position(stand)}

                async def fresh_status(scope, stamp):
                    observer.publish(observer.latest.status)
                    return observer.latest.status

                api = SimpleNamespace(session=1, observe=observe, act=act, stop=AsyncMock(return_value={"released": True}))
                observer = Observer(api)
                publish(home)
                probe = Probe(api)
                probe.enter(observer.latest)
                strategy = Strategy(api, probe, enclosed_mining=True)
                mine = strategy.mine_exit
                mine.record(move(middle, "下矿", purpose="mine_descent"), entrance, entrance)
                mine.record(move(previous, "下矿"), middle)
                mine.record(move(home, "下矿"), previous)
                strategy.passage_rooms.update(mine.links)
                journal = Journal(Path(directory) / "runtime.sqlite3", "mine-exit")
                await journal.initialize()
                executor = Executor(api, observer, probe, journal, strategy)

                with patch.object(observer, "status_after", side_effect=fresh_status):
                    for _, error in stops:
                        snap = observer.latest
                        action = await strategy.return_to_mine_entrance(snap, direct=True)
                        self.assertEqual((action.purpose, action.evidence), (MINE_EXIT_DIRECT, entrance))
                        self.assertEqual((action.args["range"], action.args["allow_partial"], action.args["timeout"]),
                                         (0, False, 60_000))
                        deadline = time.monotonic() + 70
                        result = await executor.perform(action, snap, {}, deadline)
                        if error == "timeout":
                            self.assertEqual(result, "pending")
                            before = len(requests)
                            self.assertEqual(await executor.perform(action, observer.latest, {}, deadline), "skipped")
                            self.assertEqual(len(requests), before)
                            executor._next_stop = 0
                            await executor.reconcile(observer.latest)
                            self.assertTrue(executor.pending)
                            ident = next(iter(executor.pending))
                            executor.recovery_started[ident] -= 2
                            await executor.reconcile(observer.latest)
                            self.assertFalse(executor.pending)
                        else:
                            self.assertEqual(result, "blocked" if error else "success")

                action = await strategy.return_to_mine_entrance(observer.latest, direct=True)
                self.assertEqual(len(requests), len(stops))
                self.assertEqual(api.stop.await_count, sum(error == "timeout" for _, error in stops))
                if scenario == "arrives":
                    self.assertIsNone(action)
                    self.assertFalse(mine.direct_return_origins)
                else:
                    self.assertEqual((action.purpose, action.evidence, action.route["goal"]),
                                     ("mine_exit", previous, entrance))
                    self.assertFalse(probe.deferred("move_to", entrance))

    async def test_mine_return_reaches_and_rechecks_an_unrecorded_step_between_known_stands(self):
        entrance, upper, lower, home = (0, 70, 0), (1, 70, 0), (2, 69, 0), (3, 69, 0)
        blocks = {(x, y - 1, z): "stone" for x, y, z in (entrance, upper, lower, home)}

        async def observe(_, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        probe = Probe(api)
        strategy = Strategy(api, probe, enclosed_mining=True)
        executor = Executor(api, observer, probe, None, strategy)
        mine = strategy.mine_exit

        def at(point):
            observer.publish({"pos": stand_position(point), "dimension": "overworld", "on_ground": True})
            snap = observer.latest
            probe.enter(snap)
            return snap

        snap = at(home)
        mine.record(move(upper, "进入矿道"), entrance, entrance=entrance)
        mine.record(move(home, "继续矿道"), lower)
        strategy.passage_rooms.update(mine.links)
        self.assertNotIn(home, mine.distances(entrance))
        approach = await strategy.return_to_mine_entrance(snap)
        self.assertEqual((approach.name, approach.evidence), ("move_to", lower))

        snap = at(lower)
        crossing = await strategy.return_to_mine_entrance(snap)
        self.assertEqual((crossing.name, crossing.evidence, crossing.purpose), ("move_to", upper, "mine_exit"))
        self.assertNotIn(upper, mine.links[lower])
        self.assertTrue(await executor.precheck(crossing, snap))
        blocks[(lower[0], lower[1] - 1, lower[2])] = "water"
        self.assertFalse(await executor.precheck(crossing, snap))
        self.assertIsNone(await strategy.return_to_mine_entrance(snap))

    async def test_short_mine_retreat_uses_recorded_steps_without_an_entrance_and_resumes_after_reconnect(self):
        safe, turn, dead_end, flooded = (0, 20, 0), (1, 21, 0), (2, 20, 0), (2, 20, 1)
        world = DemoWorld()
        world.pos = list(stand_position(safe))
        world.blocks = {(x, y - 1, z): "stone" for x, y, z in (safe, turn, dead_end, flooded)}
        delay_landing = False

        async def respond(request):
            result = await world(request)
            if delay_landing and request.url.path.endswith("/status") and cell(world.pos) == safe:
                x, y, z = world.pos
                return world.ok(**(result.json()["result"] | {"pos": [x, y + 1, z]}))
            return result

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "runtime.sqlite3", "short-mine-retreat")
            await journal.initialize()
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(respond)) as api:
                await api.login()
                observer = Observer(api, interval=0.01)
                observer.publish(await api.observe("status"))
                polling = asyncio.create_task(observer.status_loop())
                try:
                    probe = Probe(api)
                    probe.enter(observer.latest)
                    strategy = Strategy(api, probe, enclosed_mining=True)
                    strategy.enter(observer.latest)
                    executor = Executor(api, observer, probe, journal, strategy)

                    async def perform(executor, action):
                        return await executor.perform(action, observer.latest, {}, time.monotonic() + 10)

                    for stand in (turn, dead_end, flooded, dead_end):
                        action = move(stand, "经过已检查的矿道", purpose="mine_approach" if stand == turn else "")
                        self.assertEqual(await perform(executor, action), "success")
                    self.assertIsNone(strategy.mine_exit.entrance)
                    self.assertEqual(strategy.mine_exit.distances(safe)[dead_end], 2)
                    world.blocks[flooded] = "water"
                    probe.walked.extend((safe, flooded, dead_end))

                    legacy_probe = Probe(api)
                    legacy_probe.enter(observer.latest)
                    legacy_probe.walked.extend(probe.walked)
                    legacy = Strategy(api, legacy_probe, enclosed_mining=True)
                    fallback = await legacy.retreat_in_mine(observer.latest)
                    self.assertEqual(fallback.evidence, safe)
                    self.assertIsNone(fallback.route)

                    first = await strategy.descend(observer.latest, {}, Counter())
                    self.assertEqual((first.purpose, first.evidence, first.route["goal"]),
                                     ("mine_retreat", turn, safe))
                    self.assertEqual(await perform(executor, first), "success")

                    await api.logout()
                    await api.login()
                    observer.publish(await api.observe("status"))
                    probe = Probe(api)
                    probe.enter(observer.latest)
                    strategy = Strategy(api, probe, enclosed_mining=True)
                    executor = Executor(api, observer, probe, journal, strategy)
                    await executor.restore_confirmed_state(observer.latest)
                    self.assertIsNone(strategy.mine_exit.entrance)
                    self.assertEqual(strategy.mining_retreat_target, safe)
                    options = await strategy.candidates(observer.latest, {}, set(), {}, goal="raw_iron")
                    action = options[0].action
                    self.assertEqual((action.purpose, action.evidence, action.route["goal"]),
                                     ("mine_retreat", safe, safe))
                    delay_landing = True
                    self.assertEqual(await perform(executor, action), "pending")
                    delay_landing = False
                    observer.publish(await api.observe("status"))
                    await executor.reconcile(observer.latest)
                    self.assertFalse(executor.pending)
                    self.assertIsNone(strategy.mining_retreat_target)
                    self.assertEqual(cell(world.pos), safe)
                    self.assertIsNone(await journal.pending_mine_return())
                finally:
                    polling.cancel()
                    await asyncio.gather(polling, return_exceptions=True)

    async def test_completion_picks_up_a_dropped_workbench_before_ending(self):
        class WorkbenchDropWorld(DemoWorld):
            drop = None

            async def __call__(self, request):
                result = await super().__call__(request)
                name, args = self.calls[-1]
                if name == "dig" and result.json().get("result", {}).get("dug") == "crafting_table":
                    self.bag["crafting_table"] -= 1
                    self.drop = stand_position(tuple(args["pos"]))
                    return self.ok(dug="crafting_table", gained={})
                if name == "get_entities" and self.drop and "item" in args.get("types", ()):
                    return self.ok(entities=[{"name": "item", "item": "crafting_tablex1", "pos": self.drop}])
                if name == "move_to" and self.drop and math.dist(self.pos, self.drop) < 0.5:
                    self.bag["crafting_table"] += 1
                    self.drop = None
                return result

        world = WorkbenchDropWorld()
        world.blocks.clear()
        world.bag.update(diamond=4, oak_planks=4)
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "game.sqlite3", "workbench", live_log=lambda *_: None)
            await journal.initialize()
            start, finish = await journal.open_run(time.time(), 30, {})
            async with GameClient("http://demo/api/v1", "demo", "demo",
                                  transport=httpx.MockTransport(world)) as api:
                runtime = Runtime(api, Observer(api, interval=0.025), Probe(api), journal,
                                  goal="diamond_boots", logger=None)
                outcome = await asyncio.wait_for(runtime.run(start, finish), 8)

        self.assertEqual(outcome, "目标完成")
        self.assertEqual(world.bag["crafting_table"], 1)
        self.assertNotIn("crafting_table", world.blocks.values())
        table_actions = [name for name, args in world.calls if args.get("item") == "crafting_table"]
        self.assertEqual(table_actions, ["craft", "place"])

    async def test_pickup_can_step_into_the_same_verified_side_niche_for_different_items(self):
        home, niche = (0, 64, 0), (1, 64, 0)
        outer = (2, 64, 0)

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": [{"name": "item", "item": f"{item}x1", "pos": stand_position(niche)}]}
            point = tuple(args["pos"])
            if point == outer:
                return {"name": boundary}
            return {"name": "air" if point in {home, niche, (0, 65, 0), (1, 65, 0)} else "stone"}

        for item in ("crafting_table", "furnace", "raw_copper", "cobblestone"):
            with self.subTest(item=item):
                boundary = "stone"
                api = SimpleNamespace(session=1, observe=observe)
                observer = Observer(api)
                observer.publish({"dimension": "overworld", "on_ground": True, "pos": stand_position(home)})
                snap = observer.latest
                probe = Probe(api)
                probe.enter(snap)
                strategy = Strategy(api, probe, enclosed_mining=True)
                strategy.enter(snap)
                strategy.passage_rooms.add(home)
                wanted = "@stone" if item == "cobblestone" else item
                action = await strategy.pickup(snap, wanted)
                self.assertEqual((action.name, action.verify, action.evidence, action.route["kind"]),
                                 ("move_to", "gain", niche, "pickup"))
                executor = Executor(api, observer, probe, None, strategy)
                self.assertTrue(await executor.precheck(action, snap))
                self.assertEqual(action.purpose, "passage_entry")
                for boundary in ("air", "water"):
                    self.assertFalse(await executor.precheck(action, snap))
                    self.assertIsNone(await strategy.pickup(snap, wanted))
                boundary = "stone"
                strategy.record_passage_action(action, snap.pos)
                self.assertIn(niche, strategy.passage_links[home])
                self.assertIn(outer, strategy.passage_shell)
                self.assertFalse(await strategy.passage_cut_allowed(snap, outer, "stone"))
                probe.defer("pickup", (item, niche))
                self.assertIsNone(await strategy.pickup(snap, wanted))

    async def test_dig_verifies_removal_and_inventory_gain_for_each_ore(self):
        ore = (1, 64, 0)

        async def observe(name, args):
            return {"name": block}

        async def inventory(snap):
            return {"items": [{"name": "raw_iron", "count": 1}, {"name": "raw_copper", "count": 1}]}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "on_ground": True, "pos": [0.5, 64, 0.5]})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        executor = Executor(api, SimpleNamespace(inventory=inventory), probe, None, Strategy(api, probe))
        for item, initial_block in (("raw_iron", "iron_ore"), ("raw_copper", "copper_ore")):
            with self.subTest(item=item):
                block = initial_block
                action = Action("dig", {}, "", "dig", item, block=initial_block, evidence=ore)
                self.assertFalse(await executor.verify(action, {"count": 0}, {}, snap))
                block = "air"
                self.assertTrue(await executor.verify(action, {"count": 0}, {}, snap))
                self.assertFalse(await executor.verify(action, {"count": 1}, {}, snap))

    async def test_continuous_approach_does_not_choose_the_collection_mode(self):
        for approach in (False, True):
            strategy = Strategy(None, Probe(None), enclosed_mining=True, continuous_approach=approach)
            action = strategy.dig_action((1, 64, 0), "iron_ore", "raw_iron", "")
            self.assertEqual((action.verify, action.args["collect"]), ("break_block", False))

    async def test_reclaims_only_used_own_workstations_when_leaving(self):
        station = (1, 64, 0)
        station_block = "crafting_table"

        async def observe(name, args):
            point = tuple(args["pos"])
            return {"name": station_block if point == station else
                    "air" if point in {(0, 64, 0), (0, 65, 0)} else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        departure = (7, 64, 0)
        strategy.record_station_action(Action("craft", {}, "", "gain", evidence=station))
        self.assertIsNone(await strategy.reclaim_station(snap, {}, departure))
        strategy.record_station_action(Action("place", {}, "", "place", "crafting_table", evidence=station))
        strategy.record_station_action(Action("craft", {}, "", "gain", evidence=station))
        self.assertIsNone(await strategy.reclaim_station(snap, {}, (2, 64, 0)))
        self.assertEqual(
            (await strategy.reclaim_station(snap, {}, (2, 64, 0), departing=True)).item,
            "crafting_table",
        )
        reclaim = await strategy.reclaim_station(snap, {}, (2, 64, 0), mining=True)
        self.assertEqual((reclaim.item, reclaim.verify), ("crafting_table", "break_block"))
        self.assertIsNotNone(strategy.reclaiming)
        self.assertEqual((await strategy.reclaim_station(snap, {}, (4, 64, 0), mining=True)).item, "crafting_table")
        self.assertEqual((await strategy.reclaim_station(snap, {}, departure)).item, "crafting_table")
        station_block = "furnace"
        strategy.record_station_action(Action("place", {}, "", "place", "furnace", evidence=station))
        strategy.record_station_action(Action("window/act", {}, "", "gain", evidence=station))
        self.assertEqual((await strategy.reclaim_station(snap, {}, departure)).name, "window/view")
        view = {"sections": {"input": [], "fuel": [], "output": []},
                "info": {"burning": False}}
        strategy.furnaces[station] = time.monotonic(), view
        inventory = {"items": [{"name": "stone_pickaxe", "count": 1}]}
        self.assertEqual((await strategy.reclaim_station(snap, inventory, departure)).item, "furnace")
        for mode in ({"destination": (0, 64, 0), "crafting": True}, {"finishing": True}):
            reclaim = await strategy.reclaim_station(snap, inventory, **mode)
            self.assertEqual((reclaim.item, reclaim.verify, reclaim.args["collect"]), ("furnace", "break_block", True))
        for slot, item in (("input", "raw_iron"), ("output", "iron_ingot"), ("fuel", "coal")):
            view["sections"][slot] = [{"name": item, "count": 1}]
            reclaim = await strategy.reclaim_station(snap, inventory, departure)
            self.assertEqual((reclaim.name, reclaim.verify, reclaim.item), ("window/act", "gain", item))
            view["sections"][slot] = []

    async def test_reclaims_owned_workstations_from_a_dry_recess_in_the_passage_shell(self):
        home, site, back = (43, 49, 171), (44, 50, 171), (43, 49, 172)
        outer = (45, 50, 171)
        air = {home, (43, 50, 171), back, (43, 50, 172)}

        async def observe(_, args):
            point = tuple(args["pos"])
            if point == site:
                return {"name": station}
            if point == outer:
                return {"name": boundary}
            return {"name": "air" if point in air else "stone"}

        for station in ("crafting_table", "furnace"):
            with self.subTest(station=station):
                boundary = "stone"
                api = SimpleNamespace(session=1, observe=observe)
                observer = Observer(api)
                observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
                snap = observer.latest
                probe = Probe(api)
                probe.enter(snap)
                strategy = Strategy(api, probe, enclosed_mining=True)
                strategy.record_passage_action(move(home, "进入矿道", purpose="passage_entry"), stand_position(back))
                self.assertIn(site, strategy.passage_shell)
                strategy.record_station_action(Action("place", {}, "", "place", station, evidence=site),
                                               origin=snap.pos)
                strategy.furnaces[site] = time.monotonic(), {"sections": {}}
                inventory = {"items": [{"name": "iron_pickaxe", "count": 1}]}
                action = await strategy.reclaim_station(snap, inventory, finishing=True)
                self.assertEqual((action.name, action.item, action.args["collect"]), ("dig", station, False))
                executor = Executor(api, observer, probe, None, strategy)
                self.assertTrue(await executor.precheck(action, snap))
                boundary = "water"
                self.assertFalse(await executor.precheck(action, snap))

    async def test_station_prefers_a_safe_nearby_site_and_can_open_a_dry_local_recess(self):
        home, nearby, old = (0, 64, 0), (1, 64, 0), (1, 64, 2)
        ground = {home, (0, 65, 0), old, (1, 65, 2)}
        air = {*ground, nearby}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": []}
            point = tuple(args["pos"])
            return {"name": "air" if point in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.passage_rooms.add(home)
        strategy.passage_shell.add(nearby)
        inventory = {"held": {"name": "iron_pickaxe"}}
        bag = Counter(iron_pickaxe=1, crafting_table=1)
        placement = await strategy.station(snap, inventory, bag, "crafting_table")
        self.assertEqual((placement.name, placement.evidence), ("place", nearby))
        air.difference_update({nearby, old, (1, 65, 2)})
        probe.invalidate()
        clearance = await strategy.station(snap, inventory, bag, "crafting_table")
        self.assertEqual((clearance.name, clearance.evidence, clearance.purpose),
                         ("dig", nearby, "workstation_clearance"))
        self.assertTrue(await Executor(api, observer, probe, None, strategy).precheck(clearance, snap))

    async def test_reclaims_a_workbench_from_its_verified_interaction_face(self):
        station, destination = (26, 78, 19), (24, 79, 19)
        strategy = Strategy(SimpleNamespace(), SimpleNamespace())
        strategy.placed_stations[station] = "crafting_table"
        strategy.used_stations.add(station)
        snap = SimpleNamespace(pos=(25.7, 78, 19.3), status={"on_ground": True}, scope=(1, "mock", "overworld", None))
        inventory = {"empty_slots": 20, "items": [{"name": "stone_pickaxe", "count": 1}]}

        strategy.probe.deferred = lambda *_args: False

        with (patch.object(strategy.probe, "block", AsyncMock(return_value={"name": "crafting_table"}), create=True),
              patch.object(strategy, "work_block_reachable", AsyncMock(return_value=True)),
              patch.object(strategy, "safe_ore_face", AsyncMock(return_value=False)) as ore_face):
            action = await strategy.reclaim_station(snap, inventory, destination, departing=True)

        self.assertEqual((action.name, action.item, action.evidence), ("dig", "crafting_table", station))
        self.assertTrue(action.args["collect"])
        ore_face.assert_not_awaited()

    async def test_workbench_reclaim_passes_precheck_without_an_ore_face_proof(self):
        station = (1, 64, 0)

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            point = tuple(args["pos"])
            return {"name": "crafting_table" if point == station else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position((0, 64, 0)), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        executor = Executor(api, observer, probe, None, strategy)
        action = Action("dig", {"pos": list(station), "collect": False}, "拆下自用工作台",
                        "break_block", "crafting_table", block="crafting_table", evidence=station)

        with (patch.object(probe, "refresh_mining_shelter", AsyncMock()),
              patch.object(probe, "preserves_mining_shelter", AsyncMock(return_value=True)),
              patch.object(strategy, "work_block_reachable", AsyncMock(return_value=True)),
              patch.object(strategy, "safe_ore_face", AsyncMock(return_value=False)) as ore_face):
            self.assertTrue(await executor.precheck(action, snap))

        ore_face.assert_not_awaited()

    async def test_unrecoverable_station_drop_stops_reserving_its_name(self):
        strategy = Strategy(SimpleNamespace(), SimpleNamespace())
        strategy.station_drops["furnace"] = (1, 64, 0), 0, time.monotonic() - 1

        action = await strategy.recover_stations(
            SimpleNamespace(pos=(0.5, 64, 0.5)), {"empty_slots": 1}, Counter())

        self.assertIsNone(action)
        self.assertFalse(strategy.station_reserved("furnace"))

    async def test_broken_workbench_is_tracked_and_walked_to_by_the_common_drop_flow(self):
        station, stand = (1, 64, 0), (0, 64, 0)
        pickup = Action("move_to", {}, "拾取工作台", "gain", "crafting_table", evidence=stand)
        strategy = Strategy(SimpleNamespace(), SimpleNamespace())
        action = Action("dig", {"pos": list(station), "collect": False}, "拆下自用工作台",
                        "break_block", "crafting_table", block="crafting_table", evidence=station)
        strategy.record_mined_drop(action, 0)

        async def not_visible(*_args, **_kwargs):
            return None

        with patch.object(strategy, "pickup", not_visible):
            recovered, waiting = await strategy.recover_mined_drops(
                SimpleNamespace(pos=stand_position(stand)), Counter())
        self.assertIsNone(recovered)
        self.assertTrue(waiting)
        self.assertTrue(strategy.station_reserved("crafting_table"))

        strategy.mined_drop = (*strategy.mined_drop[:3], time.monotonic() - MINED_DROP_SETTLE_SECONDS)

        async def visible(*_args, **_kwargs):
            return pickup

        with patch.object(strategy, "pickup", visible):
            recovered, waiting = await strategy.recover_mined_drops(
                SimpleNamespace(pos=stand_position(stand)), Counter())
        self.assertIs(recovered, pickup)
        self.assertFalse(waiting)

    async def test_pickup_recovers_recently_mined_coal_on_safe_open_step_before_other_tasks(self):
        coal = (1, 63, 0)
        support = (1, 62, 0)
        blocks = {(0, 63, 0): "stone", support: "stone"}
        dropped = (1.5, 63.1, 0.5)
        entities = []
        scans = []

        async def observe(name, args):
            if name == "get_entities":
                scans.append(args)
                return {"entities": list(entities)}
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        async def finish_action(ident, outcome):
            self.assertEqual((ident, outcome["状态"]), (1, "已确认"))

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True}
        observer.publish(status)
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        strategy.enter(observer.latest)
        executor = Executor(api, observer, probe, SimpleNamespace(finish_action=finish_action), strategy)
        action = strategy.dig_action(coal, "coal_ore", "coal", "采煤")
        executor.pending[1] = {"before": {"count": 0}}
        await executor.finish(1, action, "已确认")

        self.assertEqual(await strategy.candidates(observer.latest, {}, set(), {}, goal="diamond_boots"), [])
        self.assertIn("等待刚挖出的矿物", strategy.blocked_reason)
        entities.append({"item": "coalx1", "pos": dropped})
        observer.publish(status)
        snap = observer.latest
        candidates = await strategy.candidates(snap, {}, set(), {}, goal="diamond_boots")
        pickup = candidates[0].action
        self.assertEqual((pickup.name, pickup.item, pickup.evidence), ("move_to", "coal", coal))
        self.assertIsNone(await strategy.pickup(snap, "raw_iron"))
        self.assertEqual(len(scans), 2)

        blocks[support] = "water"
        probe.invalidate(support)
        self.assertIsNone(await strategy.safe_pickup_stand(snap, dropped))
        inventory = {"items": [{"name": "coal", "count": 1}]}
        self.assertEqual(await strategy.candidates(snap, inventory, set(), {}, goal="coal"), [])
        self.assertIsNone(strategy.mined_drop)

    async def test_smelting_without_wood_uses_a_dry_coal_face(self):
        furnace, coal = (0, 64, 2), (1, 64, 0)
        blocks = {furnace: "furnace", coal: "coal_ore", (0, 63, 0): "stone"}
        scans = []

        async def observe(name, args):
            if name == "find_blocks":
                scans.append(set(args["types"]))
                return {"blocks": [{"name": block, "pos": point} for point, block in blocks.items()
                                   if block in args["types"]]}
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
                               status={"on_ground": True}, hostiles=())
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False)
        strategy.furnaces[furnace] = time.monotonic(), {"sections": {}}
        bag = Counter({"raw_iron": 1, "stone_pickaxe": 1})
        action = await strategy.smelt(snap, {"held": {"name": "stone_pickaxe"}}, bag, "iron_ingot", 1, ())
        self.assertEqual((action.name, action.evidence, action.item), ("dig", coal, "coal"))
        with_planks = bag + Counter(oak_planks=2)
        action = await strategy.smelt(snap, {"held": {"name": "stone_pickaxe"}}, with_planks,
                                      "iron_ingot", 1, ())
        self.assertEqual((action.name, action.evidence, action.item), ("dig", coal, "coal"))
        with_coal = with_planks + Counter(coal=2)
        action = await strategy.smelt(snap, {}, with_coal, "iron_ingot", 1, ())
        self.assertEqual(action.args["ops"], [{"op": "put", "item": "coal", "count": 1, "to": "fuel"}])
        blocks[(2, 64, 0)] = "water"
        probe.invalidate()
        action = await strategy.smelt(snap, {"held": {"name": "stone_pickaxe"}}, with_planks,
                                      "iron_ingot", 1, ())
        self.assertEqual(action.args["ops"], [{"op": "put", "item": "oak_planks", "count": 1, "to": "fuel"}])
        _, floor, walls, roofs, cap = MiningPassage.for_ore((0, 64, 0), coal).layout()
        blocks.update(dict.fromkeys((floor, *walls, *roofs, *cap), "stone"))
        probe.invalidate()
        scans.clear()
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        action = await strategy.gather(snap, {"held": {"name": "stone_pickaxe"}}, bag, "raw_iron")
        self.assertEqual((action.name, action.evidence, action.item), ("dig", coal, "coal"))
        self.assertEqual(scans, [{"coal_ore", "deepslate_coal_ore", "iron_ore", "deepslate_iron_ore"}])

    async def test_with_raw_iron_returns_to_an_existing_furnace_to_check_fuel(self):
        furnace = (8, 64, 0)

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "furnace", "pos": furnace}]}
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        action = await Strategy(api, probe).smelt(snap, {}, Counter(raw_iron=1), "iron_ingot", 1, ())
        self.assertEqual((action.name, action.evidence, action.args["timeout"]), ("move_to", (6, 64, 0), 5000))

    async def test_fuel_search_continues_away_from_known_empty_furnace(self):
        strategy = Strategy(None, Probe(None))
        snap = SimpleNamespace(pos=(0.5, 64, 0.5))
        furnace = (8, 64, 0)
        strategy.furnaces[furnace] = time.monotonic() - 10, {"sections": {}}
        gather_coal = Action("dig", {}, "采煤", "dig", item="coal")
        with patch.object(strategy, "station", return_value=furnace), patch.object(
            strategy, "smelting_fuel", return_value=gather_coal,
        ):
            action = await strategy.smelt(snap, {}, Counter(raw_iron=3), "iron_ingot", 3, ())
        self.assertIs(action, gather_coal)

    async def test_collects_missing_materials_before_approaching_the_workbench(self):
        async def observe(name, args):
            if name == "find_blocks" and "oak_log" in args["types"]:
                return {"blocks": [{"name": "oak_log", "pos": [1, 64, 0]}]}
            self.fail(f"缺木料时不应寻找工作台：{name} {args}")

        api = SimpleNamespace(session=1, observe=observe)
        scope = (1, "mock", "overworld", None)
        snap = SimpleNamespace(scope=scope, pos=(0.5, 64, 0.5), status={"food": 20, "health": 20})
        probe = Probe(api)
        probe.enter(snap)
        options = await Strategy(api, probe, allow_pickup=False).candidates(
            snap, {"items": []}, set(), {}, goal="wooden_pickaxe",
        )
        self.assertEqual((options[0].action.name, options[0].action.evidence), ("dig", (1, 64, 0)))

    async def test_bare_diamond_miner_can_open_rock_and_seek_planks_downstairs(self):
        planks = (1, -7, 0)

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "oak_planks", "pos": planks}] if "oak_planks" in args["types"] else []}
            return {"name": "deepslate"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 3, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True, "food": 20, "health": 20})
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=True, enclosed_mining=True, continuous_approach=True)
        bag = Counter(cobblestone=5)
        inventory = {"offhand": {"name": "wooden_pickaxe"}}
        with patch.object(strategy, "pickup", return_value=None), patch.object(strategy, "descend") as descend:
            await strategy.need(snap, inventory, bag, "stick", 2)
            descend.assert_awaited_once_with(snap, inventory, bag, item="@planks", toward=planks)
        point = (1, 3, 0)
        action = await strategy.dry_cut(snap, inventory, bag, point, "deepslate", "开凿岩层")
        self.assertEqual((action.name, action.evidence, action.purpose), ("dig", point, "tool_fallback"))
        self.assertIs(action.args["collect"], False)
        inventory = {"held": {"name": "wooden_pickaxe"}}
        bag = Counter(wooden_pickaxe=1)
        action = await strategy.dry_cut(snap, inventory, bag, point, "deepslate", "开凿岩层")
        self.assertEqual((action.name, action.evidence), ("dig", point))

    async def test_stone_search_clears_outer_dirt_even_when_two_layers_cover_stone(self):
        rock = (1, 62, 0)
        blocks = {rock: "stone", (0, 63, 0): "grass_block", (1, 63, 0): "dirt", (1, 64, 0): "dirt"}

        async def observe(name, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "on_ground": True, "dimension": "overworld"})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        await probe.block(snap, rock)
        strategy = Strategy(api, probe)
        action = await strategy.expose_stone(snap, {}, Counter(wooden_pickaxe=1))
        self.assertEqual((action.name, action.evidence), ("dig", (1, 64, 0)))
        self.assertNotEqual(action.evidence, (0, 63, 0))

    async def test_stone_gather_finishes_and_walks_each_supported_stair_before_cutting_another(self):
        rock = (1, 64, 0)
        support = (1, 63, 0)
        other_rock = (0, 64, -1)
        log = (-1, 65, 0)
        blocks = {rock: "stone", support: "stone", other_rock: "stone", log: "oak_log",
                  (0, 65, 0): "air", (0, 66, 0): "air"}

        async def observe(name, args):
            if name == "find_blocks":
                self.assertIn("oak_log", args["types"])
                self.assertNotIn("stone", args["types"])
                return {"blocks": [{"name": "oak_log", "pos": log}]}
            point = tuple(args["pos"])
            default = "stone" if point[1] <= 63 else "dirt" if point[1] <= 66 else "air"
            return {"name": blocks.get(point, default)}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 65, 0.5], "on_ground": True, "is_day": False, "dimension": "overworld"})
        snap = observer.latest
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        inventory = {"held": {"name": "wooden_pickaxe"}}
        bag = Counter(wooden_pickaxe=1, oak_log=15)
        preparation = await strategy.gather(snap, inventory, bag, "@stone")
        self.assertEqual((preparation.name, preparation.evidence, preparation.item), ("dig", log, "oak_log"))
        self.assertIn("15/16", preparation.summary)
        bag["oak_log"] += 1
        blocks[log] = "air"
        probe.invalidate(log)
        for point in ((1, 66, 0), (1, 65, 0), rock):
            action = await strategy.gather(snap, inventory, bag, "@stone")
            self.assertEqual((action.name, action.evidence), ("dig", point))
            blocks[point] = "air"
            probe.invalidate(point)
        self.assertEqual(action.item, "@stone")
        step = await strategy.gather(snap, inventory, bag, "@stone")
        self.assertEqual((step.name, step.evidence), ("move_to", rock))
        self.assertEqual((await probe.floor_check(snap, rock)).cells, ("stone", "air", "air"))
        observer.publish({**snap.status, "pos": [1.5, 64, 0.5]})
        next_step = await strategy.gather(observer.latest, inventory, bag, "@stone")
        self.assertEqual((next_step.name, next_step.evidence), ("dig", (2, 65, 0)))

    async def test_surface_approach_directly_paths_to_safe_ground_near_buried_stone(self):
        async def observe(name, args):
            return {"name": "grass_block" if args["pos"][1] < 64 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "on_ground": True, "dimension": "overworld"})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, continuous_approach=True)
        action = await strategy.move_toward(snap, (16, 61, 0), "走近石头", detour=True)
        self.assertEqual((action.name, action.evidence[1]), ("move_to", 64))
        self.assertEqual(action.args["timeout"], 5000)
        alternative = await strategy.move_toward(snap, (16, 61, 0), "走近石头",
                                                 detour=True, avoid=(action.evidence,))
        self.assertEqual((alternative.name, alternative.evidence[1]), ("move_to", 64))
        self.assertNotEqual(alternative.evidence, action.evidence)

    async def test_crafts_local_workbench_instead_of_climbing_out_of_mine(self):
        async def observe(name, args):
            if name == "get_entities":
                return {"entities": []}
            self.assertEqual(name, "find_blocks")
            return {"blocks": [{"name": "crafting_table", "pos": [0, 70, 0]}]}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), scope=(1, "mock", "overworld", None))
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        bag = Counter(cobblestone=8, birch_log=1, birch_planks=3)
        action = await strategy.need(snap, {}, bag, "furnace", 1)
        self.assertEqual((action.name, action.item), ("craft", "birch_planks"))
        bag["birch_planks"] += 4
        action = await strategy.need(snap, {}, bag, "furnace", 1)
        self.assertEqual((action.name, action.item), ("craft", "crafting_table"))

    async def test_uses_one_pathfinder_action_to_a_verified_stand_beside_workbench(self):
        workbench = (8, 64, 0)

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "crafting_table", "pos": workbench}]}
            point = tuple(args["pos"])
            return {"name": "stone" if point[1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        current = observer.latest
        probe = Probe(api)
        probe.enter(current)
        strategy = Strategy(api, probe, enclosed_mining=True)
        action = await strategy.need(current, {}, Counter(iron_ingot=3, stick=2), "iron_pickaxe", 1)
        self.assertEqual((action.name, action.evidence, action.args["timeout"]), ("move_to", (6, 64, 0), 5000))

    async def test_work_block_approach_skips_stands_behind_a_wall(self):
        target = (8, 64, 0)
        blocks = {target: "anvil", (7, 64, 0): "stone", (7, 65, 0): "stone"}

        async def observe(name, args):
            point = tuple(args["pos"])
            return {"name": blocks.get(point, "stone" if point[1] == 63 else "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)

        action = await strategy.move_toward(snap, target, "走近铁砧", work_block=True)
        self.assertEqual((action.name, action.args["timeout"]), ("move_to", 5000))
        self.assertFalse(await strategy.work_block_reachable(snap, target, origin=stand_position((6, 64, 0))))
        self.assertTrue(await strategy.work_block_reachable(snap, target, origin=stand_position(action.route["goal"])))
        self.assertTrue(await Executor(api, observer, probe, None, strategy).precheck(action, snap))

    async def test_takes_finished_charcoal_before_smelting_iron(self):
        furnace = (1, 64, 0)

        async def observe(name, args):
            if name == "get_block":
                return {"name": "air"}
            return {"blocks": [{"name": "furnace", "pos": furnace}]}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), scope=(1, "mock", "overworld", None))
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.furnaces[furnace] = time.monotonic(), {"sections": {"output": [{"name": "charcoal", "count": 1}]}}
        action = await strategy.need(snap, {}, Counter(raw_iron=3), "iron_ingot", 3)
        self.assertEqual((action.name, action.verify, action.item), ("window/act", "gain", "charcoal"))

    async def test_known_empty_furnace_does_not_pull_miner_back_without_raw_iron(self):
        furnace = (1, 64, 0)

        async def observe(name, args):
            return {"blocks": [{"name": "furnace", "pos": furnace}]}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), scope=(1, "mock", "overworld", None))
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.furnaces[furnace] = time.monotonic() - 15, {"sections": {"input": [], "output": []}}
        excavation = Action("dig", {}, "找铁", "dig")
        with patch.object(strategy, "gather", return_value=excavation) as gather:
            action = await strategy.need(snap, {}, Counter(), "iron_ingot", 3)
        self.assertIs(action, excavation)
        self.assertEqual(gather.call_args.args[3], "raw_iron")

    async def test_accumulates_three_raw_iron_before_loading_furnace(self):
        furnace = (1, 64, 0)

        async def observe(name, args):
            if name == "get_block":
                return {"name": "air"}
            return {"blocks": [{"name": "furnace", "pos": furnace}]}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), scope=(1, "mock", "overworld", None))
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        strategy.furnaces[furnace] = time.monotonic(), {
            "sections": {"input": [], "output": [], "fuel": [{"name": "coal", "count": 1}]},
        }
        excavation = Action("dig", {}, "继续采铁", "dig")
        with patch.object(strategy, "gather", return_value=excavation):
            self.assertIs(await strategy.need(snap, {}, Counter(raw_iron=2), "iron_ingot", 3), excavation)
        action = await strategy.need(snap, {}, Counter(raw_iron=3), "iron_ingot", 3)
        self.assertEqual(action.args["ops"], [{"op": "put", "item": "raw_iron", "count": 3, "to": "input"}])

    async def test_picks_up_mined_iron_from_unvisited_dry_ledge(self):
        support = "stone"

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": [{"item": "raw_ironx2", "pos": [1.5, 64.2, 0.5]}]}
            x, y, z = args["pos"]
            return {"name": (support if x == 1 else "stone") if y == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        current = observer.latest
        probe = Probe(api)
        probe.enter(current)
        strategy = Strategy(api, probe, enclosed_mining=True)
        action = await strategy.pickup(current, "raw_iron")
        self.assertEqual((action.name, action.evidence), ("move_to", (1, 64, 0)))
        support = "water"
        probe.invalidate()
        self.assertIsNone(await strategy.pickup(current, "raw_iron"))

    async def test_tree_canopy_uses_a_diagonal_log_to_support_the_crafting_table(self):
        world = DemoWorld()
        world.blocks.update({(x, 63, z): "oak_leaves" for x in range(-2, 3) for z in range(-2, 3)})
        world.blocks[(1, 63, 1)] = "oak_log"
        world.blocks[(1, 65, 1)] = "oak_leaves"

        result = await run_demo(goal="raw_iron", from_empty=True, world=world)
        self.assertEqual(result["结果"], "目标完成")
        placement = next(args for name, args in world.calls if name == "place" and args["item"] == "crafting_table")
        self.assertEqual(placement["pos"], [1, 64, 1])
        self.assertEqual(world.bag["raw_iron"], 1)

    def test_empty_mining_uses_the_run_entry_and_preserves_legacy_defaults(self):
        run = options(["run"])
        recorded = options(["run", "--from-empty"])
        legacy = options(["mine-iron"])
        self.assertEqual((run.from_empty, run.mode, run.duration), (False, "rules", 8 * 3600))
        self.assertEqual((recorded.from_empty, recorded.practice, recorded.goal_item, recorded.duration),
                         (True, True, "raw_iron", 1200))
        self.assertEqual((legacy.from_empty, legacy.goal_item, legacy.mode, legacy.duration),
                         (True, "raw_iron", "hybrid", 1200))
        with patch("sys.stderr", new=io.StringIO()), self.assertRaises(SystemExit):
            options(["run", "--from-empty", "--goal-item", "diamond"])

    async def test_mining_test_records_and_displays_actions_in_real_time(self):
        world = DemoWorld()
        captured = io.StringIO()

        async def observe_log_then_send(request):
            if request.url.path.endswith("/dig"):
                trace = next((state_dir / "test-logs").glob("*.jsonl"))
                row = json.loads(trace.read_text(encoding="utf-8").splitlines()[-1])
                self.assertEqual(row["类型"], "动作执行")
                self.assertEqual(row["数据"]["动作"]["args"]["pos"], json.loads(request.content)["pos"])
                self.assertIn("[动作执行]", captured.getvalue())
            return await world(request)

        @asynccontextmanager
        async def connect(args, settings):
            async with GameClient("http://demo/api/v1", "demo", "demo",
                                  transport=httpx.MockTransport(observe_log_then_send)) as api:
                yield api

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            args = options(["--state-dir", directory, "--lan-port", "51234", "--lan-auth", "offline",
                            "run", "--from-empty", "--duration", "22"])
            with (patch("mc_harness.__main__.game_connection", connect),
                  patch("mc_harness.__main__.Observer", side_effect=lambda api: Observer(api, interval=0.025)),
                  redirect_stdout(captured)):
                self.assertEqual(await main(args), 0)
            trace = next((state_dir / "test-logs").glob("*.jsonl"))
            rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[0]["类型"], "测试开始")
            self.assertEqual(rows[-1]["数据"]["原因"], "目标完成")
            self.assertIn("[动作结果]", captured.getvalue())
            self.assertIn("[选定任务] [规则] 当前目标 采铁 · 决策", captured.getvalue())
            self.assertIn("[矿物扫描]", captured.getvalue())
            self.assertNotIn("get_block", captured.getvalue())
            self.assertEqual(next(row["数据"]["接口"] for row in rows if row["类型"] == "矿物扫描"), "get_block")

    async def test_run_autonomously_completes_iron_tools_diamonds_and_diamond_armor_in_one_session(self):
        world = DemoWorld()
        ores = {(x, y, 0) for x in (-1, 1) for y in (64, 65)}
        world.blocks = dict.fromkeys(ores, "diamond_ore")
        for x in (-1, 1):
            world.add_mining_face((0, 64, 0), (x, 64, 0))
        world.blocks[(0, 64, 1)] = "crafting_table"
        world.bag.update(iron_ingot=16, stick=8, oak_planks=6, stone_pickaxe=1, furnace=1, diamond=7)
        targets = {"minecraft:story/iron_tools", "minecraft:story/mine_diamond", "minecraft:story/shiny_gear"}
        world.progress.update(dict.fromkeys(ROUTES.keys() - targets, 0))
        failed_inventory_read = False
        scored_targets = asyncio.Event()
        record_score = Journal.score
        captured = io.StringIO()

        async def respond(request):
            nonlocal failed_inventory_read
            if request.url.path.endswith("/inventory") and not failed_inventory_read:
                failed_inventory_read = True
                raise httpx.ReadTimeout("模拟临时读取超时", request=request)
            if request.url.path.endswith("/dig"):
                self.assertIn("[动作执行]", captured.getvalue().splitlines()[-1])
            result = await world(request)
            if request.url.path.endswith("/dig") and tuple(json.loads(request.content)["pos"]) in ores:
                self.assertIn(world.held, {"iron_pickaxe", "diamond_pickaxe"})
                self.assertEqual(world.offhand, "shield")
                self.assertFalse(json.loads(request.content)["collect"])
                world.bag["diamond_ore"] -= 1
                world.bag["diamond"] += 1
                world.complete("mine_diamond")
                return world.ok(dug="diamond_ore", gained={"diamond": 1})
            return result

        async def score(journal, rows):
            added = await record_score(journal, rows)
            if targets <= {name for name, _, _ in rows}:
                scored_targets.set()
            return added

        @asynccontextmanager
        async def connect(args, settings):
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(respond)) as api:
                yield api

        settings = {"MC_AGENT_API_URL": "http://demo/api/v1", "MC_AGENT_USERNAME": "demo", "MC_AGENT_PASSWORD": "demo"}
        with tempfile.TemporaryDirectory() as directory:
            args = options(["--state-dir", directory, "run", "--practice", "--duration", "420"])
            with (patch("mc_harness.__main__.load_settings", return_value=settings),
                  patch("mc_harness.__main__.game_connection", connect),
                  patch("mc_harness.__main__.Observer", side_effect=lambda api: Observer(api, interval=0.025)),
                  patch.object(Journal, "score", score),
                  redirect_stdout(captured)):
                task = asyncio.create_task(main(args))
                try:
                    await asyncio.wait_for(scored_targets.wait(), 25)
                except TimeoutError:
                    self.fail(captured.getvalue()[-2200:])
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            lines = captured.getvalue().splitlines()
            decisions = [line for line in lines if "装备主线" in line and " · 决策 " in line]
            self.assertTrue(decisions)
            self.assertTrue(all("[选定任务]" in line for line in decisions))
            self.assertTrue(any("[动作结果]" in line and "已确认" in line for line in lines))
            self.assertNotIn("get_block", captured.getvalue())
            journal = Journal(Path(directory) / "runtime.sqlite3", "competition")
            report = await journal.report()
            self.assertEqual([entry["advancement"] for entry in report["进度"]],
                             ["minecraft:story/iron_tools", "minecraft:story/mine_diamond", "minecraft:story/shiny_gear"])
            self.assertEqual(report["草案原始分"], 80)
            self.assertEqual(report["事件统计"]["成就完成"], 3)
            self.assertIn("接口异常", report["事件统计"])
            self.assertNotIn("目标入包", report["事件统计"])
            self.assertEqual(world.bag["iron_ingot"], 2)
            self.assertEqual(world.bag["diamond_pickaxe"], 1)
            self.assertEqual(world.bag["diamond_sword"], 1)
            self.assertTrue(world.bag["diamond_helmet"] or world.armor.get("head") == "diamond_helmet")
            output = captured.getvalue()
            iron = "[规则] 当前目标 第 2 步 装备主线 · 决策 制作铁镐 (craft)"
            boots = "[规则] 当前目标 第 4 步 装备主线 · 决策 合成物品 (craft)"
            self.assertIn(iron, output)
            self.assertIn(boots, output)
            self.assertLess(output.index(iron), output.index(boots))

    async def test_model_commits_to_an_advancement_across_a_shared_prerequisite(self):
        world = DemoWorld()
        world.bag.update(iron_ingot=7, stick=2, crafting_table=1)
        iron_tools = "minecraft:story/iron_tools"
        obtain_armor = "minecraft:story/obtain_armor"
        targets = {iron_tools, obtain_armor}
        world.progress.update(dict.fromkeys(ROUTES.keys() - targets, 0))
        requests = []
        scored = set()
        completed = asyncio.Event()

        async def respond(request):
            response = await world(request)
            if request.url.path.endswith("/craft") and response.json()["ok"]:
                if json.loads(request.content)["item"] == "iron_boots":
                    world.complete("obtain_armor")
            return response

        async def choose_armor(request):
            context = json.loads(request.content)["messages"][-1]["content"]
            requests.append(context)
            return httpx.Response(200, json={"choices": [{"message": {"content": "B"}}]})

        def log(at, kind, data):
            if kind == "成就完成":
                scored.add(data["进度"])
                if targets <= scored:
                    completed.set()

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "混合模式", live_log=log)
            await journal.initialize()
            start, finish = await journal.open_run(time.time(), 30, {})
            advisor = Advisor("http://mock/v1", "mock", "qwen", journal,
                              transport=httpx.MockTransport(choose_armor))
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

            choices = [row["数据"] for row in await journal.export() if row["类型"] == "成就选择"]

        self.assertEqual(len(requests), 1)
        self.assertIn(f"A {iron_tools}，5 分", requests[0])
        self.assertIn(f"B {obtain_armor}，5 分", requests[0])
        self.assertIn("iron_ingot×7", requests[0])
        self.assertIn("秒", requests[0])
        self.assertEqual(requests[0].count("下一步：放置工作台"), 2)
        self.assertEqual([(choice["成就"], choice["来源"]) for choice in choices],
                         [(obtain_armor, "模型"), (iron_tools, "规则")])
        self.assertEqual([args["item"] for name, args in world.calls if name == "craft"],
                         ["iron_boots", "iron_pickaxe"])

    async def test_run_can_debug_the_diamond_boots_recipe(self):
        world = DemoWorld()
        world.bag.update(iron_ingot=3, stick=2, oak_log=2, raw_iron=1, coal=1)
        diamond_faces = (((0, 64, 0), (1, 64, 0)), ((1, 64, 0), (2, 64, 0)))
        diamonds = {(x, y + dy, z) for _, (x, y, z) in diamond_faces for dy in (0, 1)}
        world.blocks = {**dict.fromkeys(diamonds, "diamond_ore"),
                        (0, 64, -1): "crafting_table", (-1, 64, 0): "furnace"}
        for stand, ore in diamond_faces:
            world.add_mining_face(stand, ore)
        captured = io.StringIO()

        async def respond(request):
            name = request.url.path.rsplit("/", 1)[-1]
            if name not in {"dig", "craft"}:
                return await world(request)
            args = json.loads(request.content)
            if name == "craft" and args["item"] == "diamond_boots":
                self.assertEqual(world.bag["diamond"], 4)
                self.assertIn("制作钻石靴", captured.getvalue())
            response = await world(request)
            if name == "dig" and tuple(args["pos"]) in diamonds:
                self.assertEqual(world.held, "iron_pickaxe")
                self.assertEqual(world.bag["shield"], 1)
                self.assertFalse(any(call == "equip" and args.get("slot") == "hand"
                                     for call, args in world.calls))
                world.bag["diamond_ore"] -= 1
                world.bag["diamond"] += 1
                return world.ok(dug="diamond_ore", gained={"diamond": 1})
            return response

        @asynccontextmanager
        async def connect(args, settings):
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(respond)) as api:
                yield api

        settings = {"MC_AGENT_API_URL": "http://demo/api/v1", "MC_AGENT_USERNAME": "demo", "MC_AGENT_PASSWORD": "demo"}
        with tempfile.TemporaryDirectory() as directory:
            args = options(["--state-dir", directory, "run", "--practice", "--duration", "45",
                            "--goal-item", "diamond_boots"])
            with (patch("mc_harness.__main__.load_settings", return_value=settings),
                  patch("mc_harness.__main__.game_connection", connect),
                  patch("mc_harness.__main__.Observer", side_effect=lambda api: Observer(api, interval=0.025)),
                  redirect_stdout(captured)):
                self.assertEqual(await asyncio.wait_for(main(args), 50), 0, captured.getvalue())
            rows = await Journal(Path(directory) / "runtime.sqlite3", "competition").export()
            self.assertNotIn("空背包开局", [row["类型"] for row in rows])
            self.assertEqual([row["数据"]["数量"] for row in rows if row["类型"] == "合成材料进度"], list(range(5)),
                             captured.getvalue()[-2200:])
            self.assertEqual([row["数据"] for row in rows if row["类型"] == "目标入包"],
                             [{"物品": "diamond_boots", "数量": 1}])
            self.assertEqual([row["数据"]["原因"] for row in rows if row["类型"] == "结束"], ["目标完成"])
            self.assertEqual(world.bag["diamond_boots"], 1)
            crafted = [args["item"] for name, args in world.calls if name == "craft"]
            self.assertEqual(crafted, ["iron_pickaxe", "oak_planks", "shield", "diamond_boots"])

    async def test_hunting_attacks_in_place_and_collects_food_via_checked_stands(self):
        animals = [{"name": "cow", "id": 7, "pos": [1.5, 64, 0.5]}]
        drops = []

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": drops if args["types"] == ["item"] else animals}
            self.assertEqual(name, "get_block")
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        status = {"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True, "food": 10,
                  "ready": True, "alive": True, "held_controls": None, "using_item": None, "blocking": False}
        observer.publish(status)
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)

        attack = await strategy.hunt(snap)
        self.assertEqual((attack.name, attack.verify, attack.target_entity), ("attack", "combat", 7))
        self.assertIs(attack.args["chase"], False)
        self.assertIs(attack.args["feedback"], True)
        executor = Executor(api, observer, probe, None, strategy)
        swing = {"killed": False, "hits": 2, "hit_log": [{"hit": 1, "occluded": True}]}
        self.assertFalse(await executor.verify(attack, {}, swing, snap))
        self.assertTrue(await executor.verify(attack, {}, {**swing, "killed": True}, snap))

        first = await strategy.supplies(snap, {}, Counter(wheat=3))
        self.assertEqual((first.name, first.target_entity, first.food_supply), ("attack", 7, True))
        runtime = Runtime(api, observer, probe, None)
        self.assertTrue(runtime.executor.can_send(first, snap, observer.danger))
        drops.append({"item": "beefx1", "pos": [1.5, 64.1, 0.5]})
        observer.publish(status)
        pickup = await strategy.supplies(observer.latest, {}, Counter())
        self.assertEqual((pickup.name, pickup.evidence, pickup.item), ("move_to", (1, 64, 0), "beef"))
        direct_collection = await Strategy(api, probe, allow_pickup=False).hunt(snap)
        self.assertEqual((direct_collection.verify, direct_collection.args["chase"]), ("gain", True))

    async def test_hunting_widens_past_unreachable_targets_and_uses_checked_local_steps(self):
        radii = []
        near = {"name": "cow", "id": 7, "pos": [7.5, 64, 0.5]}
        distant = {"name": "pig", "id": 9, "pos": [53.5, 64, 0.5]}

        async def observe(name, args):
            if name == "get_entities":
                radii.append(args["radius"])
                return {"entities": [near] if args["radius"] < 53 else [near, distant]}
            self.assertEqual(name, "get_block")
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        approach = strategy.move_toward

        async def walk(snapshot, point, label):
            return None if point[0] == 7 else await approach(snapshot, point, label)

        with patch.object(strategy, "move_toward", side_effect=walk) as planned:
            action = await strategy.hunt(snap)
        self.assertEqual(radii, [10, 20, 40, 64])
        self.assertEqual([call.args[1] for call in planned.await_args_list], [(7, 64, 0), (53, 64, 0)])
        self.assertEqual(action.route["target"], (53, 64, 0))
        self.assertFalse(action.route["complete"])
        self.assertEqual(action.evidence, (1, 64, 0))

    async def test_hunting_stops_expanding_at_the_radius_limit(self):
        api = SimpleNamespace(session=1, observe=AsyncMock(return_value={"entities": []}))
        strategy = Strategy(api, Probe(api))
        self.assertIsNone(await strategy.hunt(SimpleNamespace()))
        self.assertEqual([call.args[1]["radius"] for call in api.observe.await_args_list], [10, 20, 40, 64])

    async def test_food_selection_checks_health_and_skips_deferred_foods(self):
        api = SimpleNamespace(session=1)
        probe = Probe(api)
        strategy = Strategy(api, probe)
        snap = SimpleNamespace(scope=(1, "server", "overworld", 0), pos=(0.5, 64, 0.5),
                               status={"food": 11, "health": 13})
        probe.underground_cover = AsyncMock(return_value=False)
        bag = Counter(beef=1, bread=1, cooked_salmon=1)
        self.assertEqual((await strategy.supplies(snap, {}, bag)).item, "cooked_salmon")
        probe.defer("use_item", "cooked_salmon", 10)
        self.assertEqual((await strategy.supplies(snap, {}, bag)).item, "bread")

        with patch.object(strategy, "smelt", new=AsyncMock(return_value=None)) as smelt, patch.object(
            strategy, "gather", new=AsyncMock(return_value=None),
        ), patch.object(strategy, "pickup", new=AsyncMock(return_value=None)), patch.object(
            strategy, "hunt", new=AsyncMock(return_value=None),
        ):
            raw = Counter(beef=1)
            self.assertIsNone(await strategy.supplies(snap, {}, raw))
            self.assertEqual(smelt.await_args.args[3], "cooked_beef")
            snap.status["health"] = 12
            self.assertEqual((await strategy.supplies(snap, {}, raw)).item, "beef")
            self.assertEqual((await strategy.supplies(snap, {}, raw + Counter(potato=1))).item, "potato")
            snap.status["food"] = 20
            self.assertIsNone(await strategy.supplies(snap, {}, raw))

    async def test_food_selection_uses_safe_pantry_food_before_searching(self):
        api = SimpleNamespace(session=1, observe=AsyncMock())
        strategy = Strategy(api, Probe(api))
        snap = SimpleNamespace(status={"food": 10, "health": 20})
        for item in ("pumpkin_pie", "mushroom_stew", "cooked_rabbit", "melon_slice", "dried_kelp"):
            with self.subTest(food=item):
                action = await strategy.supplies(snap, {}, Counter({item: 1}))
                self.assertEqual((action.name, action.item), ("use_item", item))
        api.observe.assert_not_awaited()

    async def test_raw_fish_can_be_cooked_and_raw_chicken_stays_cooking_only(self):
        api = SimpleNamespace(session=1)
        strategy = Strategy(api, Probe(api))
        snap = SimpleNamespace(pos=(0.5, 64, 0.5), status={"food": 16, "health": 13})
        furnace = (1, 64, 0)
        strategy.furnaces[furnace] = time.monotonic(), {"sections": {}, "info": {"burning": True}}
        with patch.object(strategy, "station", new=AsyncMock(return_value=furnace)), patch.object(
            strategy, "work_block_reachable", new=AsyncMock(return_value=True),
        ):
            food = await strategy.supplies(snap, {}, Counter(salmon=1))
            self.assertEqual(food.args["ops"], [{"op": "put", "item": "salmon", "count": 1, "to": "input"}])
            snap.status["health"] = 12
            food = await strategy.supplies(snap, {}, Counter(salmon=1))
            self.assertEqual((food.name, food.item), ("use_item", "salmon"))
            food = await strategy.supplies(snap, {}, Counter(chicken=1))
            self.assertEqual(food.args["ops"], [{"op": "put", "item": "chicken", "count": 1, "to": "input"}])

    async def test_each_food_shortage_rebuilds_the_meat_reserve_from_inventory(self):
        api = SimpleNamespace(session=1)
        strategy = Strategy(api, Probe(api), allow_pickup=False)
        snap = SimpleNamespace(scope=(1, "server", "overworld", 0), pos=(0.5, 64, 0.5),
                               status={"food": 20, "health": 20})
        strategy.probe.underground_cover = AsyncMock(return_value=False)
        hunt_action = Action("attack", {"entity_id": 7}, "补充食物", "gain", "beef")
        with patch.object(strategy, "hunt", new=AsyncMock(return_value=hunt_action)) as hunt, patch.object(
            strategy, "smelt", new=AsyncMock(return_value=None),
        ), patch.object(strategy, "gather", new=AsyncMock(return_value=None)):
            for _ in range(2):
                self.assertIsNone(await strategy.supplies(snap, {}, Counter(beef=3)))
                hunt.assert_not_awaited()
                snap.status["food"] = 11
                self.assertEqual((await strategy.supplies(snap, {}, Counter(beef=3))).name, "attack")
                snap.status["food"] = 20
                bag = Counter(beef=6, cooked_porkchop=1, cooked_salmon=4)
                self.assertEqual((await strategy.supplies(snap, {}, bag)).name, "attack")
                self.assertIsNone(await strategy.supplies(snap, {}, Counter(beef=6, cooked_porkchop=2)))
                self.assertEqual(hunt.await_count, 2)
                hunt.reset_mock()

            snap.status["food"] = 11
            self.assertEqual((await strategy.supplies(snap, {}, Counter(beef=3))).name, "attack")
            hunt.return_value = None
            snap.status["food"] = 20
            self.assertIsNone(await strategy.supplies(snap, {}, Counter(beef=4)))
            self.assertIsNone(await strategy.supplies(snap, {}, Counter(beef=4)))
            self.assertEqual(hunt.await_count, 2)

    async def test_food_shortage_below_tunnel_threshold_prioritizes_supplies(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        status = {"pos": [0.5, 64, 0.5], "dimension": "overworld", "on_ground": True, "health": 20}
        hunt_action = Action("attack", {"entity_id": 7}, "补充食物", "gain", "beef")
        harvest = Action("dig", {"pos": [1, 64, 0]}, "采小麦", "gain", "wheat")
        for food, nearby_meat in ((13, hunt_action), (12, None)):
            with self.subTest(food=food):
                strategy = Strategy(api, Probe(api), allow_pickup=False)
                strategy.probe.underground_cover = AsyncMock(return_value=False)
                with patch.object(strategy, "hunt", new=AsyncMock(return_value=nearby_meat)) as hunt, patch.object(
                    strategy, "gather", new=AsyncMock(return_value=harvest),
                ) as gather:
                    observer.publish({**status, "food": 14})
                    self.assertIsNone(await strategy.supplies(observer.latest, {}, Counter()))
                    hunt.assert_not_awaited()
                    gather.assert_not_awaited()
                    observer.publish({**status, "food": food})
                    candidate, = await strategy.candidates(observer.latest, {}, set(), {})
                    self.assertEqual(candidate.objective, "补给")
                    self.assertTrue(candidate.action.food_supply)
                    self.assertEqual(candidate.action.item, (nearby_meat or harvest).item)

    async def test_food_search_leaves_mine_then_continues_after_an_empty_surface_search(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        strategy = Strategy(api, Probe(api), allow_pickup=False)
        status = {"dimension": "overworld", "food": 10, "health": 8, "on_ground": True}
        home, entrance = (1, 25, 0), (0, 64, 0)
        observer.publish({**status, "pos": stand_position(home)})
        snap = observer.latest
        strategy.enter(snap)
        strategy.mine_exit.entrance = entrance
        strategy.passage_rooms.add(home)
        strategy.hunt = AsyncMock(return_value=None)
        strategy.gather = AsyncMock(return_value=None)
        strategy.probe.underground_cover = AsyncMock(return_value=False)
        preparation = Action("dig", {}, "采原木", "gain", "oak_log")
        strategy.prepare_mining_wood = AsyncMock(return_value=preparation)

        candidate, = await strategy.candidates(snap, {}, set(), {})
        self.assertEqual((candidate.action.purpose, candidate.action.evidence), (MINE_EXIT_DIRECT, entrance))
        strategy.hunt.assert_not_awaited()
        strategy.gather.assert_not_awaited()
        self.assertIsNone(await strategy.tunnel(snap, {}, Counter(), "diamond"))

        observer.publish({**status, "pos": stand_position(entrance)})
        self.assertIsNone(await strategy.supplies(observer.latest, {}, Counter()))
        strategy.hunt.assert_awaited_once()
        strategy.gather.assert_awaited_once()
        self.assertIsNone(await strategy.supplies(snap, {}, Counter()))
        self.assertIs(await strategy.tunnel(snap, {}, Counter(), "diamond"), preparation)
        strategy.hunt.assert_awaited_once()

        observer.publish({**status, "pos": stand_position(entrance), "food": 18, "health": 15})
        await strategy.supplies(observer.latest, {}, Counter())
        self.assertIsNone(await strategy.tunnel(snap, {}, Counter(), "diamond"))

    async def test_food_search_climbs_out_of_a_cave_without_a_recorded_exit(self):
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "pos": [0.5, 25, 0.5], "on_ground": True,
                          "food": 16, "health": 9})
        snap = observer.latest
        strategy = Strategy(api, Probe(api))
        strategy.probe.underground_cover = AsyncMock(return_value=True)
        climb = Action("move_to", {}, "沿台阶上行", "move", evidence=(0, 26, 0))
        strategy.climb_surface = AsyncMock(return_value=climb)
        strategy.hunt = AsyncMock(return_value=None)

        candidate, = await strategy.candidates(snap, {}, set(), {})
        self.assertEqual((candidate.action.evidence, candidate.action.food_supply), (climb.evidence, True))
        strategy.climb_surface.assert_awaited_once_with(snap, {}, Counter(), (0, 41, 0), stand_goal=True)
        strategy.hunt.assert_not_awaited()

    async def test_food_supply_continues_past_round_and_match_deadlines(self):
        class FoodWorld(DemoWorld):
            def __init__(self):
                super().__init__()
                self.food = 11
                self.held = "iron_pickaxe"
                self.bag[self.held] = 1
                self.attack_started = None

            async def __call__(self, request):
                name = request.url.path.split("/api/v1/")[-1]
                if name == "status":
                    return self.ok(ready=self.online, alive=self.online, dimension="overworld", pos=self.pos,
                                   health=20, food=self.food, busy=None, on_ground=True, in_water=False,
                                   held_controls=None, blocking=False, using_item=None,
                                   held={"name": self.held} if self.held else None)
                if name == "attack":
                    self.attack_started = time.time()
                    await asyncio.sleep(max(0, self.finish - time.time()) + 0.02)
                    self.bag["cooked_beef"] += 1
                    self.calls.append((name, json.loads(request.content)))
                    return self.ok(killed=True)
                if name == "use_item":
                    args = json.loads(request.content)
                    self.calls.append((name, args))
                    self.bag[args["item"]] -= 1
                    self.food = 20
                    self.held = None
                    return self.ok(used={"name": args["item"], "count": 1})
                return await super().__call__(request)

        for stage in (8, 9):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as directory:
                world = FoodWorld()
                journal = Journal(Path(directory) / "game.sqlite3", "food-deadlines")
                await journal.initialize()
                state = {"server": None, "stage": stage, "portals": {}, "eyes": []}
                if stage == 8:
                    state["overworld_work"] = {"round": {"until": time.time() - 1}}
                await journal.event("成就路线检查点", state=state)
                async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(world)) as api:
                    runtime = Runtime(api, Observer(api, interval=0.02), Probe(api), journal,
                                      competition_route=True, logger=None)

                    async def hunt(_):
                        if world.attack_started is not None:
                            return None
                        if stage == 9:
                            await asyncio.sleep(max(0, world.finish - time.time()) + 0.02)
                        return Action("attack", {"entity_id": 7}, "补充食物", "combat", "beef", target_entity=7)

                    start, world.finish = await journal.open_run(time.time(), 1, {})
                    with patch.object(runtime.strategy, "hunt", side_effect=hunt):
                        self.assertEqual(await asyncio.wait_for(runtime.run(start, world.finish), 5), "时间到")

                if stage == 8:
                    self.assertLess(world.attack_started, world.finish)
                else:
                    self.assertGreaterEqual(world.attack_started, world.finish)
                actions = [name for name, _ in world.calls if name in {"attack", "use_item", "equip", "auth/logout"}]
                self.assertEqual(actions, ["attack", "use_item", "equip", "auth/logout"])
                self.assertEqual(world.food, 20)
                self.assertEqual(world.held, "iron_pickaxe")

    async def test_food_supply_waits_for_controls_and_rechecks_health_at_dispatch(self):
        api = SimpleNamespace(session=1, act=AsyncMock())
        observer = Observer(api)
        status = {"ready": True, "alive": True, "pos": [0.5, 64, 0.5], "on_ground": True,
                  "food": 11, "health": 12, "busy": None, "blocking": False, "using_item": None,
                  "held_controls": {"keys": ["forward"], "release_in_ms": 200}}
        observer.publish(status)
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)
        action = Action("use_item", {"item": "beef"}, "进食恢复", "food", "beef", food_supply=True)
        inventory = {"items": [{"name": "beef", "count": 1}]}
        deadline = time.monotonic() + 2
        journal = SimpleNamespace(start_action=AsyncMock(), finish_action=AsyncMock())
        executor = Executor(api, observer, probe, journal, strategy)
        self.assertEqual(await executor.perform(action, observer.latest, inventory, deadline), "skipped")
        journal.start_action.assert_not_awaited()

        status = {**status, "held_controls": None}
        observer.publish(status)

        async def start(_):
            observer.publish({**status, "health": 13})
            return 1

        journal.start_action.side_effect = start
        self.assertEqual(await executor.perform(action, observer.latest, inventory, deadline), "skipped")
        journal.finish_action.assert_awaited_once()
        api.act.assert_not_awaited()

        snap = observer.latest
        strategy.enter(snap)
        strategy.mine_exit.floor_repair = (1, 63, 0), (0, 64, 0)
        repair = Action("place", {}, "回填矿道底板", "place", "cobblestone")
        food_inventory = {"items": [{"name": "bread", "count": 1}]}
        with patch.object(strategy, "restore_mine_floor", new=AsyncMock(return_value=repair)):
            candidate, = await strategy.candidates(snap, food_inventory, set(), {})
        self.assertEqual(candidate.action, repair)
        strategy.mine_exit.floor_repair = None
        candidate, = await strategy.candidates(snap, food_inventory, set(), {})
        self.assertEqual((candidate.action.verify, candidate.action.item), ("food", "bread"))

    async def test_food_supply_uses_furnace_without_blocking_other_work_or_reclaiming_early(self):
        point = (1, 64, 0)
        api = SimpleNamespace(session=1, observe=AsyncMock(return_value={"name": "furnace"}))
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "on_ground": True, "food": 15, "health": 18})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        strategy.enter(snap)
        strategy.placed_stations[point] = "furnace"
        strategy.used_stations.add(point)

        def view(sections):
            strategy.furnaces[point] = time.monotonic(), {"sections": sections, "info": {"burning": True}}

        with patch.object(strategy, "station", new=AsyncMock(return_value=point)), patch.object(
            strategy, "work_block_reachable", new=AsyncMock(return_value=True),
        ):
            view({"input": [{"name": "raw_iron", "count": 1}]})
            self.assertIsNone(await strategy.supplies(snap, {}, Counter(beef=1)))

            view({})
            load = await strategy.supplies(snap, {}, Counter(beef=1))
            self.assertEqual(load.args["ops"], [{"op": "put", "item": "beef", "count": 1, "to": "input"}])
            strategy.record_station_action(load)
            view({"input": [{"name": "beef", "count": 1}]})
            self.assertIsNone(await strategy.supplies(snap, {}, Counter()))
            self.assertFalse(strategy.waiting_for_furnace)
            self.assertIsNone(await strategy.reclaim_station(snap, {}, (4, 64, 0), departing=True))

            probe.defer(FOOD_SUPPLY, point, 0)
            view({"output": [{"name": "cooked_beef", "count": 1}]})
            take = await strategy.supplies(snap, {}, Counter())
            self.assertEqual((take.name, take.item, take.verify), ("window/act", "cooked_beef", "gain"))
            strategy.record_station_action(take)
            self.assertNotIn(point, strategy.food_batches)

    async def test_eating_restores_unique_main_hand_and_preserves_offhand(self):
        status = {"ready": True, "alive": True, "pos": [0.5, 64, 0.5], "on_ground": True,
                  "food": 15, "health": 20, "busy": None, "blocking": False, "using_item": None,
                  "held_controls": None, "held": {"name": "iron_pickaxe"}, "offhand": {"name": "shield"}}
        original = {"items": [{"name": "iron_pickaxe", "count": 1}, {"name": "bread", "count": 1}],
                    "held": status["held"], "offhand": status["offhand"]}
        current = {**original, "items": original["items"][:1]}
        calls = []

        async def act(name, args):
            calls.append((name, args))
            if name == "use_item":
                status.update(food=20, held=None)
                current["held"] = None
            elif name == "equip":
                current["held"] = status["held"] = {"name": args["item"]}
            observer.publish(dict(status))
            return {"ok": True}

        api = SimpleNamespace(session=1, act=act, observe=AsyncMock(side_effect=lambda _: current.copy()))
        observer = Observer(api)
        observer.publish(dict(status))
        observer.status_after = AsyncMock(side_effect=lambda *_: observer.latest.status)
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "actions.sqlite3", "food")
            await journal.initialize()
            executor = Executor(api, observer, probe, journal, strategy)
            food = await strategy.supplies(observer.latest, original, Counter(bread=1))
            result = await executor.perform(food, observer.latest, original, time.monotonic() + 5)
        self.assertEqual(result, "success")
        self.assertEqual(calls, [("use_item", {"item": "bread", "timeout": 2500}),
                                 ("equip", {"item": "iron_pickaxe", "slot": "hand"})])
        self.assertEqual(current["offhand"], {"name": "shield"})

    async def test_timed_out_food_waits_without_stop_and_reconciles_consumption(self):
        status = {"ready": True, "alive": True, "pos": [0.5, 64, 0.5], "food": 15,
                  "busy": "use_item", "held_controls": None, "using_item": {"name": "bread"}}
        api = SimpleNamespace(session=1, act=AsyncMock(), observe=AsyncMock(return_value={"items": []}))
        observer = Observer(api)
        observer.publish(status)
        observer.status_after = AsyncMock(side_effect=lambda *_: observer.latest.status)
        probe = Probe(api)
        probe.enter(observer.latest)
        journal = SimpleNamespace(finish_action=AsyncMock())
        executor = Executor(api, observer, probe, journal, Strategy(api, probe))
        action = Action("use_item", {"item": "bread"}, "进食恢复", "food", "bread", food_supply=True)
        executor.pending[1] = {"action": action.serialize(), "before": {"food": 15, "count": 1}}

        await executor.reconcile(observer.latest)
        self.assertIn(1, executor.pending)
        journal.finish_action.assert_not_awaited()
        observer.publish({**status, "busy": None, "using_item": None})
        await executor.reconcile(observer.latest)
        self.assertNotIn(1, executor.pending)
        self.assertEqual(journal.finish_action.await_args.args[1]["状态"], "已确认")
        api.act.assert_not_awaited()

    async def test_attack_replans_quickly_after_reaching_the_swing_limit(self):
        for reason, cooldown in (("max_hits", 1), ("out_of_reach", 1), ("blocked_by_wall", 30)):
            with self.subTest(reason=reason):
                async def act(name, args):
                    self.assertEqual((name, args["entity_id"]), ("attack", 42))
                    return {"killed": False, "hits": 4 if reason == "max_hits" else 0, "stop_reason": reason}

                api = SimpleNamespace(session=1, act=act)
                observer = Observer(api)
                observer.publish({"ready": True, "alive": True, "pos": [0.5, 64, 0.5], "on_ground": True})
                probe = Probe(api)
                probe.enter(observer.latest)
                with tempfile.TemporaryDirectory() as directory:
                    journal = Journal(Path(directory) / "test.sqlite3", "捕猎回执")
                    await journal.initialize()
                    executor = Executor(api, observer, probe, journal, Strategy(api, probe))
                    action = Action("attack", {"entity_id": 42}, "补充食物", "combat", "beef",
                                    evidence=(1, 64, 0), target_entity=42)
                    result = await executor.perform(action, observer.latest, {}, time.monotonic() + 3)
                    self.assertEqual(result, "failed")
                    rows = await journal.export()
                    receipt = next(row["数据"] for row in rows if row["类型"] == "攻击回执")
                    self.assertEqual((receipt["停止原因"], receipt["已击杀"]), (reason, False))
                self.assertAlmostEqual(probe.defer_remaining("attack", 42), cooldown, delta=0.5)

    async def test_short_mineral_pickup_checks_only_the_cells_on_its_route(self):
        calls = []
        supports = {(1, 63, 0): "stone", (2, 63, 0): "stone"}

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": [{"item": "coalx1", "pos": [1.5, 64.1, 0.5]}]}
            point = tuple(args["pos"])
            calls.append(point)
            return {"name": supports.get(point, "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)

        action = await strategy.pickup(snap, "coal")
        self.assertEqual((action.name, action.item, action.evidence, action.args["timeout"]),
                         ("move_to", "coal", (1, 64, 0), 5000))
        self.assertCountEqual(calls, [(1, 63, 0), (1, 64, 0), (1, 65, 0)])

        dropped = (2.8, 64.1, 0.5)
        self.assertEqual(await strategy.safe_pickup_stand(snap, dropped), (2, 64, 0))
        supports[(1, 63, 0)] = "water"
        probe.invalidate()
        self.assertIsNone(await strategy.safe_pickup_stand(snap, dropped))

    async def test_diamond_route_recovers_iron_from_a_low_alcove_using_an_adjacent_safe_stand(self):
        blocks = {(0, 63, 0): "stone", (1, 63, 0): "stone", (2, 63, 0): "stone",
                  (2, 65, 0): "stone", (1, 66, 0): "stone"}

        async def observe(name, args):
            if name == "get_entities":
                return {"entities": [{"item": "raw_ironx1", "pos": [2.1, 64.1, 0.5]}]}
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": [0.5, 64, 0.5], "on_ground": True, "dimension": "overworld"})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        action = await strategy.pickup(snap, "diamond")
        self.assertEqual((action.name, action.evidence), ("move_to", (1, 64, 0)))
        blocks[(1, 63, 0)] = "water"
        probe.invalidate()
        self.assertIsNone(await strategy.pickup(snap, "diamond"))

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
        ores = {point for point, name in world.blocks.items() if name == "iron_ore"}
        result = await run_demo(goal="raw_iron", from_empty=True, world=world)
        self.assertEqual(result["结果"], "目标完成")
        for item in ("wooden_pickaxe", "stone_pickaxe", "raw_iron"):
            self.assertEqual(world.bag[item], 1)
        dug = [tuple(args["pos"]) for name, args in world.calls if name == "dig"]
        self.assertTrue(any(point in dug and world.block(point) == "air" for point in ores))

    async def test_from_empty_inventory_rejects_preexisting_raw_iron(self):
        world = DemoWorld()
        world.bag["raw_iron"] = 1
        result = await run_demo(goal="raw_iron", from_empty=True, world=world)
        self.assertIn("起始背包非空", result["结果"])
        self.assertFalse(any(name in {"dig", "craft", "move_to"} for name, _ in world.calls))

    async def test_iron_pickaxe_after_lost_craft_reply(self):
        world = DemoWorld()
        result = await run_demo(lost_reply=True, world=world)
        self.assertEqual(result["结果"], "目标完成")
        self.assertEqual(result["铁镐"], 1)
        self.assertEqual(world.bag["shield"], 1)
        self.assertEqual(result["工作台合成次数"], 1)
        self.assertEqual(result["报告"]["草案原始分"], 20)
        window_calls = [name for name, _ in world.calls if name.startswith("window/")]
        self.assertEqual(window_calls[0], "window/view")
        self.assertEqual(window_calls.count("window/view"), 2)
        self.assertGreaterEqual(window_calls.count("window/act"), 6)

    async def test_checkpoint_preserves_match_deadline_and_scores(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "场次")
            await journal.initialize()
            start = time.time()
            original_window = await journal.open_run(start, 28800, {"角色": "测试"})
            self.assertEqual(await journal.open_run(start + 60, 28800, {"角色": "测试"}), original_window)
            await journal.score([("progress", start, 5), ("progress", start + 1, 5)])
            report = await journal.report()
            self.assertEqual(report["草案原始分"], 5)
            self.assertEqual(report["事件统计"]["成就完成"], 1)

    async def test_practice_can_resume_an_expired_run_without_a_time_limit(self):
        world = DemoWorld()
        world.bag["oak_log"] = 1
        url = "http://demo/api/v1"
        settings = {"MC_AGENT_API_URL": url, "MC_AGENT_USERNAME": "demo", "MC_AGENT_PASSWORD": "demo"}
        profile = {"目标": "oak_log", "接口": url, "角色": "demo", "边界": [], "条件": [], "练习": True}

        @asynccontextmanager
        async def connect(args, settings):
            async with GameClient(url, "demo", "demo", transport=httpx.MockTransport(world)) as api:
                yield api

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "runtime.sqlite3", "expired-practice")
            await journal.initialize()
            start = time.time() - 60
            await journal.open_run(start, 1, profile)
            await journal.score([("progress", start, 5)])
            args = options(["--state-dir", directory, "--run-id", journal.run_id, "run",
                            "--practice", "--goal-item", "oak_log", "--duration", "0"])
            output = io.StringIO()
            with (patch("mc_harness.__main__.load_settings", return_value=settings),
                  patch("mc_harness.__main__.game_connection", connect),
                  patch("mc_harness.__main__.Observer", side_effect=lambda api: Observer(api, interval=0.025)),
                  redirect_stdout(output)):
                self.assertEqual(await asyncio.wait_for(main(args), 8), 0)
            self.assertIn("目标完成", output.getvalue())
            self.assertEqual(await journal.open_run(time.time(), 28800, profile), (start, math.inf))
            self.assertEqual((await journal.report())["草案原始分"], 5)

    async def test_unlimited_hybrid_model_receives_a_time_limit_description(self):
        messages = []

        async def respond(request):
            messages.extend(json.loads(request.content)["messages"])
            return httpx.Response(200, json={"choices": [{"message": {"content": "A"}}]})

        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "runtime.sqlite3", "unlimited-hybrid")
            await journal.initialize()
            advisor = Advisor("http://demo/v1", "token", "model", journal, transport=httpx.MockTransport(respond))
            try:
                candidates = [Candidate("采木", move((1, 64, 0), "采木"), 1),
                              Candidate("采矿", move((0, 64, 1), "采矿"), 1)]
                self.assertEqual(await advisor.choose({}, candidates, remaining=math.inf, bag={}), 0)
            finally:
                await advisor.close()
        self.assertIn("本场不限时", messages[-1]["content"])

    async def test_diamond_excavation_lets_the_api_choose_between_backpack_picks(self):
        ore = (1, -5, 0)
        stone = {"name": "stone_pickaxe", "count": 1}

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "deepslate_diamond_ore", "pos": ore}]}
            point = tuple(args["pos"])
            return {"name": "stone" if point[1] == -6 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, -5, 0.5),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False)
        ordinary = Action("dig", {}, "开凿石层", "dig", block="stone")
        for name in ("iron_pickaxe", "diamond_pickaxe", "netherite_pickaxe"):
            with self.subTest(pick=name):
                highest = {"name": name, "count": 1}
                inventory = {"items": [highest, stone], "held": stone, "offhand": {"name": "shield"}}
                with patch.object(strategy, "need", return_value=ordinary):
                    choices = await strategy.candidates(snap, inventory, set(), {}, goal="diamond")
                self.assertEqual(choices[0].action, ordinary)
                mining = await strategy.gather(snap, inventory, Counter({name: 1, "stone_pickaxe": 1}), "diamond")
                self.assertEqual((mining.name, mining.evidence), ("dig", ore))
                self.assertNotIn("tool", mining.args)

                legacy = {"items": [stone], "held": stone, "offhand": highest}
                self.assertIsNone(await strategy.gather(
                    snap, legacy, Counter(stone_pickaxe=1), "diamond", local_only=True))

    async def test_worn_stone_pick_prepares_a_spare_without_taking_reserved_iron(self):
        strategy = Strategy(None, Probe(None))
        stone = {"name": "stone_pickaxe", "count": 1, "durability_used": 108}
        iron = {"name": "iron_pickaxe", "count": 1, "durability_used": 25}
        inventory = {"items": [stone], "held": stone, "offhand": iron}
        bag = Counter(stone_pickaxe=1)
        with patch.object(strategy, "need", return_value=move((0, 12, 0), "找木料")):
            action = await strategy.prepare_spare_pickaxe(None, inventory, bag, "diamond")
        self.assertEqual(action.name, "move_to")
        self.assertIn("准备备用镐", action.summary)

    async def test_diamond_search_picks_up_iron_along_the_way_without_chasing_it(self):
        ore, diamond = (1, -5, 0), (0, -5, 1)
        blocks = {ore: "deepslate_iron_ore", diamond: "deepslate_diamond_ore"}
        air = {(0, -5, 0), (0, -4, 0), (1, -4, 0), (0, -4, 1)}

        async def observe(_, args):
            point = tuple(args["pos"])
            return {"name": blocks.get(point, "air" if point in air else "deepslate")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, -5, 0.5),
                               status={"on_ground": True}, hostiles=())
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        inventory = {"held": {"name": "iron_pickaxe"}}
        bag = Counter(iron_pickaxe=1, coal=2)
        with (patch.object(probe, "ore_candidates", return_value=([], set())) as targets,
              patch.object(strategy, "tunnel", return_value=None) as tunnel):
            probe.cube_ores[ore] = "deepslate_iron_ore"
            action = await strategy.gather(snap, inventory, bag, "diamond")
            self.assertEqual((action.name, action.item, action.evidence), ("dig", "raw_iron", ore))
            targets.return_value = ([("deepslate_diamond_ore", diamond)], {diamond})
            action = await strategy.gather(snap, inventory, bag, "diamond")
            self.assertEqual((action.name, action.item), ("dig", "diamond"))
            targets.return_value = ([], set())
            probe.cube_ores = {(5, -5, 0): "deepslate_iron_ore"}
            self.assertIsNone(await strategy.gather(snap, inventory, bag, "diamond"))
            self.assertIsNone(tunnel.call_args.kwargs["toward"])

    async def test_resume_restores_workstations_from_confirmed_actions_in_the_same_world(self):
        table, reclaimed, foreign = (1, 64, 0), (2, 64, 0), (3, 64, 0)
        before = {"server": "mock", "dimension": "overworld", "death": None}
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "场次")
            await journal.initialize()
            actions = (
                Action("place", {}, "放置工作台", "place", "crafting_table", evidence=table),
                Action("craft", {}, "制作铁镐", "gain", "iron_pickaxe", evidence=table),
                Action("place", {}, "放置熔炉", "place", "furnace", evidence=reclaimed),
                Action("dig", {}, "回收熔炉", "dig", "furnace", block="furnace", evidence=reclaimed),
                Action("place", {}, "放置工作台", "place", "crafting_table", evidence=foreign),
                move((0, 63, -1), "走过的安全台阶"),
            )
            for action in actions:
                scope = {**before, "server": "other"} if action.evidence == foreign else before
                ident = await journal.start_action({"action": action.serialize(), "before": scope})
                await journal.finish_action(ident, {"状态": "已确认"})
            strategy = Strategy(None, Probe(None))
            executor = Executor(None, None, strategy.probe, journal, strategy)
            await executor.restore_confirmed_state(SimpleNamespace(scope=(2, "mock", "overworld", None)))
            self.assertEqual(strategy.placed_stations, {table: "crafting_table"})
            self.assertEqual(strategy.used_stations, {table})
            self.assertEqual(list(strategy.probe.walked), [(0, 63, -1)])

    async def test_model_reservation_recovers_stale_record_without_releasing_new_owner(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.sqlite3"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE model_requests (slot TEXT PRIMARY KEY, run TEXT NOT NULL)")
                db.execute("INSERT INTO model_requests VALUES ('slot', '旧场次')")
            db.close()
            journal = Journal(path, "新场次")
            await journal.initialize()
            now = time.time()
            self.assertTrue(await journal.reserve_model("slot", now + 100))
            self.assertFalse(await journal.reserve_model("slot", now + 200))
            await journal.release_model("slot", 0)
            self.assertFalse(await journal.reserve_model("slot", now + 200))
            await journal.release_model("slot", now + 100)
            self.assertTrue(await journal.reserve_model("slot", now + 200))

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

    async def test_model_wait_ends_on_damage_and_keeps_the_request_slot(self):
        entered = asyncio.Event()
        release = asyncio.Event()

        async def transport(request):
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"choices": [{"message": {"content": "A"}}]})

        observer = Observer(SimpleNamespace(session=1))
        status = {"ready": True, "alive": True, "pos": [0, 64, 0], "health": 20}
        observer.publish(status)
        scope, serial = observer.latest.scope, observer.danger
        action = Action("dig", {}, "挖矿", "dig")
        candidates = [Candidate("甲", action, 1), Candidate("乙", action, 1)]
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "场次")
            await journal.initialize()
            advisor = Advisor("http://mock/v1", "mock", "qwen", journal, transport=httpx.MockTransport(transport))
            self.assertEqual(advisor.limit, 3)
            try:
                selection = asyncio.create_task(advisor.choose(
                    status, candidates, remaining=9,
                    abort=lambda: observer.wait_until_unsafe(scope, serial, lambda snap: False),
                ))
                await asyncio.wait_for(entered.wait(), timeout=1)
                observer.publish({**status, "health": 18})
                self.assertIsNone(await asyncio.wait_for(selection, timeout=1))
                self.assertFalse(advisor.active.done())
                self.assertIsNone(await advisor.choose(status, candidates, remaining=9))
                release.set()
                await advisor.active
            finally:
                await advisor.close()

    async def test_visible_scan_clips_the_entire_cube(self):
        points = [(-13, 76, 12), (-12, 76, 12), (12, 52, -12), (0, 64, 13)]
        scans = []

        async def observe(name, args):
            self.assertEqual((name, args["radius"]), ("find_blocks", 23))
            scans.append(name)
            return {"blocks": [{"name": "iron_ore", "pos": point} for point in points]}

        api = SimpleNamespace(session=1, observe=observe)
        scope = (1, "mock", "overworld", None)
        snap = SimpleNamespace(scope=scope, pos=(0.1, 64.5, 0.9))
        probe = Probe(api)
        probe.enter(snap)
        hits = await probe.visible(snap, {"iron_ore"})
        self.assertEqual({point for _, point in hits}, set(points[1:3]))
        self.assertEqual(probe.recent_visible(snap, "iron_ore"), hits)
        self.assertEqual(await probe.visible(snap, {"iron_ore"}), hits)
        self.assertEqual(len(scans), 1)
        probe.invalidate()
        self.assertEqual(probe.recent_visible(snap, "iron_ore"), [])
        self.assertEqual(await probe.visible(snap, {"iron_ore"}), hits)
        self.assertEqual(len(scans), 2)
