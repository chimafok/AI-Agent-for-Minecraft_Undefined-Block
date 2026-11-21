import asyncio
import time
import unittest
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import patch

from mc_harness.execution import Executor, evade_progress, sprint_progress
from mc_harness.probe import Probe, ray_cells
from mc_harness.safety import ARCHER_EXPOSURE, crowded_mining_area, danger, unsafe_destination, urgent_hostile
from mc_harness.strategy import Action, Strategy
from mc_harness.world import Observer, Snapshot


def mob(ident, distance, name="zombie"):
    return {"id": ident, "name": name, "dist": distance, "pos": [distance, 64, 0]}


def snapshot(*mobs, **state):
    return Snapshot(1, 0, (1, "test", "overworld", None),
                    {"pos": (0, 64, 0), "health": 20, **state}, 0, 0, 0, mobs)


class ThreatTests(unittest.TestCase):
    def test_mining_route_avoids_real_clusters_and_creepers_near_its_destination(self):
        point = (10, 64, 0)
        one, two = mob(1, 10), mob(2, 11)
        self.assertFalse(crowded_mining_area(snapshot(one, one, mob(3, 10, "enderman")), point))
        self.assertTrue(crowded_mining_area(snapshot(one, two), point))
        self.assertTrue(crowded_mining_area(snapshot(mob(4, 14, "creeper")), point))
        self.assertFalse(crowded_mining_area(snapshot(mob(1, 25), mob(2, 24)), point))

    def test_ordinary_movement_does_not_approach_a_nearby_hostile(self):
        state = snapshot(mob(1, 6))
        self.assertTrue(unsafe_destination(state, (2, 64, 0)))
        self.assertFalse(unsafe_destination(state, (-2, 64, 0)))

    def test_many_distant_mobs_do_not_trigger_emergency(self):
        self.assertIsNone(urgent_hostile(snapshot(*(mob(i, 10 + i / 10) for i in range(40)))))

    def test_many_borderline_mobs_cannot_raise_the_group_bonus_indefinitely(self):
        self.assertIsNone(urgent_hostile(snapshot(*(mob(i, 4.3) for i in range(40)))))

    def test_close_group_can_change_the_decision(self):
        self.assertIsNone(urgent_hostile(snapshot(mob(1, 4), mob(2, 4))))
        self.assertIsNotNone(urgent_hostile(snapshot(mob(1, 4), mob(2, 4), mob(3, 4))))

    def test_highest_pressure_can_come_from_farther_mob(self):
        zombie = mob(1, 4)
        creeper = mob(2, 5.5, "creeper")
        self.assertEqual(urgent_hostile(snapshot(zombie, creeper, nearest_hostile=zombie)), creeper)

    def test_neutral_mobs_and_duplicate_ids_do_not_raise_pressure(self):
        zombie = mob(1, 3.75)
        state = snapshot(zombie, mob(2, 1, "enderman"), mob(3, 1, "piglin"), nearest_hostile=zombie)
        self.assertIsNone(urgent_hostile(state))

    def test_low_health_and_environment_still_trigger_emergency(self):
        self.assertIsNotNone(urgent_hostile(snapshot(mob(1, 5), health=8)))
        self.assertEqual(danger(snapshot(in_lava=True), Probe(None)), "岩浆或着火")
        self.assertEqual(danger(snapshot(submerged=True, oxygen=8), Probe(None)), "缺氧")

    def test_immediate_threat_from_status_without_entity_scan(self):
        current = {"id": 7, "name": "creeper", "dist": 0}
        self.assertEqual(urgent_hostile(snapshot(nearest_hostile=current)), current)

    def test_night_detects_near_level_creepers_and_spiders_earlier(self):
        for hostile in (mob(1, 8.5, "creeper"), mob(2, 6, "spider")):
            with self.subTest(name=hostile["name"]):
                self.assertIsNone(urgent_hostile(snapshot(hostile, is_day=True)))
                self.assertEqual(urgent_hostile(snapshot(hostile, is_day=False)), hostile)
                elevated = {**hostile, "pos": [hostile["dist"], 67, 0]}
                self.assertIsNone(urgent_hostile(snapshot(elevated, is_day=False)))

    def test_night_skeleton_can_be_dangerous_across_a_ledge(self):
        skeleton = {**mob(1, 5, "skeleton"), "pos": [3, 60, 0]}
        self.assertEqual(urgent_hostile(snapshot(skeleton, is_day=False)), skeleton)
        self.assertIsNone(urgent_hostile(snapshot(skeleton, is_day=True)))


class EmergencyChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_open_archer_triggers_early_and_confirmed_cover_wins_over_distant_escape(self):
        wall = {(2, 65, 2)}

        async def observe(name, args):
            point = tuple(args["pos"])
            return {"name": "stone" if point in wall or point[1] == 63 else "air"}

        bot = (0.5, 64, 0.5)
        archer = (12.5, 64, 0.5)
        behind_wall = (0.5, 64, 2.5)
        current = snapshot({**mob(7, 12, "skeleton"), "pos": archer},
                           pos=bot, is_day=False, on_ground=True, food=20)
        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        probe.enter(current)
        self.assertIsNone(danger(current, probe))
        source = (archer[0], archer[1] + 1.65, archer[2])
        samples = {point for x, y, z in (bot, behind_wall) for height in (1.0, 1.55)
                   for point in ray_cells((x, y + height, z), source)}
        await asyncio.gather(*(probe.block(current, point) for point in samples))
        self.assertEqual(danger(current, probe), ARCHER_EXPOSURE)
        action = await Strategy(api, probe).recover(current, {}, ARCHER_EXPOSURE)
        self.assertEqual((action.name, action.evidence, action.summary),
                         ("control", (0, 64, 2), "向近处掩体撤离"))
        covered = snapshot(*current.hostiles, pos=behind_wall, is_day=False, on_ground=True)
        self.assertIsNone(danger(covered, probe))
        executor = Executor(api, None, probe, None, None)
        exposed = Action("move_to", {}, "回到露天位置", "move", evidence=(0, 64, 0))
        self.assertFalse(await executor.precheck(exposed, covered))

    def test_partial_block_does_not_count_as_confirmed_cover(self):
        current = snapshot(mob(7, 5, "skeleton"), is_day=False)
        probe = Probe(None)
        probe.enter(current)
        probe.cache[(current.scope, (2, 65, 0))] = (time.monotonic(), {"name": "oak_fence"})
        self.assertEqual(probe.archer_lanes(current)[0][2], None)
        self.assertEqual(danger(current, probe), "附近有敌对生物")

    async def test_escape_holds_sprint_only_on_a_continuous_dry_lane(self):
        gaps = set()

        async def observe(name, args):
            x, y, z = args["pos"]
            return {"name": "stone" if y == 63 and z == 0 and x not in gaps else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        current = snapshot(mob(1, 3.5), pos=(0.5, 64, 0.5), is_day=False, on_ground=True, food=20)
        probe.enter(current)
        strategy = Strategy(api, probe)
        sprint = await strategy.recover(current, {}, "附近有敌对生物")
        self.assertEqual((sprint.name, sprint.verify, sprint.evidence), ("control", "sprint", (-9, 64, 0)))
        self.assertTrue(sprint.args["sprint"])
        self.assertFalse(sprint.args["wait"])
        executor = Executor(api, None, probe, None, strategy)
        self.assertTrue(await executor.precheck(sprint, current))
        gaps.add(-2)
        probe.invalidate()
        self.assertFalse(await executor.precheck(sprint, current))
        fallback = await strategy.recover(current, {}, "附近有敌对生物")
        self.assertEqual((fallback.name, fallback.verify, fallback.evidence), ("control", "evade", (-1, 64, 0)))
        self.assertFalse(fallback.args["wait"])
        self.assertTrue(await executor.precheck(fallback, current))

    def test_sprint_observation_checks_progress_and_stays_within_verified_lane(self):
        start, end = (0.5, 64, 0.5), (5, 64, 0)
        self.assertAlmostEqual(sprint_progress(start, end, {"pos": (2, 64, 0.5)}), 1.5)
        self.assertIsNone(sprint_progress(start, end, {"pos": (2, 64, 0.9)}))
        self.assertIsNone(sprint_progress(start, end, {"pos": (6, 64, 0.5)}))
        self.assertIsNone(sprint_progress(start, end, {"pos": (2, 63, 0.5)}))

    async def test_retreat_checks_the_whole_run_and_avoids_recent_danger(self):
        missing_floor = set()

        async def observe(name, args):
            x, y, z = args["pos"]
            dry_floor = y == 63 and z == 0 and x not in missing_floor
            return {"name": "stone" if dry_floor else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        current = snapshot(mob(1, 2.5), pos=(0.5, 64, 0.5), health=15, on_ground=True)
        probe.enter(current)
        strategy = Strategy(api, probe)
        action = await strategy.recover(current, {"items": []}, "附近有敌对生物")
        self.assertEqual(action.evidence, (-4, 64, 0))
        probe.defer("avoid_return", (-2, 64, 0))
        action = await strategy.recover(current, {"items": []}, "附近有敌对生物")
        self.assertEqual(action.evidence, (-1, 64, 0))
        probe.failed.clear()
        missing_floor.add(-2)
        probe.invalidate()
        action = await strategy.recover(current, {"items": []}, "附近有敌对生物")
        self.assertEqual(action.evidence, (-1, 64, 0))

    async def test_night_escape_can_use_a_verified_downhill_step_after_hurt(self):
        step = (-1, 63, 0)
        clearance = (-1, 65, 0)
        blocks = {(-1, 62, 0): "stone", (0, 63, 0): "stone"}

        async def observe(name, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        current = snapshot(mob(1, 3.6), pos=(0.5, 64, 0.5), is_day=False, on_ground=True)
        probe.enter(current)
        strategy = Strategy(api, probe)
        action = await strategy.recover(current, {"items": []}, "受伤")
        self.assertEqual((action.name, action.verify, action.evidence), ("control", "evade", step))
        blocks[clearance] = "stone"
        probe.invalidate()
        self.assertIsNone(await strategy.recover(current, {"items": []}, "附近有敌对生物"))

    async def test_close_melee_threat_gets_one_hit_before_retreat_and_creeper_does_not(self):
        strategy = Strategy(None, Probe(None))
        creeper = snapshot(mob(3, 4, "creeper"), is_day=False, on_ground=True)
        retreat = Action("move_to", {}, "撤退", "move", emergency=True, evidence=(-1, 64, 0))
        with patch.object(strategy, "retreat_from_hostiles", return_value=retreat):
            for ident, name in enumerate(("spider", "zombie"), 1):
                current = snapshot(mob(ident, 2, name), is_day=False, on_ground=True)
                action = await strategy.recover(current, {}, "附近有敌对生物")
                self.assertEqual((action.name, action.target_entity, action.args["hit"]), ("control", ident, True))
                strategy.probe.defer("defensive_hit", (), 0.5)
                self.assertIs(await strategy.recover(current, {}, "附近有敌对生物"), retreat)
                strategy.probe.defer("defensive_hit", (), 0)
            self.assertIs(await strategy.recover(creeper, {}, "附近有敌对生物"), retreat)
        clear_lane = Action("control", {}, "疾跑", "sprint", emergency=True, evidence=(-7, 64, 0))
        current = snapshot(mob(4, 2, "spider"), is_day=False, on_ground=True)
        with patch.object(strategy, "retreat_from_hostiles", return_value=clear_lane):
            self.assertIs(await strategy.recover(current, {}, "附近有敌对生物"), clear_lane)

    async def test_trapped_bot_hits_nearest_reachable_hostile_without_chasing(self):
        probe = Probe(None)
        strategy = Strategy(None, probe)
        current = snapshot(mob(3, 2.6, "skeleton"), mob(2, 1.8, "spider"), mob(1, 1.2, "creeper"),
                           is_day=False, on_ground=True)
        with (patch.object(strategy, "retreat_from_hostiles", return_value=None),
              patch.object(strategy, "immediate_escape", return_value=None)):
            hit = await strategy.recover(current, {}, "附近有敌对生物")
            self.assertEqual((hit.name, hit.target_entity, hit.args["hit_interval_ms"]), ("control", 2, 250))
            self.assertNotIn("forward", hit.args)
            self.assertLess(hit.args["pitch"], 0)
            executor = Executor(None, None, probe, None, strategy)
            self.assertFalse(await executor.verify(hit, {}, {"hits": [{"entity": None}]}, current))
            self.assertFalse(await executor.verify(hit, {}, {"hits": [{"entity": {"id": 3}}]}, current))
            self.assertTrue(await executor.verify(hit, {}, {"hits": [{"entity": {"id": 2}}]}, current))
            probe.defer("defensive_hit", 2, 0.5)
            next_hit = await strategy.recover(current, {}, "附近有敌对生物")
            self.assertEqual((next_hit.target_entity, next_hit.args["hit_interval_ms"]), (3, 250))
            probe.defer("defensive_hit", 3, 0.5)
            self.assertIsNone(await strategy.recover(current, {}, "附近有敌对生物"))
            three = snapshot(*current.hostiles, mob(4, 2, "zombie"), is_day=False, on_ground=True)
            third = await strategy.recover(three, {}, "附近有敌对生物")
            self.assertEqual((third.target_entity, third.args["hit_interval_ms"]), (4, 167))
            crowd = snapshot(*(mob(10 + i, 1 + i / 10) for i in range(12)), is_day=False, on_ground=True)
            fastest = await strategy.recover(crowd, {}, "附近有敌对生物")
            self.assertEqual(fastest.args["hit_interval_ms"], 50)
            shield = await strategy.recover(current, {"items": [{"name": "shield", "count": 1}]}, "附近有敌对生物")
            self.assertEqual(shield.args["target"]["entity_id"], 1)

    async def test_urgent_escape_does_not_wait_for_terrain_and_avoids_cached_lava(self):
        async def observe(*args):
            self.fail("危急短冲不能同步查询方块")

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        current = snapshot(mob(1, 2.9, "creeper"), pos=(0.5, 64, 0.5), health=4,
                           is_day=False, on_ground=True, food=20)
        probe.enter(current)
        strategy = Strategy(api, probe)
        action = await strategy.recover(current, {}, "附近有敌对生物")
        self.assertEqual((action.verify, action.evidence, action.args["wait"]), ("burst", (-1, 64, 0), False))
        self.assertTrue(await Executor(api, None, probe, None, strategy).precheck(action, current))
        probe.cache[(current.scope, (-1, 63, 0))] = (float("inf"), {"name": "lava"})
        action = await strategy.recover(current, {}, "附近有敌对生物")
        self.assertEqual(action.verify, "burst")
        self.assertNotEqual(action.evidence, (-1, 64, 0))

    async def test_evade_can_cover_three_checked_blocks_on_one_press(self):
        async def observe(name, args):
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        current = snapshot(pos=(0.5, 64, 0.5), on_ground=True)
        probe.enter(current)
        target = (3, 64, 0)
        args = await probe.evade_args(current, target)
        self.assertTrue(args["forward"])
        self.assertGreater(args["ms"], 500)
        self.assertEqual(evade_progress(current.pos, target, {"pos": (2, 64, 0.5)}), 1.5)
        self.assertIsNone(evade_progress(current.pos, target, {"pos": (2, 64, -0.2)}))

    async def test_recent_arrow_hit_keeps_bot_moving_laterally_beyond_melee_range(self):
        now = 1.0

        async def observe(name, args):
            if name == "events":
                return {"events": [{"seq": 1, "type": "hurt", "source": "arrow",
                                    "source_entity": {"id": 7, "name": "skeleton"}}], "last_seq": 1}
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, token="mock", observe=observe)
        observer = Observer(api, clock=lambda: now)
        status = {"pos": (0.5, 64, 0.5), "health": 16, "food": 20, "is_day": False,
                  "on_ground": True, "ready": True, "alive": True}
        observer.publish(status)
        observer._hostiles = (observer.latest.scope, now, ({"id": 7, "name": "skeleton", "pos": (12.5, 64, 0.5)},))
        observer.changed.clear()
        worker = asyncio.create_task(observer.event_loop())
        try:
            await asyncio.wait_for(observer.changed.wait(), 1)
            current = observer.latest
            probe = Probe(api)
            probe.enter(current)
            reason = danger(current, probe)
            self.assertEqual(reason, "正在遭受远程射击")
            move = await Strategy(api, probe).recover(current, {}, reason)
            self.assertEqual((move.name, move.verify, move.evidence[0]), ("control", "sprint", 0))
            self.assertGreater(abs(move.evidence[2]), 1)
            now += 5
            observer.publish(status)
            self.assertIsNone(danger(observer.latest, probe))
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    async def test_retreat_avoids_approaching_a_creeper_outside_the_immediate_fight(self):
        async def observe(name, args):
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        current = snapshot(mob(1, 3.6, "spider"), mob(2, -10.2, "creeper"),
                           pos=(0.5, 64, 0.5), is_day=False, on_ground=True, food=20)
        probe.enter(current)
        action = await Strategy(api, probe).recover(current, {}, "附近有敌对生物")
        self.assertEqual(action.evidence, (0, 64, 9))

    async def test_retreat_uses_known_dry_ground_away_from_both_mobs(self):
        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        threats = ({"id": 1, "name": "zombie", "pos": [2.5, 64, 0.5], "dist": 2},
                   {"id": 2, "name": "zombie", "pos": [-1.5, 64, 0.5], "dist": 2})
        known = (0, 64, -1)
        probe.enter(snapshot(*threats))
        probe.remember_stand(snapshot(pos=(0.5, 64, -0.5), on_ground=True))
        current = snapshot(*threats, pos=(0.5, 64, 0.5), on_ground=True)
        action = await Strategy(api, probe).recover(current, {"items": []}, "附近有敌对生物")
        self.assertEqual((action.name, action.evidence, action.emergency), ("move_to", known, True))
        probe.defer("avoid_return", known)
        self.assertFalse(probe.waypoint_available(current, known))
        self.assertTrue(probe.waypoint_available(current, known, retreat=True))

    async def test_failed_escape_can_short_jump_to_a_verified_step(self):
        step, support, ceiling = (-1, 65, 0), (-1, 64, 0), (0, 66, 0)
        air = {(0, 64, 0), (0, 65, 0), ceiling, step, (-1, 66, 0)}
        blocks = {point: "air" for point in air}
        blocks[support] = "stone"

        async def observe(name, args):
            return {"name": blocks.get(tuple(args["pos"]), "stone")}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        current = snapshot(mob(1, 2.5), pos=(0.5, 64, 0.5), on_ground=True)
        probe.enter(current)
        probe.remember_stand(snapshot(pos=(-0.5, 65, 0.5), on_ground=True))
        probe.defer("move_to", step)
        strategy = Strategy(api, probe)
        action = await strategy.recover(current, {"items": []}, "附近有敌对生物")
        self.assertEqual((action.name, action.verify, action.evidence), ("control", "move", step))
        self.assertTrue(action.args["jump"])
        blocks[ceiling] = "stone"
        probe.invalidate()
        hit = await strategy.recover(current, {"items": []}, "附近有敌对生物")
        self.assertEqual(hit.verify, "defensive_hit")
        self.assertEqual(hit.args["hit_interval_ms"], 500)

    async def test_damage_stops_normal_action_even_if_entities_are_distant(self):
        stopped = asyncio.Event()

        async def stop():
            stopped.set()
            return {"released": True}

        async def log(*args, **kwargs):
            pass

        api = SimpleNamespace(session=1, token="mock", stop=stop)
        observer = Observer(api)
        state = {"pos": [0, 64, 0], "health": 20, "ready": True, "alive": True}
        observer.publish(state)
        executor = Executor(api, observer, Probe(api), SimpleNamespace(event=log), None)
        executor.active = Action("dig", {}, "采集", "dig"), observer.latest.scope, observer.danger
        worker = asyncio.create_task(executor.safety_loop())
        try:
            await asyncio.sleep(0)
            self.assertFalse(stopped.is_set())
            observer.publish({**state, "health": 19})
            await asyncio.wait_for(stopped.wait(), timeout=1)
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker
