import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from mc_harness.execution import Executor
from mc_harness.journal import Journal
from mc_harness.navigation import Edge, search
from mc_harness.probe import Probe
from mc_harness.strategy import PASSAGE_ENTRY, Strategy, move
from mc_harness.world import Observer, stand_position


class NavigationTests(unittest.IsolatedAsyncioTestCase):
    async def test_equal_cost_route_prefers_fewer_changes(self):
        start, goal = (0, 64, 0), (1, 64, 1)
        north, east = (0, 64, 1), (1, 64, 0)
        graph = {start: ((north, 2, 1), (east, 2, 0)), north: ((goal, 1, 0),), east: ((goal, 1, 0),)}

        async def neighbors(state):
            for point, cost, changes in graph.get(state.point, ()):
                yield Edge(replace(state, point=point), "walk", cost, changes)

        async def accepts(state):
            return state.point == goal

        result = await search(start, {goal}, neighbors, accepts)
        self.assertEqual(([edge.state.point for edge in result.steps], result.cost), ([east, goal], 3))

    async def test_mine_uses_a_farther_old_junction_to_reach_a_different_ore_face(self):
        home, dead = (0, 64, 0), (1, 64, 0)
        first, turn, stand = (0, 64, 1), (1, 64, 1), (2, 64, 1)
        ore = (2, 65, 0)
        air = {(x, h, z) for x, y, z in (home, first, turn, stand) for h in (y, y + 1)}
        blocks = {p: "air" for p in air}
        blocks[ore] = "diamond_ore"

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": blocks.get(tuple(args["pos"]), "deepslate")}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        for start, landing in ((home, dead), (home, first), (first, turn), (turn, stand)):
            strategy.record_passage_action(move(landing, PASSAGE_ENTRY), stand_position(start))

        action = await strategy.return_toward_vein(snap, {}, Counter(), ore)
        self.assertEqual(action.evidence, first)
        self.assertEqual(action.route["goal"], stand)
        self.assertEqual(action.route["target"], ore)
        executor = Executor(api, observer, probe, None, strategy)
        self.assertTrue(await executor.precheck(action, snap))

        blocks[first] = "water"
        self.assertFalse(await executor.precheck(action, snap))

    async def test_wood_walk_has_a_hard_detour_budget(self):
        start, goal = (0, 64, 0), (2, 64, 0)
        detour = ((0, 64, 1), (0, 64, 2), (0, 64, 3), (1, 64, 3),
                  (2, 64, 3), (2, 64, 2), (2, 64, 1), goal)
        graph = dict(zip((start, *detour), detour))

        async def neighbors(state):
            if state.point in graph:
                yield Edge(replace(state, point=graph[state.point]), "walk", 1)

        async def accepts(state):
            return state.point == goal

        self.assertIsNone(await search(start, {goal}, neighbors, accepts, radius=12, extra_steps=4))
        self.assertEqual((await search(start, {goal}, neighbors, accepts)).cost, 8)

    async def test_equal_distance_new_room_advances_but_rewalking_it_does_not(self):
        start, ore, landing = (0, 64, 0), (2, 67, 0), (-1, 65, 0)

        async def accepts(state):
            return False

        async def find(kind):
            async def neighbors(state):
                if state.point == start:
                    yield Edge(replace(state, point=landing), kind, 2)

            return await search(start, {ore}, neighbors, accepts, allow_progress=True, allow_passage_plateau=True)

        self.assertEqual((await find("passage")).goal, landing)
        self.assertIsNone(await find("walk"))

    async def test_same_run_resumes_a_confirmed_tunnel_and_remaining_vein(self):
        start, landing, ore = (0, 64, 0), (1, 64, 0), (2, 65, 0)
        api = SimpleNamespace(session=1)
        observer = Observer(api)
        observer.publish({"pos": stand_position(landing), "dimension": "overworld", "on_ground": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
        before = {"pos": stand_position(start), "server": snap.scope[1], "dimension": snap.scope[2],
                  "death": snap.scope[3], "count": 0}
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "same-run")
            await journal.initialize()
            executor = Executor(api, observer, probe, journal, strategy)
            for action in (move(landing, PASSAGE_ENTRY),
                           strategy.dig_action(ore, "diamond_ore", "diamond", "采钻石")):
                entry = {"action": action.serialize(), "before": before}
                ident = await journal.start_action(entry)
                executor.pending[ident] = entry
                await executor.finish(ident, action, "已确认", elapsed=0.2)

            restored = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
            await Executor(api, observer, probe, journal, restored).restore_confirmed_state(snap)
            self.assertIn(landing, restored.passage_links[start])
            self.assertEqual(restored.vein_item, "diamond")
            self.assertEqual(restored.vein_frontier, strategy.vein_frontier)
            self.assertIn((2, 64, 0), restored.vein_frontier)
            self.assertIsNone(restored.mined_drop)
            report = (await journal.report())["移动与施工"]
            self.assertEqual((report["到站次数"], report["挖掘次数"], report["移动耗时秒"]), (1, 1, 0.2))
