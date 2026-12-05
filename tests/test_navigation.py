import tempfile
import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mc_harness.execution import Executor
from mc_harness.journal import Journal
from mc_harness.navigation import Edge, SurfaceCrossing, Terrain, follows_walk, search
from mc_harness.probe import Probe
from mc_harness.safety import danger
from mc_harness.strategy import Strategy, move
from mc_harness.world import Observer, stand_position


class NavigationTests(unittest.IsolatedAsyncioTestCase):
    def test_walk_accepts_a_grounded_step_down_before_the_feet_fall(self):
        origin, landing = (0, 64, 0), (1, 63, 0)

        self.assertTrue(follows_walk(origin, [landing], (1, 64, 0), airborne=False))
        self.assertTrue(follows_walk(origin, [landing], (1, 63, 0), airborne=False))
        self.assertFalse(follows_walk(origin, [landing], (1, 65, 0), airborne=False))
        self.assertFalse(follows_walk(origin, [landing], (2, 64, 0), airborne=False))

    def test_walk_accepts_touching_the_higher_step_before_crossing_the_cell_boundary(self):
        origin, landing = (0, 63, 0), (1, 64, 0)

        self.assertTrue(follows_walk(origin, [landing], (0, 64, 0), airborne=False))
        self.assertTrue(follows_walk(origin, [landing], (1, 64, 0), airborne=False))
        self.assertFalse(follows_walk(origin, [landing], (0, 65, 0), airborne=False))
        self.assertFalse(follows_walk(origin, [landing], (-1, 64, 0), airborne=False))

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

    async def test_partial_route_avoids_recent_stops_but_a_complete_route_can_use_them(self):
        start, junction, old_stop, fresh_stop, goal = ((x, 64, 0) for x in range(5))
        graph = {start: junction, junction: old_stop, old_stop: fresh_stop, fresh_stop: goal}
        visited = {junction, old_stop}

        async def neighbors(state):
            if state.point in graph:
                yield Edge(replace(state, point=graph[state.point]), "walk", 1)

        async def accepts(state):
            return state.point == goal and reachable

        reachable = False
        route = await search(start, {goal}, neighbors, accepts, allow_progress=True,
                             progress_avoid=visited | {goal})
        self.assertEqual((route.goal, route.complete), (fresh_stop, False))
        reachable = True
        route = await search(start, {goal}, neighbors, accepts, allow_progress=True,
                             progress_avoid=visited | {goal})
        self.assertEqual((route.goal, route.complete), (goal, True))
        self.assertEqual([edge.state.point for edge in route.steps][:2], [junction, old_stop])

    async def test_partial_route_cannot_claim_a_floor_needed_for_backfill(self):
        start, under_ore, alternative, beyond, goal = ((x, 64, 0) for x in range(5))
        floor = (1, 65, 0)

        async def neighbors(state):
            if state.point == start:
                yield Edge(replace(state, point=under_ore, opened=frozenset({floor})), "passage", 1)
                yield Edge(replace(state, point=alternative), "passage", 2)
            if state.point == under_ore:
                yield Edge(replace(state, point=beyond), "passage", 1)

        async def accepts(state):
            return False

        route = await search(start, {goal}, neighbors, accepts, progress_avoid={under_ore},
                             allow_progress=True, protected_progress_cells={floor})
        self.assertEqual((route.goal, route.complete), (alternative, False))

    async def test_surface_crossing_requires_breathable_still_water_and_a_dry_landing(self):
        start, goal = (0, 63, 0), (5, 63, 0)
        blocks = {(x, 62, z): "water" for x in range(1, 5) for z in range(-3, 4)}

        async def observe(name, args):
            point = tuple(args["pos"])
            value = blocks.get(point, "sand" if point[1] == 62 else "air")
            return value if isinstance(value, dict) else {"name": value}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "pos": stand_position(start), "on_ground": True,
                          "move_to_require_full_path": True, "move_to_path_corridor": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        strategy.enter(snap)
        action = await strategy.approach_over_water(snap, goal)
        self.assertEqual((action.name, action.verify, action.evidence), ("move_to", "surface_move", goal))
        self.assertEqual(action.args["range"], 0)
        self.assertIs(action.args["allow_partial"], False)
        self.assertIs(action.args["require_full_path"], True)
        self.assertEqual(action.args["path_corridor"]["min_y"], 62)
        self.assertGreater(action.args["path_corridor"]["width"], 1)
        executor = Executor(api, observer, probe, SimpleNamespace(event=AsyncMock()), strategy)
        self.assertTrue(await executor.precheck(action, snap))
        observer.publish({**snap.status, "move_to_require_full_path": False})
        self.assertFalse(await executor.precheck(action, observer.latest))

        observer.publish({**snap.status, "pos": (1.2, 62.6, 0.5), "in_water": True, "on_ground": False})
        swimming = observer.latest
        crossing = await strategy.continue_surface_crossing(swimming)
        self.assertEqual((crossing.name, crossing.verify, crossing.evidence), ("move_to", "surface_move", goal))
        self.assertTrue(await executor.precheck(crossing, swimming))
        self.assertFalse(executor.left_planned_movement(crossing, swimming))
        self.assertTrue(executor.left_planned_movement(
            replace(crossing, verify="move", route={"kind": "pathfinder"}), swimming))
        observer.publish({**swimming.status, "pos": (1.2, 62.6, 2.0)})
        self.assertTrue(executor.left_planned_movement(crossing, observer.latest))
        self.assertFalse(await executor.precheck(crossing, observer.latest))

        before = {"pos": snap.pos, "server": snap.scope[1], "dimension": snap.scope[2], "death": snap.scope[3]}
        observer.status_after = AsyncMock(return_value=swimming.status)
        self.assertFalse(await executor.verify(crossing, before, {}, swimming))
        observer.status_after.return_value = {"pos": stand_position(goal), "on_ground": False}
        self.assertFalse(await executor.verify(crossing, before, {}, swimming))
        observer.status_after.return_value = {"pos": stand_position(goal), "on_ground": True}
        self.assertTrue(await executor.verify(crossing, before, {}, swimming))

        blocks[2, 62, 1] = {"name": "water", "properties": {"level": 2}}
        terrain = Terrain(probe, snap, renewed=True)
        self.assertIsNone(await terrain.surface_lane(snap.pos, stand_position(goal), 62, drift=1.2))
        blocks[2, 62, 1] = "water"
        for obstacle in ({"name": "water", "properties": {"level": 2}}, {"name": "bubble_column"}, {"name": "lava"}):
            blocks[2, 62, 0] = obstacle
            terrain = Terrain(probe, snap, renewed=True)
            self.assertIsNone(await terrain.surface_lane(snap.pos, stand_position(goal), 62))
        blocks[2, 62, 0] = "water"
        blocks[2, 63, 0] = "water"
        self.assertFalse(await executor.precheck(action, snap))
        observer.publish({"dimension": "overworld", "pos": (2.5, 62.6, 0.5), "in_water": True, "oxygen": 10})
        air = await strategy.continue_surface_crossing(observer.latest)
        self.assertEqual((air.verify, air.args), ("surface_air", {"jump": True, "ms": 700}))

        blocks.pop((2, 63, 0))
        probe.invalidate()
        near_shore = {**swimming.status, "pos": (4.6, 62.7, 0.5), "submerged": False}
        observer.publish({**near_shore, "oxygen": 12})
        climb = await strategy.continue_surface_crossing(observer.latest)
        self.assertEqual((climb.name, climb.verify), ("control", "surface_air"))
        self.assertTrue(await executor.precheck(climb, observer.latest))

        observer.publish({**near_shore, "oxygen": 7})
        snap = observer.latest
        self.assertEqual(danger(snap, probe), "缺氧")
        climb = await strategy.recover(snap, {}, "缺氧")
        self.assertEqual((climb.name, climb.verify, climb.evidence, climb.emergency),
                         ("move_to", "surface_move", goal, True))
        self.assertEqual(climb.args["timeout"], 1200)
        self.assertTrue(await executor.precheck(climb, snap))

        strategy.surface_crossing = None
        air = await strategy.recover(snap, {}, "缺氧")
        self.assertEqual((air.verify, air.emergency), ("surface_air", True))
        self.assertTrue(await executor.precheck(air, snap))

        executor.journal.finish_action = AsyncMock()
        await executor.finish(1, crossing, "未完成", reason="path_not_found")
        self.assertGreater(probe.defer_remaining("surface_move", goal), 25)
        self.assertFalse(probe.deferred("move_to", goal))
        self.assertFalse(probe.deferred("surface_move", start))

    async def test_ordinary_move_to_can_swim_and_still_requires_a_dry_arrival(self):
        start, bank = (0, 63, 0), (5, 63, 0)

        async def observe(name, args):
            x, y, _ = args["pos"]
            return {"name": ("water" if 1 <= x <= 4 else "sand") if y == 62 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "pos": stand_position(start), "on_ground": True,
                          "move_to_require_full_path": True, "move_to_path_corridor": True, "move_to_allow_water": True})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe)
        strategy.enter(snap)
        dry_only = await strategy.resource_route(snap, None, (bank,), "靠近站位", dry_only=True)
        self.assertNotIn("allow_water", dry_only.args)
        self.assertIsNone(strategy.surface_crossing)
        crossing = await strategy.resource_route(snap, None, (bank,), "靠近站位")
        self.assertEqual((crossing.name, crossing.verify, crossing.evidence), ("move_to", "move", bank))
        self.assertTrue(crossing.args["allow_water"])
        self.assertTrue(crossing.args["require_full_path"])
        self.assertNotIn("path_corridor", crossing.args)
        self.assertTrue((await strategy.explore_action(snap, bank)).args["allow_water"])
        self.assertIsNone(strategy.surface_crossing)

        executor = Executor(api, observer, probe, SimpleNamespace(event=AsyncMock()), strategy)
        self.assertTrue(await executor.precheck(crossing, snap))
        observer.publish({**snap.status, "pos": (1.5, 62.4, .5), "in_water": True, "submerged": True,
                          "on_ground": False, "oxygen": 18})
        swimming = observer.latest
        self.assertFalse(executor.left_planned_movement(crossing, swimming))
        self.assertTrue(executor.left_planned_movement(dry_only, swimming))
        self.assertFalse(executor.threatened(crossing, swimming, observer.danger, in_flight=True))
        observer.publish({**swimming.status, "oxygen": 12})
        self.assertTrue(executor.threatened(crossing, observer.latest, observer.danger, in_flight=True))

        before = {"pos": snap.pos, "server": snap.scope[1], "dimension": snap.scope[2], "death": snap.scope[3]}
        observer.status_after = AsyncMock(return_value={**swimming.status, "pos": stand_position(bank)})
        self.assertFalse(await executor.verify(crossing, before, {}, snap))
        observer.status_after.return_value = {**snap.status, "pos": stand_position(bank)}
        self.assertTrue(await executor.verify(crossing, before, {}, snap))

    async def test_unplanned_water_reaches_a_checked_shore_before_resuming_the_task(self):
        shore = (0, 63, 0)
        water = {"name": "water", "properties": {"level": 0}}

        async def observe(name, args):
            if name != "get_block":
                return {}
            x, y, _ = args["pos"]
            return water if y == 62 and x > 0 else {"name": "sand" if y == 62 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        dry = {"dimension": "overworld", "pos": stand_position(shore), "on_ground": True,
               "move_to_require_full_path": True, "move_to_path_corridor": True}
        observer.publish(dry)
        probe = Probe(api)
        probe.enter(observer.latest)
        probe.remember_stand(observer.latest)
        strategy = Strategy(api, probe, continuous_approach=True)
        route = SimpleNamespace(candidates=AsyncMock(return_value=[]))

        observer.publish({**dry, "pos": (2.5, 62.6, 0.5), "on_ground": False, "in_water": True})
        swimming = observer.latest
        [candidate] = await strategy.candidates(swimming, {}, set(), {}, achievement_route=route)
        self.assertEqual((candidate.action.name, candidate.action.verify, candidate.action.evidence),
                         ("move_to", "surface_move", shore))
        self.assertTrue(await Executor(api, observer, probe, None, strategy).precheck(candidate.action, swimming))
        route.candidates.assert_not_awaited()

        observer.publish(dry)
        await strategy.candidates(observer.latest, {}, set(), {}, achievement_route=route)
        self.assertIsNone(strategy.surface_crossing)
        route.candidates.assert_awaited_once()

    async def test_deep_water_surfaces_even_when_the_oxygen_reading_is_unavailable(self):
        observer = Observer(SimpleNamespace(session=1))
        observer.publish({"dimension": "overworld", "pos": (-107.7, 59, -33.8),
                          "in_water": True, "submerged": True, "oxygen": None})
        snap = observer.latest
        probe = Probe(observer.api)
        probe.enter(snap)
        strategy = Strategy(observer.api, probe)
        strategy.find_nearby_shore = AsyncMock()
        self.assertEqual(danger(snap, probe), "水下换气")
        [candidate] = await strategy.candidates(snap, {}, set(), {})
        self.assertEqual((candidate.action.name, candidate.action.verify), ("control", "surface_air"))
        strategy.find_nearby_shore.assert_not_awaited()

        executor = Executor(observer.api, observer, probe, None, strategy)
        before = {"pos": snap.pos, "server": snap.scope[1], "dimension": snap.scope[2], "death": snap.scope[3],
                  "submerged": True, "oxygen": None}
        observer.status_after = AsyncMock(return_value=snap.status)
        self.assertFalse(await executor.verify(candidate.action, before, {}, snap))
        observer.status_after.return_value = {**snap.status, "pos": (-107.7, 60.5, -33.8)}
        self.assertTrue(await executor.verify(candidate.action, before, {}, snap))

    async def test_unplanned_water_waits_when_there_is_no_checked_shore(self):
        async def observe(name, args):
            return {"name": "water" if args["pos"][1] == 62 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "pos": (0.5, 62.6, 0.5), "in_water": True,
                          "move_to_require_full_path": True, "move_to_path_corridor": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        strategy = Strategy(api, probe)
        route = SimpleNamespace(candidates=AsyncMock(return_value=[]))

        options = await strategy.candidates(observer.latest, {}, set(), {}, achievement_route=route)
        self.assertEqual(options, [])
        self.assertIsNone(strategy.surface_crossing)
        self.assertEqual(strategy.blocked_reason, "在水中，等待确认可上岸的路线")
        route.candidates.assert_not_awaited()

    async def test_surface_crossing_waits_until_the_bot_is_grounded(self):
        goal = (5, 63, 0)

        async def observe(name, args):
            point = tuple(args["pos"])
            return {"name": "water" if point[0] < 5 and point[1] == 62 else
                    "sand" if point[1] == 62 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "pos": (5.2, 64.2, 0.5),
                          "in_water": False, "submerged": False, "on_ground": False})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, continuous_approach=True)
        strategy.enter(snap)
        strategy.surface_crossing = SurfaceCrossing(None, goal, 62, (2.5, 62.6, 0.5))

        action = await strategy.continue_surface_crossing(snap)

        self.assertIsNone(action)
        self.assertIsNotNone(strategy.surface_crossing)
        self.assertLessEqual(probe.defer_remaining("surface_move", goal), 1)
        self.assertIsNone(await strategy.continue_surface_crossing(snap))
        self.assertIsNotNone(strategy.surface_crossing)

    async def test_airborne_shore_does_not_start_another_move(self):
        goal = (5, 63, 0)

        async def observe(name, args):
            point = tuple(args["pos"])
            return {"name": "sand" if point[1] == 62 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "pos": (5.5, 63, 0.5),
                          "in_water": False, "submerged": False, "on_ground": False})
        snap = observer.latest
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, continuous_approach=True)
        strategy.enter(snap)
        strategy.surface_crossing = SurfaceCrossing(None, goal, 62, (2.5, 62.6, 0.5))
        strategy.surface_precheck = AsyncMock(return_value=False)

        self.assertIsNone(await strategy.continue_surface_crossing(snap))
        strategy.surface_precheck.assert_not_awaited()
        self.assertIsNotNone(strategy.surface_crossing)

    def terrain_fixture(self, stands):
        air = {(x, y + dy, z) for x, y, z in stands for dy in (0, 1)}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": "air" if tuple(args["pos"]) in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        observer = Observer(api)
        observer.publish({"dimension": "overworld", "pos": stand_position((0, 64, 0)), "on_ground": True})
        probe = Probe(api)
        probe.enter(observer.latest)
        return observer, probe, Strategy(api, probe, continuous_approach=True)

    async def test_partial_walk_can_stop_on_a_reviewed_turn_before_a_new_stand(self):
        home, turn, corner, fresh = (0, 64, 0), (1, 64, 0), (1, 64, 1), (2, 64, 1)
        goal = (84, 64, 1)
        observer, probe, strategy = self.terrain_fixture((home, turn, corner, fresh))
        probe.walked.extend((turn, home))

        action = await strategy.resource_route(observer.latest, goal, (goal,), "走近远处目标",
                                               walk_span=7, partial=True)
        self.assertEqual((action.evidence, action.route["goal"], action.route["complete"]), (turn, fresh, False))

    async def test_surface_routes_delegate_to_move_to_and_can_retry_in_checked_segments(self):
        home, turn, corner, stand = (0, 64, 0), (1, 64, 0), (1, 64, 1), (2, 64, 1)
        target = (3, 64, 1)
        observer, probe, strategy = self.terrain_fixture((home, turn, corner, stand))
        observer.publish({**observer.latest.status, "move_to_require_full_path": True})
        snap = observer.latest
        check = AsyncMock(return_value=True)
        entrance = (0, 64, -1)
        strategy.mine_exit.entrance = entrance
        strategy.mine_exit.record(move(home, "走过地表站位"), entrance)
        self.assertIn(home, strategy.mine_exit.links)
        self.assertNotIn(home, strategy.mine_exit.mine_stands)

        direct = await strategy.resource_route(snap, target, (stand,), "靠近已确认的工作站位", check=check)
        self.assertEqual((direct.name, direct.evidence, direct.route["kind"]), ("move_to", stand, "pathfinder"))
        self.assertEqual(direct.destination, target)
        self.assertTrue(direct.args["require_full_path"])
        self.assertEqual(direct.route["waypoints"], [])
        self.assertEqual(check.await_args.args[0].point, stand)
        strategy.mine_exit.mine_stands.add(home)
        in_mine = await strategy.resource_route(snap, target, (stand,), "靠近已确认的工作站位", check=check)
        self.assertEqual(in_mine.route["kind"], "walk")
        strategy.mine_exit.mine_stands.remove(home)
        probe.defer("pathfinder_goal", target[::2])

        action = await strategy.resource_route(snap, target, (stand,), "靠近已确认的工作站位", check=check)
        self.assertEqual((action.evidence, action.route["goal"], action.route["kind"]), (turn, stand, "walk"))

    async def test_surface_exploration_uses_move_to_for_an_observed_destination(self):
        home, waypoint, stand = (0, 64, 0), (1, 64, 0), (2, 64, 0)
        observer, _, strategy = self.terrain_fixture((home, waypoint, stand))
        observer.publish({**observer.latest.status, "move_to_require_full_path": True})

        action = await strategy.explore_action(observer.latest, stand)
        self.assertEqual((action.name, action.evidence, action.route["kind"]), ("move_to", stand, "pathfinder"))
        self.assertTrue(action.args["require_full_path"])

    async def test_continuous_walk_uses_the_planned_turn_before_the_dead_end(self):
        home, turn, target = (0, 64, 0), (1, 64, 0), (6, 64, 0)
        spur = ((2, 64, 0), (3, 64, 0))
        corridor = ((1, 64, 1), *((x, 64, 2) for x in range(1, 7)), (6, 64, 1))
        observer, _, strategy = self.terrain_fixture((home, turn, *spur, *corridor))
        snap = observer.latest
        action = await strategy.move_toward(snap, target, "走近资源")
        self.assertEqual((action.name, action.evidence, action.route["waypoints"]), ("move_to", turn, [turn]))
        self.assertTrue(action.route["complete"])

        observer.publish({**snap.status, "pos": stand_position(turn)})
        next_action = await strategy.move_toward(observer.latest, target, "走近资源")
        self.assertEqual(next_action.route["waypoints"], list(corridor[:2]))

    async def test_wood_walk_stops_at_each_verified_turn(self):
        home = (0, 64, 0)
        steps = ((1, 64, 0), (1, 64, 1), (2, 64, 1))
        observer, probe, strategy = self.terrain_fixture((home, *steps))
        snap = observer.latest
        action = await strategy.resource_route(snap, steps[-1], (steps[-1],), "走近原木",
                                               wood=True, walk_span=6)
        self.assertEqual((action.name, action.evidence, action.route["waypoints"]), ("move_to", steps[0], [steps[0]]))
        self.assertEqual(action.route["kind"], "walk")
        executor = Executor(strategy.api, observer, probe, None, strategy)
        self.assertTrue(await executor.precheck(action, snap))
        observer.publish({**snap.status, "pos": stand_position(steps[1])})
        self.assertTrue(executor.left_planned_movement(action, observer.latest))

    async def test_work_block_walk_stops_at_the_turn_and_rejects_an_off_route_sample(self):
        home, turn, target = (0, 64, 0), (0, 64, 1), (5, 64, 0)
        corridor = (turn, *((x, 64, 1) for x in range(1, 5)), (4, 64, 0))
        observer, probe, strategy = self.terrain_fixture((home, *corridor))
        snap = observer.latest
        action = await strategy.move_toward(snap, target, "走近工作方块", work_block=True)
        executor = Executor(strategy.api, observer, probe, None, strategy)
        self.assertEqual(action.route["waypoints"], [turn])
        self.assertTrue(await executor.precheck(action, snap))

        observer.publish({**snap.status, "pos": stand_position(turn)})
        self.assertFalse(executor.left_planned_movement(action, observer.latest))
        observer.publish({**snap.status, "pos": stand_position((1, 64, 1))})
        self.assertTrue(executor.left_planned_movement(action, observer.latest))

    async def test_failed_walk_is_unavailable_to_targeted_movement_and_exploration(self):
        home, landing = (0, 64, 0), (1, 64, 0)
        observer, probe, strategy = self.terrain_fixture((home, landing))
        snap = observer.latest
        action = await strategy.move_toward(snap, landing, "走近资源")
        executor = Executor(strategy.api, observer, probe, SimpleNamespace(event=AsyncMock()), strategy)
        await executor.reject_route(action, "path_not_found", 30)

        self.assertIsNone(await strategy.move_toward(snap, landing, "走近资源"))
        self.assertIsNone(await probe.explore(snap))
        self.assertIsNone(await strategy.explore_action(snap, landing))

    async def test_old_junction_remains_walkable_without_mining_through_it(self):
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
            strategy.record_passage_action(move(landing, "进入矿道", purpose="passage_entry"), stand_position(start))

        action = await strategy.plan_mining_approach(snap, {}, Counter(diamond_pickaxe=1), (ore,))
        self.assertEqual((action.evidence, action.route["kind"], action.route["target"]), (first, "walk", ore))
        executor = Executor(api, observer, probe, None, strategy)
        self.assertTrue(await executor.precheck(action, snap))

        blocks[first] = "water"
        probe.invalidate(first)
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
            for action in (move(landing, "这一格已经可以进入", purpose="passage_entry"),
                           strategy.dig_action(ore, "diamond_ore", "diamond", "采钻石")):
                entry = {"action": action.serialize(), "before": before}
                ident = await journal.start_action(entry)
                executor.pending[ident] = entry
                await executor.finish(ident, action, "已确认", elapsed=0.2)

            restored = Strategy(api, probe, enclosed_mining=True, continuous_approach=True)
            restored_executor = Executor(api, observer, probe, journal, restored)
            await restored_executor.restore_confirmed_state(snap)
            self.assertIn(landing, restored.passage_links[start])
            self.assertEqual(restored.vein_item, "diamond")
            self.assertEqual(restored_executor.confirmed_ore_breaks, {"diamond"})
            self.assertEqual(restored.vein_frontier, strategy.vein_frontier)
            self.assertIn((2, 64, 0), restored.vein_frontier)
            self.assertIsNone(restored.mined_drop)
            report = (await journal.report())["移动与施工"]
            self.assertEqual((report["到站次数"], report["挖掘次数"], report["移动耗时秒"]), (1, 1, 0.2))
