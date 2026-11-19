"""生命阶段、受伤和近身威胁的确定性回归测试。"""
from copy import deepcopy
from unittest import TestCase

from mcagent.perception import observe_world
from mcagent.runner import FakeAPI
from mcagent.skills.survival import SurvivalMonitor
from mcagent.state import normalize_event_window
from mcagent.api import TransportError


class SurvivalMonitorTest(TestCase):
    def world(self, events=None, health=20):
        world = observe_world(FakeAPI())
        world["status"]["health"] = health
        if events is not None:
            world["events"] = {"events": events, "last_seq": max((event["seq"] for event in events), default=0)}
        return world

    def test_initial_spawn_and_duplicate_event_do_not_mean_respawn(self):
        monitor = SurvivalMonitor()
        world = self.world([{"seq": 1, "type": "spawn"}, {"seq": 1, "type": "spawn"}])
        self.assertIsNone(monitor.inspect(world))
        self.assertIsNone(monitor.inspect(world))
        self.assertEqual(monitor.last_seq, 1)

    def test_death_and_spawn_are_detected_even_when_currently_alive(self):
        monitor = SurvivalMonitor()
        world = self.world([{"seq": 10, "type": "hurt", "health": 0},
                            {"seq": 11, "type": "death"}, {"seq": 12, "type": "spawn"}])
        result = monitor.inspect(world)
        self.assertEqual(result["code"], "death_detected")
        self.assertTrue(result["life_changed"])
        self.assertTrue(world["status"]["alive"])

    def test_new_spawn_after_initial_spawn_is_respawn(self):
        monitor = SurvivalMonitor()
        monitor.inspect(self.world([{"seq": 1, "type": "spawn"}]))
        result = monitor.inspect(self.world([{"seq": 5, "type": "spawn"}]))
        self.assertEqual(result["code"], "respawn_detected")

    def test_hurt_event_and_health_drop_trigger_emergency_at_ten_or_below(self):
        monitor = SurvivalMonitor()
        self.assertIsNone(monitor.inspect(self.world([{"seq": 2, "type": "hurt", "damage": 2.5}], health=17.5)))
        result = monitor.inspect(self.world([{"seq": 3, "type": "hurt", "damage": 8.5}], health=9))
        self.assertEqual(result["code"], "hurt_emergency")
        monitor = SurvivalMonitor()
        monitor.inspect(self.world(health=20))
        self.assertIsNone(monitor.inspect(self.world(health=10.01)))
        self.assertEqual(monitor.inspect(self.world(health=9.99))["code"], "hurt_emergency")
        at_threshold = SurvivalMonitor()
        at_threshold.inspect(self.world(health=20))
        self.assertEqual(at_threshold.inspect(self.world(health=10))["code"], "hurt_emergency")

    def test_regeneration_is_not_damage_and_emergency_does_not_auto_clear(self):
        monitor = SurvivalMonitor()
        self.assertIsNone(monitor.inspect(self.world(health=17)))
        self.assertIsNone(monitor.inspect(self.world(health=20)))
        monitor.inspect(self.world(health=9))
        self.assertEqual(monitor.inspect(self.world(health=20))["code"], "hurt_emergency")

    def test_partial_success_hurt_hint_is_an_emergency_without_visible_health_drop(self):
        monitor = SurvivalMonitor()
        result = monitor.inspect(self.world(health=9), interruption={"dug": "oak_log", "interrupted_by": "hurt"})
        self.assertEqual(result["code"], "hurt_emergency")

    def test_explicit_dead_error_overrides_apparently_alive_snapshot(self):
        result = SurvivalMonitor().inspect(self.world(), interruption={"code": "dead"})
        self.assertEqual(result["code"], "dead")
        self.assertTrue(result["life_changed"])

    def test_stationary_low_health_allows_planning_but_event_backlog_blocks_it(self):
        monitor = SurvivalMonitor()
        self.assertIsNone(monitor.inspect(self.world(health=5.8)))
        self.assertIsNone(monitor.inspect(self.world(health=5.8)))
        world = self.world()
        world["events"]["has_more"] = True
        self.assertEqual(SurvivalMonitor().inspect(world)["code"], "safety_history_incomplete")

    def test_nearby_hostile_guides_retreat_without_triggering_emergency(self):
        class ThreatAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "get_entities":
                    return {"entities": [{"id": 8, "name": "zombie", "type": "hostile", "pos": [0, 64, 1.6]}]}
                return super().observe(name, args)
        world = observe_world(ThreatAPI())
        monitor = SurvivalMonitor()
        self.assertIsNone(monitor.inspect(world))
        self.assertEqual(monitor.retreat_hazards(world), [[0, 64, 1.6]])
        stale = deepcopy(world)
        for entity in stale["entities"]:
            identity = entity["source"]["observation_id"]
            entity["source"]["observed_at"] = "2000-01-01T00:00:00+00:00"
            stale["observations"][identity]["observed_at"] = entity["source"]["observed_at"]
        self.assertEqual(monitor.retreat_hazards(stale), [])

    def test_event_window_deduplicates_without_rewinding_cursor(self):
        result = normalize_event_window({"events": [{"seq": 3}, {"seq": 4}, {"seq": 4}], "last_seq": 4}, 3)
        self.assertEqual(result["events"], [{"seq": 4}])
        self.assertEqual(result["last_seq"], 4)
        for raw in ({"events": [], "last_seq": 2}, {"events": [{"seq": True}], "last_seq": 4}, {"last_seq": 4}):
            with self.assertRaises(TransportError):
                normalize_event_window(raw, 3)
