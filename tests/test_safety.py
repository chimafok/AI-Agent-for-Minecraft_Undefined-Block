import asyncio
import time
import unittest
from contextlib import suppress
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from mc_harness.__main__ import options
from mc_harness.combat import ATTACK_WINDOW_MS, Combat
from mc_harness.execution import Executor, HeldMovement, evade_progress, sprint_progress
from mc_harness.probe import ArrowThreat, Probe, ray_cells
from mc_harness.safety import (ARCHER_EXPOSURE, INCOMING_ARROW, counted_threats, crowded_mining_area, danger,
                               threat_reach, unsafe_destination)
from mc_harness.strategy import Action, Strategy
from mc_harness.world import BlazeVolley, BowTiming, GhastFlight, Observer, Snapshot


def mob(ident, distance, name="zombie"):
    return {"id": ident, "name": name, "dist": distance, "pos": [distance, 64, 0]}


def snapshot(*mobs, **state):
    return Snapshot(1, 0, (1, "test", "overworld", None),
                    {"pos": (0, 64, 0), "health": 20, **state}, 0, 0, 0, mobs)


class ThreatTests(unittest.TestCase):
    def test_only_fresh_unobstructed_incoming_arrows_trigger_danger(self):
        stamp = time.monotonic()
        incoming = (11, stamp, (-4, 65.4, 0.5), (25, 0, 0))
        current = replace(snapshot(pos=(0.5, 64, 0.5)), arrows=(incoming,))
        probe = Probe(None)
        probe.enter(current)
        self.assertEqual(danger(current, probe), INCOMING_ARROW)
        for point, velocity in (((-4, 65.4, 0.5), (-25, 0, 0)), ((-4, 68, 0.5), (25, 0, 0)),
                                ((-4, 65.4, 0.5), (0, 0, 0)), ((-4, 65.4, 2), (25, 0, 0))):
            with self.subTest(point=point, velocity=velocity):
                self.assertIsNone(danger(replace(current, arrows=((11, stamp, point, velocity),)), probe))
        self.assertIsNone(danger(replace(current, arrows=((11, stamp - 0.8, *incoming[2:]),)), probe))
        probe.cache[(current.scope, (-2, 65, 0))] = (stamp, {"name": "stone"})
        self.assertIsNone(danger(current, probe))

    def test_existing_lateral_press_that_clears_arrow_keeps_moving(self):
        stamp = time.monotonic()
        moving = snapshot(pos=(0.5, 64, 0.5), velocity=(0, 0, 5),
                          held_controls={"keys": ["forward"], "release_in_ms": 350})
        current = replace(moving, at=stamp, arrows=((11, stamp, (-5, 65.6, 0.3), (25, 0, 0)),))
        self.assertIsNone(danger(current, Probe(None)))
        toward_arrow = replace(current, status={**current.status, "velocity": (0, 0, -5)})
        self.assertEqual(danger(toward_arrow, Probe(None)), INCOMING_ARROW)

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
        self.assertFalse(counted_threats(snapshot(*(mob(i, 10 + i / 10) for i in range(40))), Probe(None)))

    def test_group_size_does_not_extend_individual_threat_range(self):
        self.assertFalse(counted_threats(snapshot(mob(1, 4), mob(2, 4), mob(3, 4)), Probe(None)))
        self.assertEqual(len(counted_threats(snapshot(mob(1, 3.4), mob(2, 3.4), mob(3, 3.4)), Probe(None))), 3)

    def test_farther_creeper_can_still_be_in_threat_range(self):
        zombie = mob(1, 4)
        creeper = mob(2, 5.5, "creeper")
        ranked = counted_threats(snapshot(zombie, creeper, nearest_hostile=zombie), Probe(None))
        self.assertEqual([row[3] for row in ranked], [creeper])

    def test_neutral_mobs_and_duplicate_ids_do_not_increase_count(self):
        zombie = mob(1, 3.25)
        state = snapshot(zombie, mob(2, 1, "enderman"), mob(3, 1, "piglin"), nearest_hostile=zombie)
        self.assertEqual([row[2] for row in counted_threats(state, Probe(None))], [1])

    def test_low_health_does_not_expand_threat_range_and_environment_still_triggers(self):
        self.assertFalse(counted_threats(snapshot(mob(1, 5), health=8), Probe(None)))
        self.assertEqual(danger(snapshot(in_lava=True), Probe(None)), "岩浆或着火")
        self.assertEqual(danger(snapshot(submerged=True, oxygen=8), Probe(None)), "缺氧")

    def test_immediate_threat_from_status_without_entity_scan(self):
        current = {"id": 7, "name": "creeper", "dist": 0}
        self.assertEqual(counted_threats(snapshot(nearest_hostile=current), Probe(None))[0][3], current)

    def test_night_detects_near_level_creepers_and_spiders_earlier(self):
        for hostile in (mob(1, 8.5, "creeper"), mob(2, 6, "spider")):
            with self.subTest(name=hostile["name"]):
                self.assertFalse(counted_threats(snapshot(hostile, is_day=True), Probe(None)))
                self.assertEqual(counted_threats(snapshot(hostile, is_day=False), Probe(None))[0][3], hostile)
                elevated = {**hostile, "pos": [hostile["dist"], 67, 0]}
                self.assertFalse(counted_threats(snapshot(elevated, is_day=False), Probe(None)))

    def test_night_skeleton_can_be_dangerous_across_a_ledge(self):
        skeleton = {**mob(1, 5, "skeleton"), "pos": [3, 60, 0]}
        self.assertEqual(threat_reach(snapshot(skeleton, is_day=False), "skeleton", skeleton["pos"]), 8)
        self.assertEqual(threat_reach(snapshot(skeleton, is_day=True), "skeleton", skeleton["pos"]), 3.5)


class MiningShelterTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hall = {(0, y, z) for y in (64, 65) for z in range(-2, 4)}
        self.chamber = {(x, y, z) for x in (2, 3) for y in (64, 65) for z in range(3)}
        self.openings = self.hall | self.chamber
        self.unknown = set()
        self.creeper = {**mob(7, 2, "creeper"), "pos": [2.5, 64, 0.5]}
        self.zombie = {**mob(8, 2.2), "pos": [2.5, 64, 1.5]}
        self.snap = snapshot(self.creeper, self.zombie, pos=(0.5, 64, 0.5), on_ground=True)
        self.observe = AsyncMock(side_effect=lambda _, args: (
            {} if tuple(args["pos"]) in self.unknown else {
                "name": "air" if tuple(args["pos"]) in self.openings else "stone"
            }))
        self.probe = Probe(SimpleNamespace(session=1, observe=self.observe))
        self.probe.enter(self.snap)
        self.probe.mining_shelter_enabled = True

    async def test_high_ceiling_separate_chamber_keeps_current_route_and_ore_available(self):
        self.openings.add((0, 66, 0))
        strategy = Strategy(None, self.probe, enclosed_mining=True)
        self.assertTrue(strategy.mining_crowded(self.snap, (-1, 64, 0)))
        self.assertEqual(danger(self.snap, self.probe), "附近有敌对生物")
        await self.probe.refresh_mining_shelter(self.snap)
        self.assertIsNone(danger(self.snap, self.probe))
        self.assertFalse(strategy.mining_crowded(self.snap, (-1, 64, 0)))
        self.assertFalse(unsafe_destination(self.snap, (0, 64, 1), probe=self.probe))
        self.assertTrue(unsafe_destination(self.snap, (2, 64, 1), probe=self.probe))
        self.assertTrue(await strategy.safe_ore_face(self.snap, (-1, 64, 0)))
        walked = replace(self.snap, status={**self.snap.status, "pos": (0.5, 64, 1.5)})
        self.observe.reset_mock()
        await self.probe.refresh_mining_shelter(walked)
        self.observe.assert_not_awaited()
        self.assertIsNone(danger(walked, self.probe))
        # A move on the other side of the wall cannot reuse this proof.
        moved = replace(self.snap, status={**self.snap.status, "pos": (2.5, 64, 0.5)})
        self.assertEqual(danger(moved, self.probe), "附近有敌对生物")

    async def test_side_passage_and_unknown_blocks_keep_threat_active(self):
        self.openings.update({(1, 64, 2), (1, 65, 2)})
        await self.probe.refresh_mining_shelter(self.snap)
        self.assertEqual(danger(self.snap, self.probe), "附近有敌对生物")
        self.openings.remove((1, 64, 2))
        self.unknown.add((1, 64, 2))
        self.probe.invalidate()
        await self.probe.refresh_mining_shelter(self.snap)
        self.assertEqual(danger(self.snap, self.probe), "附近有敌对生物")

    async def test_low_opening_blocks_creeper_but_allows_spider(self):
        self.openings.add((1, 64, 0))
        spider = {**self.creeper, "id": 8, "name": "cave_spider"}
        snap = replace(self.snap, hostiles=(self.creeper, spider))
        await self.probe.refresh_mining_shelter(snap)
        self.assertEqual(self.probe.isolated_mobs(snap), {7})
        self.assertEqual(danger(snap, self.probe), "附近有敌对生物")

    async def test_opening_a_wall_rechecks_the_resulting_space(self):
        self.openings.add((1, 65, 0))
        await self.probe.refresh_mining_shelter(self.snap)
        self.assertEqual(self.probe.isolated_mobs(self.snap), {7, 8})
        self.observe.reset_mock()
        self.assertTrue(await self.probe.preserves_mining_shelter(self.snap, (-1, 64, 0)))
        self.observe.assert_not_awaited()
        self.assertFalse(await self.probe.preserves_mining_shelter(self.snap, (1, 64, 0)))
        self.openings.add((1, 64, 0))
        self.probe.invalidate((1, 64, 0))
        await self.probe.refresh_mining_shelter(self.snap)
        self.assertEqual(danger(self.snap, self.probe), "附近有敌对生物")

    async def test_large_room_on_bots_side_does_not_hide_a_closed_wall(self):
        self.openings.update((x, y, z) for x in range(-12, 1)
                             for y in (64, 65, 66) for z in range(-12, 13))
        await self.probe.refresh_mining_shelter(self.snap)
        self.assertEqual(self.probe.isolated_mobs(self.snap), {7, 8})
        self.assertIsNone(danger(self.snap, self.probe))
        self.observe.reset_mock()
        key, _, routes = self.probe.mining_shelter
        self.probe.mining_shelter = key, time.monotonic() - 0.8, routes
        await self.probe.refresh_mining_shelter(self.snap)
        self.observe.assert_not_awaited()

    async def test_unknown_passage_does_not_exclude_a_mob_in_threat_range(self):
        self.openings.add((1, 65, 0))
        self.unknown.add((1, 64, 0))
        distant = {**self.zombie, "pos": [3.75, 64, 0.5]}
        snap = replace(self.snap, hostiles=(distant,))
        await self.probe.refresh_mining_shelter(snap)
        self.assertEqual(danger(snap, self.probe), "附近有敌对生物")
        close = replace(snap, hostiles=({**self.zombie, "pos": [2.5, 64, 0.5]},))
        await self.probe.refresh_mining_shelter(close)
        self.assertEqual(danger(close, self.probe), "附近有敌对生物")

    async def test_reachable_distant_mob_does_not_hide_the_separation_proof(self):
        self.openings.update((0, y, z) for y in (64, 65) for z in (4, 5))
        distant = {**self.zombie, "pos": [0.5, 64, 5.5]}
        snap = replace(self.snap, hostiles=(self.creeper, distant))
        await self.probe.refresh_mining_shelter(snap)
        self.assertEqual(self.probe.isolated_mobs(snap), {7})
        self.assertIsNone(danger(snap, self.probe))
        self.assertTrue(await self.probe.preserves_mining_shelter(snap, (-1, 64, 0)))

    async def test_warden_is_counted_and_a_previous_arrow_hit_does_not_force_retreat(self):
        await self.probe.refresh_mining_shelter(self.snap)
        warden = {**self.creeper, "id": 9, "name": "warden"}
        self.assertEqual(danger(replace(self.snap, hostiles=(*self.snap.hostiles, warden)), self.probe),
                         "附近有敌对生物")
        self.assertIsNone(danger(replace(self.snap, arrow_hit=(7, self.snap.pos)), self.probe))


class CombatTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 0
        self.api = SimpleNamespace(session=1, token="mock", stop=AsyncMock(return_value={"released": True}))
        self.observer = Observer(self.api, clock=lambda: self.now)
        self.probe = Probe(self.api)
        self.strategy = Strategy(self.api, self.probe)
        self.combat = Combat(self.probe, self.strategy, "zombie", clock=lambda: self.now)
        self.initial = self.publish(mob(7, 3.05))
        self.probe.enter(self.initial)
        self.combat.enter(self.initial)

    def publish(self, *mobs, **status):
        scope = self.api.session, "test", "overworld", None
        self.observer._hostiles = scope, self.now, mobs
        self.observer.publish({"pos": [0, 64, 0], "health": 20, "ready": True, "alive": True,
                               "server": "test", "dimension": "overworld", "on_ground": True, **status})
        return self.observer.latest

    async def arm(self):
        self.probe.evade_args = AsyncMock(return_value={"forward": True, "yaw": 0, "ms": 250, "wait": False})
        self.probe.dropped_items = AsyncMock(return_value=[])
        return await self.combat.engage(self.initial, {"held": {"name": "iron_sword"}})

    async def test_only_selected_target_can_be_attacked(self):
        attack = await self.arm()
        self.assertEqual(options(["run", "--goal-mob", "zombie"]).goal_mob, "zombie")
        self.assertEqual(attack.args, {"entity_id": 7, "chase": False, "feedback": True,
                                       "timeout": ATTACK_WINDOW_MS, "stop_on": []})
        self.assertTrue(self.combat.can_continue(self.initial, attack))
        self.now += 0.1
        second = self.publish(mob(7, 3.05), mob(8, 2.3, "spider"))
        self.assertTrue(self.combat.can_continue(second, attack, in_flight=True))
        crowded = self.publish(*second.hostiles, mob(9, 3.2))
        self.assertFalse(self.combat.can_continue(crowded, attack, in_flight=True))

    async def test_engagement_counts_threat_reach_and_checks_health_and_main_hand(self):
        self.combat.goal = None
        await self.arm()
        sword = {"name": "diamond_sword"}
        nearby = (mob(7, 2.9), mob(8, 2.8))
        third = self.publish(*nearby, mob(9, 8), health=12, held=sword)
        self.assertEqual(len(self.combat.threats(third)), 2)
        self.assertIsNotNone(await self.combat.engage(third, {"held": sword}))
        archer = self.publish(*nearby, mob(9, 8, "skeleton"), health=12, held=sword)
        self.assertEqual(len(self.combat.threats(archer)), 3)
        self.assertIsNone(await self.combat.engage(archer, {"held": sword}))
        self.probe.isolated_mobs = lambda *_: {9}
        isolated = self.publish(*nearby, mob(9, 3), health=12, held=sword)
        self.assertEqual(len(self.combat.threats(isolated)), 2)
        low = self.publish(*nearby, health=11, held=sword)
        self.assertIsNone(await self.combat.engage(low, {"held": sword}))
        unarmed = self.publish(*nearby, health=12, held=None)
        self.assertIsNone(await self.combat.engage(unarmed, {"held": sword}))

    async def test_combat_can_approach_in_a_mine_until_the_landing_would_add_a_third_threat(self):
        near = (mob(7, 3.8), mob(8, 4.7))
        held = {"name": "stone_axe"}
        standing = {"pos": (0.5, 64, 0.5), "health": 12, "held": held}
        snap = self.publish(*near, **standing)
        landing = (1, 64, 0)
        args = {"forward": True, "yaw": -1.57, "ms": 200, "wait": False}
        self.strategy.passage_rooms.add((0, 64, 0))
        self.probe.evade_args = AsyncMock(side_effect=lambda _, point: args if point == landing else None)
        executor = Executor(self.api, self.observer, self.probe, None, self.strategy, combat=self.combat)

        action = await self.combat.engage(snap, {"held": held})
        self.assertEqual((action.verify, action.evidence), ("evade", landing))
        self.assertEqual(len(self.combat.threats(snap, point=landing)), 2)
        self.assertTrue(self.combat.can_continue(snap, action))
        self.assertTrue(await executor.precheck(action, snap))
        self.assertFalse(await executor.precheck(replace(action, target_entity=None), snap))

        for third in (mob(9, 4.9), mob(9, 15, "skeleton")):
            with self.subTest(third=third["name"]):
                crowded = self.publish(*near, third, **standing)
                self.assertEqual(len(self.combat.threats(crowded)), 1)
                self.assertEqual(len(self.combat.threats(crowded, point=landing)), 3)
                self.assertFalse(self.combat.can_continue(crowded, action))

    async def test_ordinary_melee_can_swing_after_a_short_guard(self):
        self.combat.goal = None
        await self.arm()
        inventory = {"held": {"name": "diamond_sword"}, "offhand": {"name": "shield"}}
        guard = await self.combat.engage(self.initial, inventory)
        self.assertEqual((guard.verify, guard.purpose), ("shield", "engagement_guard"))
        self.combat.guard_ready = True
        attack = await self.combat.engage(self.initial, inventory)
        self.assertEqual((attack.verify, attack.args["max_hits"]), ("target_attack", 1))

    def test_retreat_can_reflect_one_already_reachable_fireball(self):
        snap = self.publish(mob(7, 12, "ghast"), health=11, held=None)
        flight = GhastFlight(self.now, 44, 7, (3, 65, 0), (-1, 0, 0), 2.9, (-1.57, 0.05), True)
        self.combat.start_retreat()
        self.assertEqual(self.combat.reflect_fireball(flight, emergency=True).projectile, 44)
        self.combat.retreat_reflected = True
        self.combat.start_retreat()
        self.assertIsNone(self.combat.reflect_fireball(replace(flight, ident=45), emergency=True))
        self.combat.finish_retreat()
        self.assertIsNotNone(self.combat.reflect_fireball(replace(flight, ident=45), emergency=True))

    async def test_close_melee_attacks_first_and_backs_off_on_a_verified_exit_during_cooldown(self):
        snap = self.publish(mob(7, 2.1))
        self.probe.dropped_items = AsyncMock(return_value=[])
        controls = {"forward": True, "yaw": 1.57, "ms": 180, "wait": False}
        self.probe.evade_args = AsyncMock(side_effect=lambda _, point: controls if point == (-1, 64, 0) else None)
        self.assertEqual((await self.combat.engage(snap, {"held": {"name": "iron_sword"}})).verify, "target_attack")
        self.combat.next_swing = 1
        action = await self.combat.engage(snap, {"held": {"name": "iron_sword"}})
        self.assertEqual((action.verify, action.evidence, action.target_entity), ("evade", (-1, 64, 0), 7))
        self.probe.evade_args.return_value = None
        self.probe.evade_args.side_effect = None
        self.assertIsNone(await self.combat.engage(snap, {"held": {"name": "iron_sword"}}))

    async def test_hazard_window_has_one_swing_and_keeps_weapon_cooldown(self):
        await self.arm()
        snap = self.publish(mob(7, 2.8), health=12)
        action = await self.combat.engage(snap, {"held": {"name": "iron_axe"}})
        self.assertEqual((action.args["max_hits"], action.args["timeout"]), (1, 450))
        self.combat.attack_receipt(action, snap, {"interval_ms": 1111, "ms": 41, "hit_log": [
            {"entity_id": 7, "dist": 3.05, "target_pos": [3, 64, 0], "t_ms": 10}]})
        self.now += 0.7
        self.assertIsNone(await self.combat.engage(snap, {"held": {"name": "iron_axe"}}))
        self.now += 0.4
        self.assertEqual((await self.combat.engage(snap, {"held": {"name": "iron_axe"}})).args["max_hits"], 1)

    def test_swing_limit_uses_current_distance_when_entity_scan_lags(self):
        snap = self.publish(mob(7, 3.1), nearest_hostile={"id": 7, "name": "zombie", "dist": 2.7})
        self.assertEqual(self.combat.attack_limit(snap, 7, (3.1, 64, 0))["max_hits"], 1)

    def test_incoming_arrow_raises_shield_only_with_enough_time(self):
        arrow = ArrowThreat(31, (0, 65, 0), (0, 1), 0.38)
        shield = {"offhand": {"name": "shield"}}
        guard = self.combat.guard_arrow(self.initial, shield, arrow)
        self.assertEqual((guard.verify, guard.args["ms"], guard.args["aim"]["z"]), ("shield", 580, -4))
        self.assertIsNone(self.combat.guard_arrow(self.initial, shield, replace(arrow, seconds=0.2)))
        self.assertIsNone(self.combat.guard_arrow(self.initial, {}, arrow))

    def test_retreat_reuses_verified_straight_lane_only_while_moving(self):
        self.now = time.monotonic()
        start = self.publish(mob(7, 3), pos=[0.5, 64, 0.5])
        args = {"forward": True, "sprint": True, "yaw": 0, "ms": 650, "wait": False}
        action = Action("control", args, "撤离", "sprint", emergency=True, evidence=(0, 64, -4))
        executor = Executor(self.api, self.observer, self.probe, Mock(), self.strategy, combat=self.combat)
        executor.held_movement = HeldMovement(action, start.scope, start.pos, self.now + 0.65, start.danger)
        extended = replace(action, evidence=(0, 64, -6))
        self.now += 0.2
        held = {"keys": ["forward", "sprint"], "release_in_ms": 400}
        self.publish(pos=[0.5, 64, -0.1], velocity=[0, 0, -4], held_controls=held)
        self.assertTrue(executor.can_keep_moving(extended))
        self.assertFalse(executor.can_keep_moving(replace(extended, evidence=(1, 64, -6))))
        self.assertFalse(executor.can_keep_moving(replace(extended, emergency=False)))
        self.publish(pos=[0.5, 64, -0.1], velocity=[0, 0, 0], held_controls=held)
        self.assertFalse(executor.can_keep_moving(extended))
        self.publish(pos=[0.5, 64, -0.1], velocity=[0, 0, -4], held_controls={**held, "release_in_ms": 40})
        self.assertFalse(executor.can_keep_moving(extended))

    async def test_ghast_requires_matching_control_and_kill_evidence(self):
        self.combat.goal = "ghast"
        self.probe.floor_check = AsyncMock(return_value=SimpleNamespace(safe=True))
        self.probe.dropped_items = AsyncMock(return_value=[])
        ghast = mob(7, 12, "ghast")
        sword = {"name": "diamond_sword"}
        snap = self.publish(ghast, held=sword)
        aim = await self.combat.engage(snap, {})
        self.assertEqual((aim.name, aim.target_entity, aim.args["y"]), ("look", 7, 66))
        event = {"type": "ghast_flight", "id": 44, "t": 10_000, "shooter": 7, "pos": [3, 65, 0],
                 "direction": [-1, 0, 0], "distance": 2.9, "aim": [-1.57, 0.05]}
        with patch("mc_harness.world.time.time", return_value=10):
            self.assertTrue(self.observer.track_ghast(event, snap))
            snap = self.publish(ghast, held=sword)
            action = await self.combat.engage(snap, {})
            self.assertEqual((action.name, action.verify, action.projectile), ("control", "ghast_deflect", 44))
            self.assertFalse(self.combat.reflection_receipt(action, snap, {"hits": [{"entity": {"id": 45, "name": "fireball"}}]}))
            self.assertTrue(self.combat.reflection_receipt(action, snap, {"hits": [{"entity": {"id": 44, "name": "fireball"}}]}))
            self.assertTrue(self.observer.track_ghast(
                {"type": "ghast_reflection_kill", "id": 7, "t": 10_000, "projectile": 44, "pos": [12, 64, 0]}, snap))
        death = self.publish(ghast, held=sword)
        self.assertIsNone(await self.combat.engage(death, {}))
        self.probe.dropped_items.return_value = [{"id": 50, "item": "ghast_tearx1", "pos": [12, 64, 0]}]
        self.assertEqual(await self.combat.kill_result(death), "目标完成")
        self.api.session += 1
        new_scope = self.publish()
        self.combat.enter(new_scope)
        self.assertIsNone(new_scope.ghast_kill)
        self.assertFalse(self.combat.reflected)

    async def test_entity_scan_requests_ghast_by_name(self):
        ghast = {**mob(7, 12, "ghast"), "type": "mob"}
        self.api.observe = AsyncMock(return_value={"entities": [ghast]})
        await self.observer.refresh_hostiles(self.initial)
        self.api.observe.assert_awaited_once_with("get_entities", {"radius": 14, "types": ["hostile", "ghast"]})
        self.assertEqual(self.observer.latest.hostiles[0]["name"], "ghast")

    async def test_observer_forgets_expired_removed_and_out_of_scope_arrows(self):
        arrow = {"type": "arrow_flight", "id": 11, "t": time.time() * 1000, "pos": [-5, 65, 0], "velocity": [30, 0, 0]}
        with patch("mc_harness.world.time.time", return_value=arrow["t"] / 1000):
            self.assertTrue(self.observer.track_arrow(arrow, self.initial))
            self.assertEqual(self.publish().arrows, ((11, 0, (-5, 65, 0), (30, 0, 0)),))
            self.assertTrue(self.observer.track_arrow({"type": "arrow_gone", "id": 11}, self.observer.latest))
            self.assertEqual(self.publish().arrows, ())
            self.assertTrue(self.observer.track_arrow(arrow, self.observer.latest))
            self.now = 0.8
            self.assertEqual(self.publish().arrows, ())
            self.assertTrue(self.observer.track_arrow(arrow, self.observer.latest))
        self.api.session += 1
        self.assertEqual(self.publish().arrows, ())

    def test_observer_measures_draw_and_shot_interval_per_shooter(self):
        def record(at, event, **fields):
            self.now = at
            snap = self.publish()
            self.assertTrue(self.observer.track_bow({"type": event, "t": 10_000, **fields}, snap))
            return self.publish()

        with patch("mc_harness.world.time.time", return_value=10):
            drawing = record(0, "bow_draw", id=7, drawing=True)
            record(1, "arrow_flight", shooter=7)
            record(2, "arrow_flight", shooter=8)
            record(3, "bow_draw", id=7, drawing=True)
            fired = record(4, "arrow_flight", shooter=7)
            self.assertEqual(drawing.bows[7].draw_at, 0)
            self.assertIsNone(fired.bows[7].draw_at)
            self.assertEqual((fired.bows[7].draw_duration, fired.bows[7].interval), (1, 3))
            self.assertIsNone(fired.bows[8].interval)
        self.api.session += 1
        self.assertEqual(self.publish().bows, {})

    def test_observer_keeps_blaze_volley_after_charge_lowers(self):
        def record(at, kind, ident=7, **data):
            self.now = at
            snap = self.publish()
            self.assertTrue(self.observer.track_blaze({"type": kind, "id": ident, "t": 10_000, **data}, snap))
            return self.publish()

        with patch("mc_harness.world.time.time", return_value=10):
            charged = record(0, "blaze_charge", charging=True)
            record(3, "blaze_fireball")
            record(3.1, "blaze_fireball", ident=8)
            record(3.3, "blaze_fireball")
            record(3.6, "blaze_fireball")
            cooled = record(3.9, "blaze_charge", charging=False)
            self.assertEqual(charged.blazes[7], BlazeVolley(0, charged_at=0))
            self.assertEqual(cooled.blazes[7], BlazeVolley(3.9, fired_at=3.6, shots=3))
            self.assertEqual(cooled.blazes[8].shots, 1)
        self.api.session += 1
        self.assertEqual(self.publish().blazes, {})

    async def test_blaze_blocks_full_volley_and_resumes_same_target(self):
        self.combat.goal = "blaze"
        self.initial = self.publish(mob(7, 2.8, "blaze"), pos=(0.5, 64, 0.5))
        await self.arm()
        inventory = {"held": {"name": "iron_sword"}, "offhand": {"name": "shield"}}
        attack = await self.combat.engage(self.initial, inventory)
        firing = replace(self.initial, blazes={7: BlazeVolley(0, charged_at=0)})
        self.now = 2.30
        self.assertTrue(self.combat.can_continue(firing, attack, in_flight=True))
        self.now = 2.45
        guard = self.combat.blaze_guard(firing)
        self.assertEqual(guard.shooter, 7)
        self.assertFalse(self.combat.can_continue(firing, attack, in_flight=True))
        action = self.combat.defend_blaze(inventory, guard)
        self.assertEqual((action.verify, action.target_entity), ("shield", 7))
        self.assertGreater(action.args["ms"], 1500)
        self.combat.blaze_guarded_until[guard.shooter] = guard.until
        self.now = 4.0
        cooled = replace(self.initial, blazes={7: BlazeVolley(3.9, fired_at=3.6, shots=3)})
        self.assertTrue(self.combat.can_continue(cooled, attack))
        self.assertEqual(self.combat.target, 7)

    async def test_active_blaze_respects_immunity_but_retreats_from_lava_and_low_health(self):
        self.combat.goal = "blaze"
        self.initial = self.publish(mob(7, 2.8, "blaze"), pos=(0.5, 64, 0.5))
        await self.arm()
        inventory = {"held": {"name": "iron_sword"}, "offhand": {"name": "shield"}}
        attack = await self.combat.engage(self.initial, inventory)
        hot = {**self.initial.status, "on_fire": True}
        self.assertFalse(self.combat.can_continue(replace(self.initial, status=hot), attack))
        protected = {**hot, "effects": [{"name": "fire_resistance", "duration_s": 3}]}
        self.assertTrue(self.combat.can_continue(replace(self.initial, status=protected), attack))
        for state in ({**protected, "in_lava": True}, {**protected, "health": 10}):
            self.assertFalse(self.combat.can_continue(replace(self.initial, status=state), attack))

    async def test_bow_window_interrupts_attack_and_prefers_shield_or_lateral_dodge(self):
        self.combat.goal = "skeleton"
        initial = self.publish(mob(7, 2.1, "skeleton"), pos=(0.5, 64, 0.5))
        self.initial = initial
        attack = await self.arm()
        draw = replace(initial, bows={7: BowTiming(4, draw_at=4, fired_at=2, interval=3)})
        self.now = 4.38
        self.assertIsNone(self.combat.bow_shot(draw))
        shielded = replace(draw, status={**draw.status, "offhand": {"name": "shield"}})
        shot = self.combat.bow_shot(shielded)
        self.assertEqual(shot.source, "拉弓")
        self.assertFalse(self.combat.can_continue(shielded, attack, in_flight=True))
        guard = await self.combat.defend_bow(shielded, {"offhand": {"name": "shield"}}, shot)
        self.assertEqual((guard.verify, guard.target_entity), ("shield", 7))
        self.assertGreater(guard.args["ms"], 550)
        self.now = 4.71
        self.probe.archer_lanes = lambda snap, end=None, **kwargs: [(7, (2.1, 64, 0), end is None or end[2] < 2)]
        self.probe.evade_args.side_effect = lambda _, point: {"ms": 230 * abs(point[2])}
        shot = self.combat.bow_shot(draw)
        movement = await self.combat.defend_bow(draw, {}, shot)
        self.assertEqual((movement.summary, movement.evidence), ("放箭前横移", (0, 64, -2)))
        self.combat.bow_handled[shot.shooter] = shot
        self.assertTrue(self.combat.can_continue(draw, attack))
        self.assertEqual(self.combat.target, 7)

    async def test_bow_interval_is_fallback_and_cover_suppresses_warning(self):
        self.combat.goal = "skeleton"
        self.initial = self.publish(mob(7, 2.1, "skeleton"), pos=(0.5, 64, 0.5))
        await self.arm()
        self.now = 5.78
        current = replace(self.initial, bows={7: BowTiming(3, fired_at=3, interval=3)})
        self.assertEqual(self.combat.bow_shot(current).source, "发射间隔")
        self.assertIsNone(self.combat.bow_shot(replace(current, bows={8: current.bows[7]})))
        self.probe.archer_lanes = lambda *args, **kwargs: [(7, (2.1, 64, 0), False)]
        self.assertIsNone(self.combat.bow_shot(current))

    async def test_active_skeleton_equips_inventory_shield_in_offhand(self):
        self.combat.goal = "skeleton"
        self.initial = self.publish(mob(7, 2.1, "skeleton"), pos=(0.5, 64, 0.5))
        await self.arm()
        inventory = {"held": {"name": "iron_sword"}, "items": [{"name": "shield", "count": 1}]}
        action = await self.combat.engage(self.initial, inventory)
        self.assertEqual((action.name, action.args, action.target_entity),
                         ("equip", {"item": "shield", "slot": "off-hand"}, 7))
        self.assertTrue(self.combat.can_continue(self.initial, action))

    async def test_dodge_uses_short_lateral_move_and_keeps_active_target(self):
        initial = self.publish(mob(7, 2.1), pos=(0.5, 64, 0.5))
        self.initial = initial
        attack = await self.arm()
        current = replace(initial, arrows=((11, time.monotonic(), (-4, 65.4, 0.5), (25, 0, 0)),))
        self.probe.archer_lanes = lambda snap, end=None: [(7, (2.1, 64, 0), end is None or abs(end[2] - 0.5) < 2)]
        self.probe.evade_args.side_effect = lambda _, point: (None if point[2] < 0 else {"ms": 250})
        self.assertFalse(self.combat.can_continue(current, attack, in_flight=True))
        action = await self.combat.dodge_arrow(current, self.probe.incoming_arrow(current))
        self.assertEqual((action.summary, action.evidence, action.target_entity), ("横移躲箭", (0, 64, 1), 11))
        self.assertEqual(self.combat.target, attack.target_entity)
        self.assertTrue(self.combat.can_continue(initial, attack))

    async def test_attack_waits_for_brief_knockback_and_replans_if_target_stays_out_of_range(self):
        attack = await self.arm()
        self.now = 0.2
        self.assertTrue(self.combat.can_continue(self.publish(mob(7, 4)), attack, in_flight=True))
        self.now = 0.8
        self.assertTrue(self.combat.can_continue(self.publish(mob(7, 3.1)), attack, in_flight=True))
        self.now = 1.0
        self.assertTrue(self.combat.can_continue(self.publish(mob(7, 4.5)), attack, in_flight=True))
        self.now = 1.8
        self.assertTrue(self.combat.can_continue(self.publish(mob(7, 4.2)), attack, in_flight=True))
        self.now = 2.6
        self.assertFalse(self.combat.can_continue(self.publish(mob(7, 4.5)), attack, in_flight=True))

    async def test_damage_during_counted_encounter_only_forces_retreat_below_health_threshold(self):
        attack = await self.arm()
        self.now += 0.1
        hurt = self.publish(mob(7, 3.05), health=17)
        self.assertTrue(self.combat.can_continue(hurt, attack))
        self.assertTrue(self.combat.can_continue(hurt, attack, in_flight=True))
        self.assertTrue(self.combat.can_continue(self.publish(mob(7, 3.05), health=17), attack))
        self.now += 0.1
        low = self.publish(mob(7, 3.05), health=11)
        self.assertFalse(self.combat.can_continue(low, attack, in_flight=True))
        self.now += 0.6
        unknown = self.publish(mob(7, 3.05), health=15)
        self.assertTrue(self.combat.can_continue(unknown, attack, in_flight=True))
        outside = self.publish(mob(7, 5), health=14)
        self.assertIsNone(self.combat.interrupted_by(outside))

    async def test_creeper_uses_a_checked_exit_before_offhand_shield(self):
        close = self.publish(mob(8, 2.4, "creeper"))
        equipment = {"offhand": {"name": "shield"}}
        escape = Action("control", {}, "撤退", "evade", emergency=True, evidence=(-3, 64, 0))
        with patch.object(self.strategy, "retreat_from_hostiles", return_value=escape):
            self.assertIs(await self.combat.retreat_action(close, equipment, "附近有敌对生物"), escape)
        with patch.object(self.strategy, "retreat_from_hostiles", return_value=None):
            action = await self.combat.retreat_action(close, equipment, "附近有敌对生物")
        self.assertEqual((action.verify, action.args["ms"], action.target_entity), ("shield", 1600, 8))

    async def test_twice_stalled_blocks_exit_at_the_same_origin(self):
        moving = Action("control", {}, "撤离", "evade", emergency=True, evidence=(-1, 64, 0))
        after = self.publish(mob(7, 2.1), pos=[-0.05, 64, 0])
        self.assertFalse(self.combat.retreat_progress(self.initial, after, moving)[2])
        self.assertTrue(self.combat.retreat_progress(self.initial, after, moving)[2])
        self.assertIn(((0, 64, 0), (-1, 0, 0)), self.combat.blocked_edges)

    async def test_retreat_does_not_extend_enemy_count_beyond_threat_range(self):
        self.combat.start_retreat()
        outside_initial_range = self.publish(mob(7, 6))
        self.assertIsNone(danger(outside_initial_range, self.probe))
        self.assertFalse(self.combat.threats(outside_initial_range))

    async def test_short_retreat_checks_progress_once_before_the_press_expires(self):
        self.api.act = AsyncMock(return_value={"held": ["forward"]})
        journal = SimpleNamespace(start_action=AsyncMock(return_value=1),
                                  finish_action=AsyncMock(), trace=Mock())
        executor = Executor(self.api, self.observer, self.probe, journal, self.strategy)
        executor.precheck = AsyncMock(return_value=True)
        action = Action("control", {"ms": 200, "yaw": 1.57, "forward": True, "wait": False},
                        "撤离", "evade", emergency=True, evidence=(-2, 64, 0))

        async def observe_sample(scope, after):
            self.assertEqual(scope, self.initial.scope)
            self.assertGreater(after, 0)
            self.assertLess(after, 0.2)
            self.now = after
            return self.publish(mob(7, 2.1), pos=[-0.4, 64, 0.1]).status

        self.observer.status_after = AsyncMock(side_effect=observe_sample)
        result = await executor.perform(action, self.initial, {}, time.monotonic() + 1)
        self.assertEqual(result, "success")
        self.observer.status_after.assert_awaited_once()
        self.assertIs(executor.retreat_sample, self.observer.latest)

    async def test_daylight_retreat_can_use_a_long_sprint_at_full_health(self):
        async def flat_world(name, args):
            return {"name": "stone" if args["pos"][1] == 63 else "air"}

        self.api.observe = flat_world
        snap = self.publish(mob(7, 2.1), pos=[0.5, 64, 0.5], is_day=True, food=20)
        self.combat.start_retreat()
        action = await self.combat.retreat_action(snap, {}, "附近有敌对生物")
        self.assertEqual(action.verify, "sprint")
        self.assertGreater(action.args["ms"], 500)

    async def test_killed_receipt_requires_new_local_drop(self):
        attack = await self.arm()
        old = {"id": 9, "item": "rotten_fleshx1", "pos": [2, 64, 0]}
        self.combat.drop_ids.add(9)
        self.combat.attack_receipt(attack, self.initial, {"killed": True, "hit_log": [
            {"entity_id": 7, "dist": 2.1, "target_pos": [2, 64, 0]}]})
        self.probe.dropped_items.return_value = [old, {**old, "id": 10, "pos": [6, 64, 0]}]
        self.assertIsNone(await self.combat.kill_result(self.initial))
        self.now += 2
        self.assertEqual(await self.combat.kill_result(self.initial), "击杀待确认")
        self.probe.dropped_items.return_value = [old, {**old, "id": 11}]
        self.assertEqual(await self.combat.kill_result(self.initial), "目标完成")

    async def test_single_swing_can_use_correlated_lan_death_and_new_drop(self):
        attack = await self.arm()
        self.combat.attack_receipt(attack, self.initial, {"killed": False, "hit_log": [
            {"entity_id": 7, "dist": 2.1, "target_pos": [2, 64, 0]}]})
        self.now += 0.2
        gone = self.publish()
        self.assertIsNone(await self.combat.engage(gone, {"held": {"name": "diamond_sword"}}))
        self.assertIsNone(await self.combat.kill_result(gone))
        self.probe.dropped_items.return_value = [{"id": 11, "item": "rotten_fleshx1", "pos": [3, 64, 0]}]
        confirmed = replace(gone, defeated={7: (self.now, (3, 64, 0))})
        self.assertEqual(await self.combat.kill_result(confirmed), "目标完成")

    async def test_reconnect_releases_held_retreat(self):
        action = Action("control", {"forward": True, "yaw": 0}, "撤离", "evade",
                        emergency=True, evidence=(0, 64, 1))
        journal = SimpleNamespace(event=AsyncMock())
        executor = Executor(self.api, self.observer, self.probe, journal, self.strategy, combat=self.combat)
        executor.held_movement = HeldMovement(action, self.initial.scope, self.initial.pos,
                                              time.monotonic() + 1, self.initial.danger)
        worker = asyncio.create_task(executor.safety_loop())
        try:
            self.api.session += 1
            self.publish()
            await asyncio.sleep(0)
            self.api.stop.assert_awaited_once()
            self.assertIsNone(executor.held_movement)
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    async def test_ordinary_held_controls_stop_on_damage_and_retry_unconfirmed_release(self):
        start = self.publish(pos=[0.5, 64, 0.5])
        args = {"forward": True, "sprint": True, "yaw": 0, "ms": 1000, "wait": False}
        action = Action("control", args, "走向矿道", "sprint", evidence=(0, 64, -3))
        self.api.stop.side_effect = ({"released": False}, {"released": True})
        executor = Executor(self.api, self.observer, self.probe, SimpleNamespace(event=AsyncMock()), self.strategy)
        held = HeldMovement(action, start.scope, start.pos, time.monotonic() + 1, start.danger)
        executor.held_movement = held
        self.observer.danger += 1
        self.publish(pos=[0.5, 64, 0.3], health=17)
        worker = asyncio.create_task(executor.safety_loop())
        try:
            await asyncio.sleep(0)
            self.api.stop.assert_awaited_once()
            self.assertIs(executor.held_movement, held)
            self.assertFalse(executor.can_keep_moving(action))
            executor._next_stop = 0
            self.publish(pos=[0.5, 64, 0.2], health=17)
            await asyncio.sleep(0)
            self.assertEqual(self.api.stop.await_count, 2)
            self.assertIsNone(executor.held_movement)
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    async def test_emergency_control_replaces_ordinary_press_without_stopping_new_action(self):
        start = self.publish(pos=[0.5, 64, 0.5])
        args = {"forward": True, "yaw": 0, "ms": 1000, "wait": False}
        approach = Action("control", args, "走向矿道", "evade", evidence=(0, 64, -3))
        retreat = replace(approach, emergency=True, evidence=(0, 64, 3))
        executor = Executor(self.api, self.observer, self.probe, SimpleNamespace(event=AsyncMock()), self.strategy)
        executor.held_movement = HeldMovement(approach, start.scope, start.pos, time.monotonic() + 1, start.danger)
        self.observer.danger += 1
        self.publish(pos=[0.5, 64, 0.3], health=17)
        executor.active = retreat, start.scope, self.observer.danger
        worker = asyncio.create_task(executor.safety_loop())
        try:
            await asyncio.sleep(0)
            self.api.stop.assert_not_awaited()
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker

    async def test_raising_offhand_shield_aims_and_clears_posture(self):
        self.api.act = AsyncMock(side_effect=({}, {"blocking": True}, {}))
        executor = Executor(self.api, self.observer, self.probe, SimpleNamespace(), self.strategy)
        action = Action("posture", {"shield": True, "ms": 0}, "举盾", "shield", emergency=True, target_entity=7)
        await executor.raise_shield(action, self.initial)
        self.assertEqual([call.args for call in self.api.act.await_args_list],
                         [("look", {"entity_id": 7}), ("posture", {"shield": True}), ("posture", {})])
        self.assertIsNone(executor.shield_scope)

    async def test_short_retreat_brakes_before_an_unchecked_platform_edge(self):
        async def observe(name, args):
            x, y, z = args["pos"]
            return {"name": "stone" if y == 63 and z <= 2 else "air"}

        self.api.observe = observe
        snap = self.publish(pos=[0.5, 64, 0.5])
        unsafe_end = await self.probe.evade_args(snap, (0, 64, 2))
        safe_end = await self.probe.evade_args(snap, (0, 64, 1))
        self.assertLess(unsafe_end["ms"], 300)
        self.assertGreater(safe_end["ms"], 200)


class EmergencyChannelTests(unittest.IsolatedAsyncioTestCase):
    async def test_archer_ray_is_detected_but_cover_does_not_win_over_escape(self):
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
        self.assertEqual(danger(current, probe), "附近有敌对生物")
        source = (archer[0], archer[1] + 1.65, archer[2])
        samples = {point for x, y, z in (bot, behind_wall) for height in (1.0, 1.55)
                   for point in ray_cells((x, y + height, z), source)}
        await asyncio.gather(*(probe.block(current, point) for point in samples))
        self.assertEqual(danger(current, probe), ARCHER_EXPOSURE)
        action = await Strategy(api, probe).recover(current, {}, ARCHER_EXPOSURE)
        self.assertEqual((action.name, action.evidence, action.summary),
                         ("control", (0, 64, 9), "沿已核对路段疾跑，避开射线"))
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

    async def test_night_escape_can_use_a_verified_downhill_step(self):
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
        action = await strategy.recover(current, {"items": []}, "附近有敌对生物")
        self.assertEqual((action.name, action.verify, action.evidence), ("control", "evade", step))
        blocks[clearance] = "stone"
        probe.invalidate()
        self.assertIsNone(await strategy.recover(current, {"items": []}, "附近有敌对生物"))

    async def test_retreat_from_close_enemy_does_not_dispatch_a_swing(self):
        strategy = Strategy(None, Probe(None))
        creeper = snapshot(mob(3, 4, "creeper"), is_day=False, on_ground=True)
        retreat = Action("move_to", {}, "撤退", "move", emergency=True, evidence=(-1, 64, 0))
        with patch.object(strategy, "retreat_from_hostiles", return_value=retreat):
            for ident, name in enumerate(("spider", "zombie"), 1):
                current = snapshot(mob(ident, 2, name), is_day=False, on_ground=True)
                action = await strategy.recover(current, {"held": {"name": "stone_sword"}}, "附近有敌对生物")
                self.assertIs(action, retreat)
            self.assertIs(await strategy.recover(creeper, {}, "附近有敌对生物"), retreat)
        clear_lane = Action("control", {}, "疾跑", "sprint", emergency=True, evidence=(-7, 64, 0))
        current = snapshot(mob(4, 2, "spider"), is_day=False, on_ground=True)
        with patch.object(strategy, "retreat_from_hostiles", return_value=clear_lane):
            self.assertIs(await strategy.recover(current, {}, "附近有敌对生物"), clear_lane)

    async def test_trapped_retreat_does_not_swing_and_can_block_a_creeper(self):
        probe = Probe(None)
        strategy = Strategy(None, probe)
        current = snapshot(mob(3, 2.6, "skeleton"), mob(2, 1.8, "spider"), mob(1, 1.2, "creeper"),
                           is_day=False, on_ground=True)
        with (patch.object(strategy, "retreat_from_hostiles", return_value=None),
              patch.object(strategy, "immediate_escape", return_value=None)):
            self.assertIsNone(await strategy.recover(current, {}, "附近有敌对生物"))
            shield = await strategy.recover(current, {"items": [{"name": "shield", "count": 1}]}, "附近有敌对生物")
            self.assertEqual(shield.target_entity, 1)

    async def test_retreat_fallback_at_eleven_health_uses_cached_terrain_and_avoids_lava(self):
        async def observe(*args):
            self.fail("危急短冲不能同步查询方块")

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        current = snapshot(mob(1, 2.9), pos=(0.5, 64, 0.5), health=11, held={"name": "stone_axe"},
                           is_day=True, on_ground=True, food=20)
        probe.enter(current)
        probe.walked.extend(((-1, 64, 0), (-2, 64, 0), (0, 64, 1), (0, 64, 2)))
        strategy = Strategy(api, probe)
        combat = Combat(probe, strategy)
        self.assertTrue(combat.must_retreat(current, combat.threats(current)))
        with patch.object(strategy, "retreat_from_hostiles", return_value=None):
            action = await combat.retreat_action(current, {}, "附近有敌对生物")
            self.assertEqual((action.verify, action.evidence, action.args["wait"]), ("burst", (-1, 64, 0), False))
            self.assertTrue(await Executor(api, None, probe, None, strategy).precheck(action, current))
            probe.cache[(current.scope, (-1, 63, 0))] = (float("inf"), {"name": "lava"})
            action = await combat.retreat_action(current, {}, "附近有敌对生物")
            self.assertEqual((action.verify, action.evidence), ("burst", (0, 64, 1)))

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
            self.assertEqual(reason, "附近有敌对生物")
            self.assertEqual(current.arrow_hit[0], 7)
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
