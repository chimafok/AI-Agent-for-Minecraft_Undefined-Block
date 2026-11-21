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
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from mc_harness.__main__ import main, options, run_recorded_test
from mc_harness.api import GameClient
from mc_harness.demo import DemoWorld, run_demo
from mc_harness.execution import Executor
from mc_harness.journal import Journal
from mc_harness.model import Advisor
from mc_harness.probe import Probe, SCAN_OFFSETS
from mc_harness.strategy import Action, Candidate, Strategy, move
from mc_harness.world import Observer


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_cube_scanner_uses_get_block_and_reuses_overlap_after_moving(self):
        self.assertEqual(len(SCAN_OFFSETS), 25 ** 3)
        self.assertIn((12, -12, 12), SCAN_OFFSETS)
        self.assertEqual(SCAN_OFFSETS[0], (0, 0, 0))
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
                         [("diamond_ore", buried), ("diamond_ore", exposed)])
        self.assertIn(exposed, probe.cube_seen)
        self.assertEqual(await probe.ore_candidates(snap, {"diamond_ore"}),
                         [("diamond_ore", buried), ("diamond_ore", exposed)])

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
        bag = Counter(wooden_pickaxe=1)
        strategy = Strategy(api, probe, allow_pickup=False)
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
        self.assertEqual((action.name, action.verify, action.evidence), ("control", "sprint", (7, 64, 0)))
        self.assertFalse(action.args["wait"])

    async def test_prepares_wood_on_the_surface_before_digging_a_mine(self):
        log = (1, 64, 0)

        async def observe(name, args):
            if name == "find_blocks":
                return {"blocks": [{"name": "oak_log", "pos": log}]}
            return {"name": "air"}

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
        self.assertTrue(strategy.mining_wood_ready)
        strategy.mining_wood_ready = False
        with patch.object(strategy, "gather", return_value=None):
            self.assertIsNone(await strategy.prepare_mining_wood(snap, {}, Counter(oak_log=1)))
        self.assertTrue(strategy.mining_wood_ready)

    async def test_enclosed_mining_keeps_the_wall_next_to_an_open_cave(self):
        air = {(0, 55, 0), (0, 56, 0), (1, 54, 1)}

        async def observe(name, args):
            self.assertEqual(name, "get_block")
            return {"name": "air" if tuple(args["pos"]) in air else "stone"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, 55, 0.5), scope=(1, "mock", "overworld", None),
                               status={"on_ground": True})
        probe = Probe(api)
        probe.enter(snap)
        self.assertFalse(await probe.enclosed_mining_step(snap, (1, 54, 0)))
        strategy = Strategy(api, probe, enclosed_mining=True)
        action = await strategy.descend(snap, {"held": {"name": "stone_pickaxe"}}, Counter(stone_pickaxe=1))
        self.assertEqual((action.name, action.evidence), ("dig", (-1, 56, 0)))

    async def test_daylight_entrance_still_needs_dry_solid_bottom_walls(self):
        blocks = {(1, 69, 0): "stone", (2, 70, 0): "stone", (2, 69, 0): "stone",
                  (1, 70, 1): "stone", (1, 69, 1): "stone",
                  (1, 70, -1): "stone", (1, 69, -1): "stone"}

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
        self.assertFalse(await probe.surface_mining_step(snap, target))
        snap.status["is_day"] = True
        blocks[(1, 70, -1)] = "cave_air"
        probe.invalidate()
        self.assertFalse(await probe.surface_mining_step(snap, target))

    async def test_level_mining_detour_keeps_heading_until_it_can_descend_or_is_blocked(self):
        supports = {(0, 63, 0), (1, 63, 0), (2, 63, 0), (1, 63, 1),
                    (1, 66, 0), (2, 66, 0), (1, 66, 1)}

        async def observe(name, args):
            return {"name": "stone" if tuple(args["pos"]) in supports else "air"}

        api = SimpleNamespace(session=1, observe=observe)
        probe = Probe(api)
        snap = SimpleNamespace(
            scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
            status={"on_ground": True, "is_day": False},
        )
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        action = await strategy.descend(snap, {}, Counter())
        self.assertEqual(action.evidence, (1, 64, 0))
        snap.pos = (1.5, 64, 0.5)
        action = await strategy.descend(snap, {}, Counter(), toward=(1, 60, 5))
        self.assertEqual(action.evidence, (2, 64, 0))
        supports.update({(1, 62, -1), (1, 66, -1)})
        probe.invalidate()
        action = await strategy.descend(snap, {}, Counter())
        self.assertEqual(action.evidence, (1, 63, -1))
        supports.difference_update({(1, 62, -1), (2, 63, 0)})
        probe.invalidate()
        action = await strategy.descend(snap, {}, Counter())
        self.assertEqual(action.evidence, (1, 64, 1))

    async def test_miner_can_move_into_existing_dry_covered_passage_with_an_open_side(self):
        blocks = {(1, 63, 0): "deepslate", (1, 66, 0): "stone"}

        async def observe(name, args):
            return {"name": blocks.get(tuple(args["pos"]), "air")}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, 64, 0.5),
                               status={"on_ground": True, "is_day": False})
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
                               status={"on_ground": True, "food": 20, "health": 20})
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
        self.assertEqual((action.name, action.evidence), ("dig", (1, -11, 0)))

    async def test_digging_ordinary_rock_does_not_switch_away_from_a_usable_pickaxe(self):
        async def observe(name, args):
            return {"name": "deepslate"}

        api = SimpleNamespace(session=1, observe=observe)
        snap = SimpleNamespace(pos=(0.5, -12, 0.5), scope=(1, "mock", "overworld", None))
        probe = Probe(api)
        probe.enter(snap)
        strategy = Strategy(api, probe, enclosed_mining=True)
        bag = Counter({"stone_pickaxe": 1, "iron_pickaxe": 1})
        action = await strategy.dry_cut(snap, {"held": {"name": "iron_pickaxe"}}, bag,
                                        (1, -12, 0), "deepslate", "开凿台阶")
        self.assertEqual((action.name, action.block), ("dig", "deepslate"))

    async def test_low_durability_prepares_a_spare_and_uses_the_old_pick_until_it_breaks(self):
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
        self.assertIsNone(await strategy.prepare_spare_pickaxe(snap, {"held": old, "items": [old, fresh]}, bag, "diamond"))
        action = await strategy.prepare_spare_pickaxe(snap, {"held": old, "items": [fresh, old]}, bag, "diamond")
        self.assertEqual((action.args["slot"], action.verify), ("off-hand", "stash_spare_pick"))

        strategy.stored_spare_pick = pick
        action = await strategy.prepare_spare_pickaxe(snap, {"held": old, "offhand": fresh, "items": [old]},
                                                      Counter(iron_pickaxe=1), "diamond")
        self.assertIsNone(action)
        action = await strategy.prepare_spare_pickaxe(snap, {"offhand": fresh}, Counter(cobblestone=1), "diamond")
        self.assertEqual(action.args, {"item": "cobblestone", "slot": "off-hand"})
        self.assertIn("旧镐已用完", action.summary)
        strategy.stored_spare_pick = None
        action = await strategy.prepare_spare_pickaxe(snap, {"held": old, "offhand": {"name": "shield"},
                                                            "items": [fresh, old]}, bag, "diamond")
        self.assertIsNone(action)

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

    async def test_waiting_for_furnace_keeps_the_bot_near_the_input(self):
        async def observe(name, args):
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

    async def test_move_receipt_does_not_verify_an_unchanged_position(self):
        status = {"ready": True, "alive": True, "pos": [114.5, 75, -123.6]}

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
        self.assertFalse(await executor.verify(action, before, {}, snap, 0))
        check = asyncio.create_task(executor.verify(action, before, {}, snap, 1))
        await asyncio.sleep(0)
        self.assertFalse(check.done())
        status["pos"] = [114.5, 75, -122.5]
        observer.publish(status, 1)
        self.assertTrue(await check)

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

    async def test_reclaims_only_used_own_workstations_when_leaving(self):
        station = (1, 64, 0)

        async def observe(name, args):
            point = tuple(args["pos"])
            return {"name": "air" if point in {(0, 64, 0), (0, 65, 0)} else "stone"}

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
        self.assertEqual((await strategy.reclaim_station(snap, {}, (2, 64, 0), mining=True)).item, "crafting_table")
        self.assertEqual((await strategy.reclaim_station(snap, {}, (4, 64, 0), mining=True)).item, "crafting_table")
        self.assertEqual((await strategy.reclaim_station(snap, {}, departure)).item, "crafting_table")
        strategy.record_station_action(Action("place", {}, "", "place", "furnace", evidence=station))
        strategy.record_station_action(Action("window/act", {}, "", "gain", evidence=station))
        self.assertEqual((await strategy.reclaim_station(snap, {}, departure)).name, "window/view")
        view = {"sections": {"input": [], "fuel": [{"name": "coal", "count": 1}], "output": []},
                "info": {"burning": True}}
        strategy.furnaces[station] = time.monotonic(), view
        self.assertEqual((await strategy.reclaim_station(snap, {}, departure)).item, "furnace")
        self.assertEqual((await strategy.reclaim_station(snap, {}, (), crafting=True)).item, "furnace")
        for slot in ("input", "output"):
            view["sections"][slot] = [{"name": "raw_iron", "count": 1}]
            self.assertIsNone(await strategy.reclaim_station(snap, {}, departure))
            view["sections"][slot] = []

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
        self.assertIsNone(await strategy.mineral_pickup_stand(snap, dropped))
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
                               status={"on_ground": True})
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
        del blocks[(2, 64, 0)]
        probe.invalidate()
        scans.clear()
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        action = await strategy.gather(snap, {"held": {"name": "stone_pickaxe"}}, bag, "raw_iron")
        self.assertEqual((action.name, action.evidence, action.item), ("dig", coal, "coal"))
        self.assertEqual(scans, [{"coal_ore", "deepslate_coal_ore", "iron_ore", "deepslate_iron_ore"}])

    async def test_with_raw_iron_returns_to_an_existing_furnace_to_check_fuel(self):
        strategy = Strategy(None, Probe(None))
        snap = SimpleNamespace(pos=(0.5, 64, 0.5))
        furnace = (8, 64, 0)
        movement = Action("move_to", {}, "走近熔炉", "move", evidence=(2, 64, 0))
        with patch.object(strategy, "station", return_value=furnace), patch.object(
            strategy, "move_toward", return_value=movement,
        ) as move_toward:
            action = await strategy.smelt(snap, {}, Counter(raw_iron=1), "iron_ingot", 1, ())
        self.assertIs(action, movement)
        move_toward.assert_awaited_once_with(snap, furnace, "走近熔炉")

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

    async def test_bare_diamond_miner_can_restore_wooden_pick_and_seek_planks_downstairs(self):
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
        self.assertEqual(action.args, {"item": "cobblestone", "slot": "off-hand"})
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
        observer.publish({"pos": [0.5, 65, 0.5], "on_ground": True, "is_day": True, "dimension": "overworld"})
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

    async def test_crafts_local_workbench_instead_of_climbing_out_of_mine(self):
        async def observe(name, args):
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

    async def test_takes_finished_charcoal_before_smelting_iron(self):
        furnace = (1, 64, 0)

        async def observe(name, args):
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
            args = SimpleNamespace(command="mine-iron", state_dir=state_dir, run_id=None, mode="rules",
                                   duration=22, lan_port=51234, lan_host="127.0.0.1", lan_bot_name="HarnessBot",
                                   lan_auth="offline", env_file=None, goal_item="raw_iron", goal_advancement=None,
                                   conditional=(), boundary=(), start_at=None, practice=True)
            with (patch("mc_harness.__main__.game_connection", connect),
                  patch("mc_harness.__main__.Observer", side_effect=lambda api: Observer(api, interval=0.025)),
                  redirect_stdout(captured)):
                self.assertEqual(await run_recorded_test(args), "目标完成")
            trace = next((state_dir / "test-logs").glob("*.jsonl"))
            rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[0]["类型"], "测试开始")
            self.assertEqual(rows[-1]["数据"]["原因"], "目标完成")
            self.assertIn("[动作结果]", captured.getvalue())

    async def test_official_diamond_command_keeps_running_until_diamond_enters_inventory(self):
        world = DemoWorld()
        ore = (1, 64, 0)
        world.blocks[ore] = "diamond_ore"
        world.bag["iron_pickaxe"] = 1
        world.held = "iron_pickaxe"
        failed_inventory_read = False

        async def respond(request):
            nonlocal failed_inventory_read
            if request.url.path.endswith("/inventory") and not failed_inventory_read:
                failed_inventory_read = True
                raise httpx.ReadTimeout("模拟临时读取超时", request=request)
            result = await world(request)
            if request.url.path.endswith("/dig") and tuple(json.loads(request.content)["pos"]) == ore:
                self.assertFalse(json.loads(request.content)["collect"])
                world.bag["diamond_ore"] -= 1
                world.bag["diamond"] += 1
                return world.ok(dug="diamond_ore", gained={"diamond": 1})
            return result

        @asynccontextmanager
        async def connect(args, settings):
            self.assertIsNone(args.lan_port)
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(respond)) as api:
                yield api

        settings = {"MC_AGENT_API_URL": "http://demo/api/v1", "MC_AGENT_USERNAME": "demo", "MC_AGENT_PASSWORD": "demo"}
        with tempfile.TemporaryDirectory() as directory:
            args = options(["--state-dir", directory, "mine-diamond", "--mode", "rules"])
            self.assertTrue(math.isinf(args.duration))
            with (patch("mc_harness.__main__.load_settings", return_value=settings),
                  patch("mc_harness.__main__.game_connection", connect),
                  patch("mc_harness.__main__.Observer", side_effect=lambda api: Observer(api, interval=0.025)),
                  redirect_stdout(io.StringIO())):
                self.assertEqual(await asyncio.wait_for(main(args), 8), 0)
            trace = next((Path(directory) / "test-logs").glob("mine-diamond-*.jsonl"))
            rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
            self.assertIsNone(rows[0]["数据"]["时限秒数"])
            self.assertIn("接口异常", [row["类型"] for row in rows])
            self.assertEqual([row["数据"] for row in rows if row["类型"] == "目标入包"],
                             [{"物品": "diamond", "数量": 1}])
            self.assertEqual(rows[-1]["数据"]["原因"], "目标完成")
            self.assertEqual(world.bag["diamond"], 1)

    async def test_diamond_boots_command_collects_four_diamonds_and_logs_the_craft_live(self):
        world = DemoWorld()
        diamonds = {(1, 64, 1), (1, 65, 1), (2, 64, -1), (2, 65, -1)}
        world.blocks.update({point: "diamond_ore" for point in diamonds})
        world.blocks[(0, 64, 1)] = "coal_ore"
        world.blocks.update({(x, y, z): "stone" for x, z in ((-2, -1), (-2, 2), (-3, -2))
                             for y in (64, 65, 66)})
        captured = io.StringIO()

        async def respond(request):
            name = request.url.path.rsplit("/", 1)[-1]
            if name not in {"dig", "craft"}:
                return await world(request)
            args = json.loads(request.content)
            if name == "craft" and args["item"] == "diamond_boots":
                self.assertEqual(world.bag["diamond"], 4)
                self.assertIn("制作钻石靴 (craft)", captured.getvalue())
            if name == "dig" and tuple(args["pos"]) in diamonds:
                self.assertEqual(world.held, "iron_pickaxe")
            response = await world(request)
            if name == "dig":
                mined = response.json().get("result", {}).get("dug")
                drop = {"diamond_ore": "diamond", "coal_ore": "coal"}.get(mined)
                if drop:
                    world.bag[mined] -= 1
                    world.bag[drop] += 1
                    return world.ok(dug=mined, gained={drop: 1})
            return response

        @asynccontextmanager
        async def connect(args, settings):
            async with GameClient("http://demo/api/v1", "demo", "demo", transport=httpx.MockTransport(respond)) as api:
                yield api

        settings = {"MC_AGENT_API_URL": "http://demo/api/v1", "MC_AGENT_USERNAME": "demo", "MC_AGENT_PASSWORD": "demo"}
        with tempfile.TemporaryDirectory() as directory:
            args = options(["--state-dir", directory, "mine-diamond-boots", "--mode", "rules"])
            with (patch("mc_harness.__main__.load_settings", return_value=settings),
                  patch("mc_harness.__main__.game_connection", connect),
                  patch("mc_harness.__main__.Observer", side_effect=lambda api: Observer(api, interval=0.025)),
                  redirect_stdout(captured)):
                self.assertEqual(await asyncio.wait_for(main(args), 25), 0, captured.getvalue())
            trace = next((Path(directory) / "test-logs").glob("mine-diamond-boots-*.jsonl"))
            rows = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
            self.assertIsNone(rows[0]["数据"]["时限秒数"])
            self.assertNotIn("空背包开局", [row["类型"] for row in rows])
            self.assertEqual([row["数据"]["数量"] for row in rows if row["类型"] == "合成材料进度"], list(range(5)))
            self.assertEqual([row["数据"] for row in rows if row["类型"] == "目标入包"],
                             [{"物品": "diamond_boots", "数量": 1}])
            self.assertEqual(rows[-1]["数据"]["原因"], "目标完成")
            self.assertEqual(world.bag["diamond_boots"], 1)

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
        world = DemoWorld()
        result = await run_demo(lost_reply=True, world=world)
        self.assertEqual(result["结果"], "目标完成")
        self.assertEqual(result["铁镐"], 1)
        self.assertEqual(result["工作台合成次数"], 1)
        self.assertEqual(result["报告"]["草案原始分"], 20)
        window_calls = [name for name, _ in world.calls if name.startswith("window/")]
        self.assertEqual(window_calls[0], "window/view")
        self.assertEqual(window_calls.count("window/view"), 1)
        self.assertGreaterEqual(window_calls.count("window/act"), 3)

    async def test_checkpoint_preserves_match_deadline_and_scores(self):
        with tempfile.TemporaryDirectory() as directory:
            journal = Journal(Path(directory) / "test.sqlite3", "场次")
            await journal.initialize()
            start = time.time()
            original_window = await journal.open_run(start, 28800, {"角色": "测试"})
            self.assertEqual(await journal.open_run(start + 60, 28800, {"角色": "测试"}), original_window)
            await journal.score([("progress", start, 5), ("progress", start + 1, 5)])
            self.assertEqual((await journal.report())["草案原始分"], 5)

    async def test_diamond_excavation_reserves_highest_pick_until_a_safe_diamond_face(self):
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
                with patch.object(strategy, "need", return_value=ordinary):
                    result = await strategy.candidates(snap, {"items": [highest, stone]}, set(), {}, goal="diamond")
                self.assertEqual(result[0].action.args, {"item": name, "slot": "off-hand"})
                inventory = {"items": [stone], "held": stone, "offhand": highest}
                action = await strategy.gather(snap, inventory, Counter(stone_pickaxe=1), "diamond")
                self.assertEqual(action.args, {"item": "stone_pickaxe", "slot": "off-hand"})
                restored = {"items": [highest], "held": highest, "offhand": stone}
                mining = await strategy.gather(snap, restored, Counter({name: 1}), "diamond")
                with patch.object(strategy, "need", return_value=mining):
                    result = await strategy.candidates(snap, restored, set(), {}, goal="diamond")
                self.assertEqual((result[0].action.name, result[0].action.evidence), ("dig", ore))

    async def test_mining_keeps_highest_pick_offhand_when_another_can_harvest(self):
        strategy = Strategy(None, Probe(None))
        netherite = {"name": "netherite_pickaxe", "count": 1}
        diamond = {"name": "diamond_pickaxe", "count": 1}
        stone = {"name": "stone_pickaxe", "count": 1}
        ore = Action("dig", {}, "采钻石", "dig", block="diamond_ore")
        bag = Counter(netherite_pickaxe=1, diamond_pickaxe=1, stone_pickaxe=1)
        inventory = {"items": [diamond, stone, netherite], "held": diamond}
        action = strategy.keep_highest_pick_in_offhand(ore, inventory, bag)
        self.assertEqual(action.args, {"item": "netherite_pickaxe", "slot": "off-hand"})
        bag["netherite_pickaxe"] = 0
        self.assertIs(strategy.keep_highest_pick_in_offhand(ore, {"offhand": netherite}, bag), ore)
        bag["netherite_pickaxe"] = 1
        action = strategy.keep_highest_pick_in_offhand(ore, {"offhand": {"name": "cobblestone"}}, bag)
        self.assertEqual(action.args, {"item": "netherite_pickaxe", "slot": "off-hand"})
        self.assertIs(strategy.keep_highest_pick_in_offhand(ore, {"offhand": {"name": "shield"}}, bag), ore)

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

    async def test_worn_stone_pick_keeps_iron_stored_without_alternating(self):
        stone = {"name": "stone_pickaxe", "count": 1, "durability_used": 108}
        spare = {"name": "stone_pickaxe", "count": 1}
        iron = {"name": "iron_pickaxe", "count": 1, "durability_used": 25}
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), status={})
        strategy = Strategy(None, Probe(None))
        ordinary = Action("dig", {}, "开凿石层", "dig", block="stone")
        with patch.object(strategy, "need", return_value=ordinary):
            before = {"items": [stone, spare], "held": stone, "offhand": iron}
            candidates = await strategy.candidates(snap, before, set(), {}, goal="diamond_boots")
            self.assertEqual(candidates[0].action, ordinary)

            after = {"items": [iron, spare], "held": iron, "offhand": stone}
            candidates = await strategy.candidates(snap, after, set(), {}, goal="diamond_boots")
            self.assertEqual(candidates[0].action.args, {"item": "iron_pickaxe", "slot": "off-hand"})
            candidates = await strategy.candidates(snap, before, set(), {}, goal="diamond_boots")
            self.assertEqual(candidates[0].action, ordinary)

    async def test_diamond_search_picks_up_iron_along_the_way_without_chasing_it(self):
        ore = (1, -5, 0)
        diamond = (0, -5, 3)
        api = SimpleNamespace(session=1)
        snap = SimpleNamespace(scope=(1, "mock", "overworld", None), pos=(0.5, -5, 0.5),
                               status={"on_ground": True})
        probe = Probe(api, cube_batch=4)
        probe.enter(snap)
        strategy = Strategy(api, probe, allow_pickup=False, enclosed_mining=True)
        inventory = {"held": {"name": "iron_pickaxe"}}
        bag = Counter(iron_pickaxe=1, coal=2)
        with patch.object(probe, "ore_candidates", return_value=[]) as targets, patch.object(
            strategy, "safe_ore_face", return_value=True,
        ), patch.object(strategy, "tunnel", return_value=None) as tunnel:
            probe.cube_ores[ore] = "deepslate_iron_ore"
            action = await strategy.gather(snap, inventory, bag, "diamond")
            self.assertEqual((action.name, action.item, action.evidence), ("dig", "raw_iron", ore))
            targets.return_value = [("deepslate_diamond_ore", diamond)]
            action = await strategy.gather(snap, inventory, bag, "diamond")
            self.assertEqual((action.name, action.item), ("dig", "diamond"))
            targets.return_value = []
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
