import asyncio
import unittest
from contextlib import suppress
from types import SimpleNamespace

from mc_harness.execution import Executor
from mc_harness.probe import Probe
from mc_harness.safety import danger, urgent_hostile
from mc_harness.strategy import Action
from mc_harness.world import Observer, Snapshot


def mob(ident, distance, name="zombie"):
    return {"id": ident, "name": name, "dist": distance, "pos": [distance, 64, 0]}


def snapshot(*mobs, **state):
    return Snapshot(1, 0, (1, "test", "overworld", None),
                    {"pos": (0, 64, 0), "health": 20, **state}, 0, 0, 0, mobs)


class ThreatTests(unittest.TestCase):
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
