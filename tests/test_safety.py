import asyncio
import unittest
from contextlib import suppress
from types import SimpleNamespace

from mc_harness.execution import Executor
from mc_harness.probe import Probe
from mc_harness.safety import crowded_mining_area, danger, unsafe_destination, urgent_hostile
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


class EmergencyChannelTests(unittest.IsolatedAsyncioTestCase):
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
        self.assertIsNone(await strategy.recover(current, {"items": []}, "附近有敌对生物"))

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
