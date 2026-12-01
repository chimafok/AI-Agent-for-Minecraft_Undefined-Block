import asyncio
import math
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from mc_harness.actions import Action
from mc_harness.achievement_branches import enchant, optional
from mc_harness.achievement_end import gateway, locate_eyes, stronghold
from mc_harness.achievement_portals import build_portal, dismantle, liquids, portal_layout
from mc_harness.achievement_route import AchievementRoute
from mc_harness.achievement_rules import BREED_ANIMAL, DIAMOND_ARMOR, ENCHANT, ENTER_END, LAVA_BUCKET, STRONGHOLD
from mc_harness.journal import Journal
from mc_harness.probe import Boundary, Probe
from mc_harness.runtime import Runtime
from mc_harness.strategy import RECIPES, Strategy
from mc_harness.world import Observer


class RouteWorld:
    session = 1
    token = "local-test"

    def __init__(self):
        self.blocks = {}
        self.calls = []
        self.progress = []
        self.actions = []
        self.inventory = {"items": [], "armor": {}}

    def set(self, point, name, **properties):
        self.blocks[point] = {"name": name, "properties": properties}

    async def observe(self, name, args=None):
        self.calls.append((name, args))
        if name == "status":
            return {"ready": True, "alive": True, "on_ground": True, "health": 20, "food": 20,
                    "pos": [0.5, 64, .5], "dimension": "overworld", "server": "server", "xp_level": 4}
        if name == "inventory":
            return self.inventory
        if name == "events":
            return {"events": [], "last_seq": 0}
        if name == "get_block":
            point = tuple(args["pos"])
            return self.blocks.get(point, {"name": "stone" if point[1] == 63 else "air"})
        if name == "find_blocks":
            return {"blocks": [dict(block, pos=list(point)) for point, block in self.blocks.items()
                               if block["name"] in args["types"]
                               and all(str(block["properties"].get(k)) == str(v)
                                       for k, v in args.get("properties", {}).items())
                               ][:args["limit"]]}
        if name == "get_entities":
            return {"entities": []}
        if name == "advancements":
            return {"ready": True, "advancements": self.progress}
        raise AssertionError((name, args))

    async def act(self, name, args):
        self.actions.append((name, args))
        if name == "window/act":
            self.progress.append({"id": ENCHANT, "status": "completed", "completed_at": time.time()})
            return {"done": [{"op": "select", "results": [{"enchantments": ["sharpness"]}]}]}
        raise AssertionError((name, args))

    async def stop(self):
        return {"released": True}

    async def connect(self):
        return {}

    async def logout(self):
        self.token = None


class AchievementRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.world = RouteWorld()
        self.probe = Probe(self.world)
        self.strategy = Strategy(self.world, self.probe)
        self.strategy.work_block_reachable = AsyncMock(return_value=True)
        self.strategy.pickup = AsyncMock(return_value=None)
        self.strategy.move_toward = AsyncMock(return_value=None)
        self.strategy.need = AsyncMock(
            side_effect=lambda snap, inv, bag, item, quantity: Action("craft", {"item": item, "count": quantity},
                                                                     item, "gain", item))
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.journal = Journal(Path(folder.name) / "run.sqlite3", "route")
        await self.journal.initialize()
        await self.journal.open_run(time.time(), 28800, {})
        self.route = AchievementRoute(self.strategy, self.journal)
        await self.route.load()

    def snapshot(self, dimension="overworld", pos=(0.5, 64, 0.5), session=1, **status):
        snap = SimpleNamespace(scope=(session, "server", dimension, 0), pos=pos,
                               status={"on_ground": True, "health": 20, **status}, hostiles=())
        self.probe.enter(snap)
        self.route.enter(snap)
        return snap

    async def test_optional_mob_achievements_do_not_plan_separate_attacks(self):
        snap = self.snapshot()
        bag = Counter(bow=1, arrow=1, stone_sword=1)
        scores = {f"minecraft:adventure/{name}": 5 for name in ("shoot_arrow", "kill_a_mob")}
        self.route.entities = AsyncMock(return_value=[({"id": 7, "name": "zombie"}, (8.5, 64, 0.5))])

        self.assertEqual(await optional(self.route, snap, {}, bag, set(), scores, 100), [])
        self.assertIsNone(self.route.mob)
        self.route.entities.assert_not_awaited()

    async def test_food_reserves_carrots_for_an_available_breeding_achievement(self):
        snap = self.snapshot(food=16)
        scores = {BREED_ANIMAL: 5}
        reserved = self.route.food_reserves(snap, set(), scores, 60)
        self.assertEqual(reserved, {"carrot": 2})
        self.assertEqual(self.route.food_reserves(snap, {BREED_ANIMAL}, scores, 60), {})
        self.assertEqual(self.route.food_reserves(snap, set(), scores, 20), {})
        self.assertEqual(self.route.food_reserves(snap, set(), {}, 60), {})
        self.strategy.food_reserves = reserved
        self.assertIsNone(await self.strategy.supplies(snap, {}, Counter(carrot=2)))
        self.assertEqual((await self.strategy.supplies(snap, {}, Counter(carrot=3))).item, "carrot")

        snap.status["health"] = 12
        self.assertEqual((await self.strategy.supplies(snap, {}, Counter(carrot=2, salmon=1))).item, "salmon")
        self.assertEqual((await self.strategy.supplies(snap, {}, Counter(carrot=2))).item, "carrot")

    async def test_equipment_order_and_reserves(self):
        snap = self.snapshot()
        bag = Counter(iron_ingot=13, diamond=31, wooden_pickaxe=1, cobblestone=20, stick=10,
                      oak_planks=10, crafting_table=1)
        inventory = {"armor": {}}
        crafted = []
        equipped = []
        while action := await self.route.equipment(snap, inventory, bag):
            item = action.item
            if action.name == "craft":
                crafted.append(item)
                for material, count in RECIPES[item][1].items():
                    if material in {"iron_ingot", "diamond"}:
                        bag[material] -= count
                bag[item] += 1
            elif action.verify == "offhand":
                inventory["offhand"] = {"name": item}
                bag[item] -= 1
            else:
                equipped.append(item)
                slot = "chest" if action.args["slot"] == "torso" else action.args["slot"]
                inventory["armor"][slot] = {"name": item}
                bag[item] -= 1
            self.assertLessEqual(len(crafted) + len(equipped), 17)
        self.assertEqual(crafted, [
            "stone_pickaxe", "furnace", "iron_pickaxe", "shield", "iron_boots", "bucket",
            "diamond_pickaxe", "diamond_sword", "diamond_helmet", "diamond_chestplate",
            "diamond_leggings", "diamond_boots",
        ])
        self.assertEqual(equipped, ["iron_boots", *(item for _, _, item in DIAMOND_ARMOR)])
        self.assertEqual((bag["iron_ingot"], bag["diamond"], self.route.state["stage"]), (2, 2, 6))

    async def test_iron_reserve_gate(self):
        snap = self.snapshot()
        bag = Counter(iron_pickaxe=1, stone_pickaxe=1, furnace=1, bucket=1, iron_ingot=1)
        inventory = {"offhand": {"name": "shield"}, "armor": {"feet": {"name": "iron_boots"}}}
        action = await self.route.equipment(snap, inventory, bag)
        self.assertEqual((action.item, action.args["count"], self.route.state["stage"]), ("iron_ingot", 2, 2))

    async def test_equipment_retreat_does_not_return_to_the_blocked_stand(self):
        safe, turn, dead_end = (0, 64, 0), (1, 64, 0), (2, 64, 0)
        snap = self.snapshot(pos=(2.5, 64, .5))
        self.route.state["stage"] = 4
        self.route.equipment = AsyncMock(return_value=None)
        self.strategy.passage_rooms.update((safe, turn, dead_end))
        self.strategy.mine_exit.links.update({safe: {turn}, turn: {safe, dead_end}, dead_end: {turn}})
        self.probe.walked.extend((safe, turn, dead_end))
        first = await self.route.early(snap, {}, Counter(), set(), {}, 600)
        self.assertEqual(first[0][1].evidence, turn)
        self.assertTrue(self.probe.deferred("blocked_mining_pocket", dead_end))

        snap = self.snapshot(pos=(1.5, 64, .5))
        self.probe.walked.append(turn)
        second = await self.route.early(snap, {}, Counter(), set(), {}, 600)
        self.assertEqual(second[0][1].evidence, safe)
        self.assertTrue(self.probe.deferred("blocked_mining_pocket", turn))

    async def test_lava_bucket_round_trip_from_nearby_source(self):
        snap = self.snapshot()
        source = (2, 64, 0)
        self.world.set(source, "lava", level="0")
        action = await liquids(self.route, snap, {}, Counter(bucket=1), set(), opportunistic=True)
        self.assertEqual((action.item, action.evidence), ("lava_bucket", source))
        self.assertTrue(await self.route.precheck(action, snap))
        self.world.set(source, "air")
        self.probe.invalidate(source)
        action = await liquids(self.route, snap, {}, Counter(lava_bucket=1), {LAVA_BUCKET}, opportunistic=True)
        self.assertEqual((action.item, action.args["item"], action.evidence), ("bucket", "lava_bucket", source))

    async def test_stage_six_searches_from_the_recorded_mine_exit_if_liquids_are_unreachable(self):
        snap = self.snapshot(pos=(2.5, 64, .5))
        self.route.state["stage"] = 6
        self.strategy.mine_exit.entrance = (0, 64, 0)
        self.strategy.passage_rooms.add((2, 64, 0))
        backtrack = Action("move_to", {"x": 1.5, "y": 64, "z": .5}, "返回矿口", "move", evidence=(1, 64, 0))
        self.strategy.return_to_mine_entrance = AsyncMock(return_value=backtrack)
        inventory = {"armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
        bag = Counter(diamond_pickaxe=1, diamond_sword=1, bucket=1, diamond=2)
        choices = await self.route.candidates(snap, inventory, bag, set(), {}, 600)
        self.assertEqual(choices[0][1], backtrack)
        self.strategy.return_to_mine_entrance.assert_awaited_once_with(snap, bag)

    async def test_return_repairs_a_missing_floor_before_crossing_the_recorded_link(self):
        from mc_harness.mine_exit import MINE_EXIT_FLOOR_REPAIR
        from mc_harness.strategy import move

        entrance, first, home = (0, 64, 0), (1, 64, 0), (2, 64, 0)
        broken = (1, 63, 0)
        snap = self.snapshot(pos=(2.5, 64, .5))
        mine = self.strategy.mine_exit
        mine.record(move(first, "进入矿道", purpose="mine_descent"), entrance, entrance=entrance)
        mine.record(move(home, "继续矿道", purpose="passage_entry"), first)
        self.strategy.passage_rooms.update((entrance, first, home))
        self.strategy.passage_links.update(mine.links)
        self.world.set(broken, "air")
        bag = Counter(cobbled_deepslate=2)

        self.assertIsNone(await self.strategy.return_to_mine_entrance(snap))
        repair = await self.strategy.return_to_mine_entrance(snap, bag)
        self.assertEqual((repair.name, repair.purpose, repair.evidence), ("place", MINE_EXIT_FLOOR_REPAIR, broken))
        self.world.set(broken, "cobbled_deepslate")
        self.probe.invalidate(broken)
        crossing = await self.strategy.return_to_mine_entrance(snap, bag)
        self.assertEqual((crossing.name, crossing.evidence), ("move_to", first))

    async def test_surface_scout_recovers_a_route_after_falling_below_it(self):
        snap = self.snapshot(pos=(.5, 64, .5))
        entrance, higher = (0, 73, 1), (0, 72, 0)
        self.strategy.mine_exit.entrance = entrance
        self.strategy.mine_exit.links.update({entrance: {higher}, higher: {entrance}})
        self.world.set((0, 71, 0), "stone")
        self.strategy.return_to_mine_entrance = AsyncMock(return_value=None)
        climb = Action("move_to", {}, "重新接回矿道", "move", evidence=(0, 65, 1))
        self.strategy.climb_surface = AsyncMock(return_value=climb)
        bag = Counter(cobblestone=8)

        self.assertEqual(await self.route.scout(snap, surface=True, inventory={}, bag=bag), climb)
        self.strategy.climb_surface.assert_awaited_once_with(snap, {}, bag, higher, stand_goal=True)

    async def test_path_recovery_does_not_stop_when_a_higher_stand_is_in_hand_reach(self):
        snap = self.snapshot()
        higher = (0, 66, 2)
        bag = Counter(cobblestone=8)
        self.assertIsNone(await self.strategy.climb_surface(snap, {}, bag, higher))
        self.assertIsNotNone(await self.strategy.climb_surface(snap, {}, bag, higher, stand_goal=True))

    async def test_obsidian_conversion_collects_water_then_mines_toward_twelve(self):
        snap = self.snapshot()
        source = (2, 64, 2)
        self.world.set(source, "lava", level=0)
        bag = Counter(water_bucket=1, diamond_pickaxe=1, obsidian=11)
        action = await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False)
        self.assertEqual((action.name, action.args["item"]), ("interact", "water_bucket"))
        self.assertTrue(await self.route.precheck(action, snap))
        basin = action.evidence
        self.world.set(basin, "water", level=0)
        self.world.set(source, "obsidian")
        self.route.state["water_poured_at"] = time.time() - 3
        self.probe.invalidate()
        bag["water_bucket"] = 0
        bag["bucket"] = 1
        action = await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False)
        self.assertEqual((action.args["item"], action.evidence), ("bucket", basin))
        self.world.set(basin, "air")
        self.probe.invalidate()
        bag["water_bucket"] = 1
        bag["bucket"] = 0
        action = await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False)
        self.assertEqual((action.name, action.item, action.evidence), ("dig", "obsidian", source))
        bag["obsidian"] = 12
        self.assertIsNone(await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False))

    async def test_portal_frame_and_checkpointed_dimension_transitions(self):
        snap = self.snapshot()
        bag = Counter(obsidian=12, cobblestone=4, flint_and_steel=1, diamond_pickaxe=1)
        self.route.state["stage"] = 7
        for _ in range(14):
            action = await build_portal(self.route, snap, {}, bag)
            self.assertEqual(action.name, "place")
            self.assertTrue(await self.route.precheck(action, snap))
            self.world.set(action.evidence, action.item)
            self.probe.invalidate(action.evidence)
            bag[action.item] -= 1
        action = await build_portal(self.route, snap, {}, bag)
        self.assertEqual((action.name, action.args["item"]), ("interact", "flint_and_steel"))
        site = self.route.state["portal_sites"]["overworld"]
        _, inside, _ = portal_layout(tuple(site["base"]), site["axis"])
        for point in inside:
            self.world.set(point, "nether_portal", axis=site["axis"])
            self.probe.invalidate(point)
        await build_portal(self.route, snap, {}, bag)
        self.assertTrue(self.route.state["portals"]["overworld"]["valid"])
        self.route.state["crossing"] = {"from": "overworld", "to": "nether", "kind": "first_enter"}
        await self.route.save()
        resumed = AchievementRoute(self.strategy, self.journal)
        await resumed.load()
        await resumed.refresh(self.snapshot("nether", (4.5, 70, 9.5), session=2))
        self.assertEqual(resumed.state["portals"]["nether"]["pos"], [4, 70, 9])
        resumed.state["crossing"] = {"from": "nether", "to": "overworld", "kind": "first_return"}
        await resumed.refresh(self.snapshot("overworld", (8.5, 64, 14.5), session=2))
        self.assertEqual(resumed.state["stage"], 8)
        self.assertEqual((await self.journal.achievement_checkpoint())["portals"]["overworld"]["pos"], [8, 64, 14])

    async def test_old_nether_portal_invalid_after_verified_salvage(self):
        snap = self.snapshot("nether")
        self.route.state["portals"]["nether"] = {"pos": [2, 65, 0], "valid": True}
        frame, _, _ = portal_layout((2, 64, 0), "z")
        self.route.state["salvage"] = [list(point) for point in frame]
        for point in frame:
            self.world.set(point, "air")
        await dismantle(self.route, snap, {}, Counter(obsidian=10))
        self.assertTrue(self.route.state["salvaged"])
        self.assertFalse(self.route.state["portals"]["nether"]["valid"])
        await self.route.save()
        self.assertFalse((await self.journal.achievement_checkpoint())["portals"]["nether"]["valid"])

    async def test_stronghold_scans_at_fourteen_and_reserves_fill_eyes(self):
        snap = self.snapshot()
        self.route.state["stage"] = 10
        scores = {STRONGHOLD: 60, ENTER_END: 60}
        bag = Counter(ender_eye=13)
        self.assertIsNone(await stronghold(self.route, snap, {}, bag, set(), scores))
        self.assertFalse(any(name == "find_blocks" for name, _ in self.world.calls))
        bag["ender_eye"] = 14
        action = await stronghold(self.route, snap, {}, bag, set(), scores)
        self.assertEqual(action.verify, "route_eye")
        self.assertEqual(self.world.calls[-1][1], {"types": ["end_portal_frame"], "radius": 128, "limit": 12})
        await self.route.before_dispatch(action, snap)
        self.route.note_receipt(action, {"thrown": True, "projectile": "eye_of_ender", "bearing_deg": 0}, snap)
        next_snap = self.snapshot(pos=(30.5, 64, 50.5))
        bag["ender_eye"] = 13
        action = await stronghold(self.route, next_snap, {}, bag, set(), scores)
        self.assertEqual(action.verify, "route_eye")
        await self.route.before_dispatch(action, next_snap)
        bag["ender_eye"] = 12
        self.route.scout = AsyncMock(return_value=None)
        self.assertIsNone(await stronghold(self.route, next_snap, {}, bag, set(), scores))
        self.assertEqual(len(self.route.state["eyes"]), 2)
        self.assertEqual(locate_eyes({"origin": [0, 64, 0], "bearing": 0},
                                    {"origin": [20, 64, 60], "bearing": 90}), (0, 60))

    async def test_end_portal_fills_only_empty_frames_and_checkpoints_arrival(self):
        snap = self.snapshot()
        self.route.state.update(stage=10, eyes_ready=True)
        for dx in range(-2, 3):
            for dz in range(-2, 3):
                if sorted((abs(dx), abs(dz))) in ([0, 2], [1, 2]):
                    self.world.set((dx, 64, dz), "end_portal_frame", eye=(dx, dz) != (0, 2))
        action = await stronghold(self.route, snap, {}, Counter(ender_eye=12), {STRONGHOLD},
                                  {STRONGHOLD: 60, ENTER_END: 60})
        self.assertEqual((action.verify, action.evidence, self.route.state["end_empty_frames"]),
                         ("route_fill_eye", (0, 64, 2), 1))
        self.assertTrue(await self.route.precheck(action, snap))
        self.route.state["crossing"] = {"from": "overworld", "to": "end", "kind": "end_enter"}
        await self.route.refresh(self.snapshot("end", (100.5, 49, 0.5)))
        self.assertEqual((self.route.state["stage"], self.route.state["end_landing"]), (12, [100.5, 49, .5]))

    async def test_gateway_arrival_and_return_have_distinct_checkpoints(self):
        snap = self.snapshot("end")
        self.world.set((2, 65, 0), "end_gateway")
        action = await gateway(self.route, snap, Counter(ender_pearl=2))
        self.assertEqual(action.args["target"]["pos"], [2.5, 65.5, .5])
        outer = self.snapshot("end", (1000.5, 64, 50.5))
        self.world.blocks.clear()
        self.world.set((1002, 65, 50), "end_gateway")
        self.probe.invalidate()
        await self.route.refresh(outer)
        self.assertEqual(self.route.state["end_return"], [1002, 65, 50])
        await gateway(self.route, outer, Counter(ender_pearl=1), returning=True)
        await self.route.refresh(snap)
        self.assertTrue(self.route.state["end_returned_main"])

    async def test_enchant_is_atomic_and_not_selected_when_time_is_short(self):
        snap = self.snapshot(xp_level=4)
        self.world.set((2, 64, 0), "enchanting_table")
        bag = Counter(diamond_sword=1, lapis_lazuli=1)
        inventory = {"items": [{"name": "diamond_sword", "count": 1}]}
        action = await enchant(self.route, snap, inventory, bag)
        self.assertEqual([row["op"] for row in action.args["ops"]], ["put", "put", "select", "take"])
        self.assertEqual(await optional(self.route, snap, inventory, bag, set(), {ENCHANT: 30}, 30), [])
        self.assertEqual(await optional(self.route, snap, inventory, bag, {ENCHANT}, {ENCHANT: 30}, 600), [])
        self.assertEqual((await optional(self.route, snap, inventory, bag, set(), {ENCHANT: 30}, 600))[0][0], ENCHANT)

    async def test_scoring_uses_server_completion_in_window_and_deduplicates(self):
        observer = Observer(self.world)
        observer.publish({"pos": [0.5, 64, .5], "ready": True, "alive": True,
                          "dimension": "overworld", "server": "server"})
        runtime = Runtime(self.world, observer, Probe(self.world, {"overworld": Boundary(0, 0, 128)}),
                          self.journal, competition_route=True, logger=None)
        now = time.time()
        self.world.progress = [
            {"id": ENCHANT, "status": "in_progress", "completed_at": now},
            {"id": STRONGHOLD, "status": "completed", "completed_at": now},
            {"id": LAVA_BUCKET, "status": "completed", "completed_at": now},
        ]
        for _ in range(2):
            runtime.last_progress = -math.inf
            await runtime.sync_progress(observer.latest, now - 1, now + 20)
        snapshot = await self.journal.report()
        self.assertEqual(snapshot["草案原始分"], 15)
        self.assertEqual(runtime.completed, {LAVA_BUCKET, STRONGHOLD})

    async def test_runtime_reads_and_executes_resumed_route(self):
        self.snapshot()
        self.route.state["stage"] = 13
        await self.route.save()
        self.world.set((2, 64, 0), "enchanting_table")
        self.world.inventory["items"] = [{"name": "diamond_sword", "count": 1}, {"name": "lapis_lazuli", "count": 1}]
        runtime = Runtime(self.world, Observer(self.world, interval=.025), Probe(self.world), self.journal,
                          competition_route=True, logger=None)
        task = asyncio.create_task(runtime.run(time.time() - 1, time.time() + 200))
        try:
            async with asyncio.timeout(5):
                while not (await self.journal.report())["草案原始分"]:
                    if task.done():
                        self.fail(f"Runtime exited early: {task.result()}")
                    await asyncio.sleep(.025)
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.assertEqual([name for name, _ in self.world.actions], ["window/act"])
        self.assertEqual((await self.journal.report())["草案原始分"], 30)
