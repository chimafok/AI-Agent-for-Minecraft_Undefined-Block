import asyncio
import math
import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from mc_harness.actions import Action
from mc_harness.achievement_branches import enchant, fish, lodestone, optional, sleep
from mc_harness.achievement_chests import remaining_supplies, supplies_to_take, visit_chest
from mc_harness.achievement_end import gateway, locate_eyes, stronghold
from mc_harness.achievement_nether import (
    BASTION_BLOCKS, FORTRESS_MARKERS, TEMPLATE, advance_structure_passage, can_return, finish_upgrades, structure_hits,
)
from mc_harness.achievement_portals import (
    build_portal, collect_water, dismantle, first_round_trip, gravel, liquids, mine_obsidian, place, portal_layout,
    portal_travel,
)
from mc_harness.achievement_route import AchievementRoute, overworld_attempt
from mc_harness.achievement_rules import (
    ANCIENT, BASTION, BREED_ANIMAL, BUCKET_FISH, DIAMOND_ARMOR, ENCHANT, ENTER_END, FORTRESS,
    IRON_ARMOR, LAVA_BUCKET, LODESTONE,
    NETHERITE_ARMOR, PLANT, SLEEP, STRONGHOLD,
    UPGRADE_TOOLS,
)
from mc_harness.execution import Executor
from mc_harness.api import GameError
from mc_harness.inventory import stock
from mc_harness.journal import Journal
from mc_harness.navigation import Terrain
from mc_harness.probe import Boundary, Probe
from mc_harness.runtime import Runtime
from mc_harness.strategy import RECIPES, MiningPassage, Strategy, interaction_stands, move
from mc_harness.surface_search import find_surface_block, surface_dig
from mc_harness.world import Observer, cell, stand_position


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
        snap = SimpleNamespace(scope=(session, "server", dimension, 0), pos=pos, revision=1,
                               status={"on_ground": True, "health": 20, **status}, hostiles=())
        self.probe.enter(snap)
        self.route.enter(snap)
        return snap

    async def test_second_nether_waits_for_raw_material_and_template_then_uses_original_portal(self):
        snap = self.snapshot("nether")
        portal = {"pos": [0, 64, 0], "valid": True}
        self.route.state.update(stage=9, portals={"nether": portal})
        self.strategy.gather = AsyncMock(return_value=Action("dig", {}, "远古残骸", "break_block", "ancient_debris"))
        depart = Action("control", {}, "通过传送门", "route_crossing", "overworld")
        with patch("mc_harness.achievement_nether.portal_travel", new_callable=AsyncMock) as travel:
            travel.return_value = depart
            bag = Counter({TEMPLATE: 1, "ancient_debris": 15, "diamond_pickaxe": 1})
            choices = await self.route.nether(snap, {}, bag, {ANCIENT}, {ANCIENT: 60}, 6)
            self.assertEqual(choices[0][1].item, "ancient_debris")
            travel.assert_not_awaited()
            bag["ancient_debris"] = 16
            self.assertTrue(can_return({}, bag, {ANCIENT}))
            self.assertFalse(can_return({}, bag, set()))
            self.assertFalse(can_return({}, bag - Counter({TEMPLATE: 1}), {ANCIENT}))
            choices = await self.route.nether(snap, {}, bag, {ANCIENT}, {ANCIENT: 60}, 6)
            self.assertEqual(choices[0][1], depart)
            travel.assert_awaited_once_with(self.route, snap, "overworld", "nether_return")
            self.assertEqual(self.route.state["portals"]["nether"], portal)

    async def test_nether_food_trip_returns_through_portal_and_resumes_the_same_stage(self):
        portal = (1, 64, 0)
        self.world.set(portal, "nether_portal", axis="x")
        nether = self.snapshot("nether", food=10, health=9)
        work = {"structure_target": FORTRESS}
        self.route.state.update(stage=9, nether_work=work,
                                portals={"nether": {"pos": list(portal), "valid": True}})
        self.strategy.hunt = AsyncMock(return_value=None)
        self.strategy.gather = AsyncMock(return_value=None)

        inventory = {"items": [{"name": "bread", "count": 1}]}
        candidate, = await self.strategy.candidates(nether, inventory, set(), {}, achievement_route=self.route)
        self.assertEqual((candidate.action.verify, candidate.action.item), ("food", "bread"))
        self.assertNotIn("crossing", self.route.state)

        candidate, = await self.strategy.candidates(nether, {}, set(), {}, achievement_route=self.route)
        self.assertEqual((candidate.action.verify, candidate.action.item), ("route_crossing", "overworld"))
        self.assertEqual(self.route.state["crossing"]["kind"], "food_return")
        in_portal = self.snapshot("nether", stand_position(portal), food=10, health=9)
        self.assertEqual(await self.strategy.candidates(in_portal, {}, set(), {}, achievement_route=self.route), [])
        self.assertFalse(self.strategy.food_search_failed)
        self.strategy.hunt.assert_not_awaited()

        surface = self.snapshot(food=10, health=9)
        await self.route.refresh(self.snapshot(pos=stand_position(portal), food=10, health=9))
        self.assertTrue(self.route.state["resume_nether_after_food"])
        candidate, = await self.strategy.candidates(surface, {}, set(), {}, achievement_route=self.route)
        self.assertEqual((candidate.action.verify, candidate.action.item), ("route_crossing", "nether"))
        self.strategy.hunt.assert_awaited_once()
        await self.route.refresh(nether)
        self.strategy.enter(nether)
        self.assertNotIn("resume_nether_after_food", self.route.state)
        self.assertNotIn("nether_returned", self.route.state)
        self.assertEqual((self.route.state["stage"], self.route.state["nether_work"]), (9, work))
        self.assertTrue(self.strategy.food_search_failed)

    async def test_nether_structure_search_reaches_y40_and_keeps_its_heading_after_restart(self):
        above = self.snapshot("nether", stand_position((0, 41, 0)))
        self.route.state["stage"] = 9
        bag = Counter(ancient_debris=16)
        done, scores = {ANCIENT}, {ANCIENT: 60}
        self.route.scout = AsyncMock(side_effect=AssertionError("结构勘探必须沿矿道施工"))
        self.strategy.descend = AsyncMock(return_value=move((0, 40, 1), "下行"))
        self.strategy.climb_surface = AsyncMock(return_value=move((0, 40, 0), "上行"))

        choices = await self.route.nether(above, {}, bag, done, scores, 60)
        self.assertEqual(choices[0][1].evidence, (0, 40, 1))
        self.strategy.descend.assert_awaited_once_with(above, {}, bag, item="ancient_debris", passage_only=True)
        below = self.snapshot("nether", stand_position((0, 39, 0)))
        choices = await self.route.nether(below, {}, bag, done, scores, 60)
        self.assertEqual(choices[0][1].evidence, (0, 40, 0))
        self.strategy.climb_surface.assert_awaited_once_with(below, {}, bag, (0, 40, 0), stand_goal=True)

        async def passage(snap, inv, bag, *, step, **options):
            if step.landing[0] > step.origin[0]:
                return None
            return move(step.landing, "继续施工")

        self.strategy.continue_mining_passage = AsyncMock(side_effect=passage)
        choices = await self.route.nether(self.snapshot("nether", stand_position((0, 40, 0))), {}, bag, done, scores, 60)
        self.assertEqual(choices[0][1].evidence, (-1, 40, 0))
        self.assertEqual(self.route.state["nether_work"]["structure_heading"], [-1, 0])
        await self.route.save()

        self.route = AchievementRoute(self.strategy, self.journal)
        await self.route.load()
        self.route.scout = AsyncMock(side_effect=AssertionError("续跑继续施工"))
        self.strategy.continue_mining_passage.reset_mock()
        resumed = self.snapshot("nether", stand_position((-1, 40, 0)))
        choices = await self.route.nether(resumed, {}, bag, done, scores, 60)
        self.assertEqual(choices[0][1].evidence, (-2, 40, 0))
        self.assertEqual(self.strategy.continue_mining_passage.await_count, 1)

        self.strategy.gather = AsyncMock(return_value=Action("dig", {}, "采残骸", "break_block", "ancient_debris"))
        mining = await self.route.nether(resumed, {}, Counter(ancient_debris=15), done, scores, 60)
        self.assertEqual(mining[0][1].name, "dig")

    def nether_gravel_passage(self):
        home, back, blocked = (-107, 40, -11), (-106, 40, -11), (-108, 40, -11)
        corridor = [back, *((-106, 40, z) for z in range(-12, -15, -1)),
                    *((x, 40, -14) for x in range(-107, -112, -1)),
                    *((-111, 40, z) for z in range(-13, -10))]
        for x in range(-115, -103):
            for z in range(-16, -5):
                for y in range(38, 44):
                    self.world.set((x, y, z), "bedrock" if y in (40, 41) else "netherrack")
        for x, y, z in (*corridor, blocked, (-107, 40, -10), (-112, 40, -11)):
            self.world.set((x, y, z), "netherrack")
            self.world.set((x, y + 1, z), "netherrack")
        for x, y, z in (home, back):
            self.world.set((x, y, z), "air")
            self.world.set((x, y + 1, z), "air")
        self.world.set((-108, 39, -11), "gravel")
        self.world.set((-108, 38, -11), "gravel")
        self.strategy.mine_exit.record(move(home, "已走过的矿道"), back, entrance=back)
        return home, blocked, corridor

    async def test_nether_structure_detour_rejoins_centerline_past_gravel(self):
        home, blocked, corridor = self.nether_gravel_passage()
        snap = self.snapshot("nether", stand_position(home))
        self.route.state["stage"] = 9
        work = self.route.state.setdefault("nether_work", {"structure_heading": [-1, 0]})
        bag = Counter(ancient_debris=16, diamond_pickaxe=1, netherrack=2)
        supplies = {(-108, 39, -14), (-110, 39, -14)}
        for point in supplies:
            self.world.set(point, "air")

        self.assertIsNone(await self.strategy.passage_work(snap, MiningPassage(home, blocked)))
        self.assertIsNotNone(await self.strategy.passage_work(snap, MiningPassage(home, (-107, 40, -10))))
        self.assertEqual(await self.route.nether(snap, {}, bag - Counter(netherrack=1), {ANCIENT}, {ANCIENT: 60}, 60), [])
        self.assertNotIn("path", work["structure_detour"])
        choices = await self.route.nether(snap, {}, bag, {ANCIENT}, {ANCIENT: 60}, 60)
        action = choices[0][1]
        self.assertEqual((action.purpose, action.evidence), ("mine_retreat", corridor[0]))
        self.assertEqual(work["structure_detour"]["path"], [list(point) for point in (home, *corridor)])
        await self.route.save()
        self.route = AchievementRoute(self.strategy, self.journal)
        await self.route.load()

        walked, placed = [], set()
        for _ in range(45):
            self.assertIsNotNone(action)
            point = action.evidence
            if action.name == "move_to":
                self.strategy.mine_exit.record(action, home)
                self.strategy.record_passage_action(action, snap.pos)
                home = point
                walked.append(home)
            elif action.name in {"dig", "place"}:
                if action.name == "place":
                    placed.add(point)
                    bag[action.item] -= 1
                self.world.set(point, action.item if action.name == "place" else "air")
                self.probe.invalidate(point)
                self.strategy.record_passage_action(action, snap.pos)
            else:
                self.fail(f"Unexpected passage action: {action.name}")
            snap = self.snapshot("nether", stand_position(home))
            # Reuse the loaded checkpoint via the normal route entry point.
            choices = await self.route.nether(snap, {}, bag, {ANCIENT}, {ANCIENT: 60}, 60)
            action = choices[0][1] if choices else None
            if home == corridor[-1]:
                break

        self.assertEqual(walked, corridor)
        self.assertEqual(placed, supplies)
        self.assertEqual((action.name, action.evidence), ("dig", (-112, 41, -11)))
        self.assertEqual(self.route.state["nether_work"]["structure_heading"], [-1, 0])
        self.assertNotIn("structure_detour", self.route.state["nether_work"])

    async def test_nether_structure_passage_keeps_digging_straight_when_safe(self):
        home, blocked, _ = self.nether_gravel_passage()
        self.world.set((-108, 39, -11), "netherrack")
        work = {"structure_heading": [-1, 0]}
        snap = self.snapshot("nether", stand_position(home))

        action = await advance_structure_passage(self.route, snap, {}, Counter(diamond_pickaxe=1), work)

        self.assertEqual((action.name, action.evidence), ("dig", (blocked[0], 41, blocked[2])))
        self.assertEqual(work, {"structure_heading": [-1, 0]})

    async def test_nether_structure_stays_put_if_no_rejoin_can_continue(self):
        home, _, _ = self.nether_gravel_passage()
        for y in (38, 39):
            self.world.set((-112, y, -11), "gravel")
        snap = self.snapshot("nether", stand_position(home))
        work = {"structure_heading": [-1, 0]}
        bag = Counter(diamond_pickaxe=1)

        for _ in range(2):
            action = await advance_structure_passage(self.route, snap, {}, bag, work)
            self.assertIsNone(action)
            self.assertIn("没有可确认的绕行路线接回原中线", self.strategy.blocked_reason)
            self.assertEqual(work["structure_detour"], {"anchor": list(home)})

    async def test_nether_structure_replans_from_current_stand_after_a_block_changes(self):
        home, _, corridor = self.nether_gravel_passage()
        snap = self.snapshot("nether", stand_position(home))
        work = {"structure_heading": [-1, 0]}
        bag = Counter(diamond_pickaxe=1)
        action = await advance_structure_passage(self.route, snap, {}, bag, work)
        self.assertEqual(action.evidence, corridor[0])
        blocked_head = (-106, 41, -12)
        self.assertEqual(self.probe.cached_block(snap.scope, blocked_head).get("name"), "netherrack")
        self.world.set(blocked_head, "bedrock")
        alternate = [(-106, 40, -10), (-106, 40, -9), (-106, 40, -8),
                     *((x, 40, -8) for x in range(-107, -112, -1)),
                     (-111, 40, -9), (-111, 40, -10)]
        for x, y, z in alternate:
            for height in (y, y + 1):
                point = x, height, z
                self.world.set(point, "netherrack")
                self.probe.invalidate(point)
        arrived = self.snapshot("nether", stand_position(corridor[0]))

        action = await advance_structure_passage(self.route, arrived, {}, bag, work)

        self.assertEqual((action.name, action.evidence), ("dig", (-106, 41, -10)))
        self.assertEqual(work["structure_detour"]["anchor"], list(home))
        self.assertEqual(work["structure_detour"]["path"], [list(point) for point in
                                                           (corridor[0], *alternate, corridor[-1])])

    async def test_nearer_fortress_is_entered_first_when_both_structures_are_found_together(self):
        snap = self.snapshot("nether", stand_position((0, 40, 0)))
        self.route.state["stage"] = 9
        fortress, bastion = (3, 39, 0), (0, 39, 7)
        self.world.set(fortress, "nether_bricks")
        self.world.set(bastion, "gilded_blackstone")
        await self.probe.block(snap, bastion)
        self.strategy.resource_route = AsyncMock(return_value=move((3, 40, 0), "进入要塞"))
        bag = Counter(ancient_debris=16)
        chest = Action("window/view", {}, "查看堡垒宝箱", "route_receipt")
        with patch("mc_harness.achievement_nether.visit_chest", new_callable=AsyncMock, return_value=chest) as visit:
            before = await self.route.nether(snap, {}, bag, {ANCIENT}, {ANCIENT: 60}, 60)
            self.assertEqual((before[0][0], before[0][1].evidence), (FORTRESS, (3, 40, 0)))
            self.assertEqual(self.route.state["nether_work"]["structure_target"], FORTRESS)
            visit.assert_not_awaited()
            self.assertEqual([args["types"] for name, args in self.world.calls if name == "find_blocks"],
                             [sorted(FORTRESS_MARKERS), sorted(BASTION_BLOCKS)])

            self.world.calls.clear()
            after = await self.route.nether(snap, {}, bag, {ANCIENT, FORTRESS}, {ANCIENT: 60}, 60)
            self.assertEqual(after[0][1], chest)
            self.assertTrue(visit.await_args.kwargs["search_bastion"])
            self.assertEqual(self.route.state["nether_work"]["structure_target"], BASTION)

        await self.route.save()
        restarted = AchievementRoute(self.strategy, self.journal)
        await restarted.load()
        sites = restarted.saved["nether_work"]["structure_sites"]
        self.assertEqual(sites[FORTRESS], {"block": "nether_bricks", "pos": list(fortress)})
        self.assertEqual(sites[BASTION], {"block": "gilded_blackstone", "pos": list(bastion)})

    async def test_bastion_discovered_first_remains_the_target_after_restart(self):
        snap = self.snapshot("nether", stand_position((0, 40, 0)))
        self.route.state["stage"] = 9
        bastion, fortress = (0, 39, 7), (1, 39, 0)
        self.world.set(bastion, "gilded_blackstone")
        bag = Counter(ancient_debris=16)
        chest = Action("window/view", {}, "查看堡垒宝箱", "route_receipt")
        with patch("mc_harness.achievement_nether.visit_chest", new_callable=AsyncMock, return_value=chest) as visit:
            before = await self.route.nether(snap, {}, bag, {ANCIENT}, {ANCIENT: 60}, 60)
            self.assertEqual(before[0][1], chest)
            self.assertEqual(self.route.state["nether_work"]["structure_order"], [BASTION])
            await self.route.save()

            self.route = AchievementRoute(self.strategy, self.journal)
            await self.route.load()
            snap = self.snapshot("nether", snap.pos)
            self.world.set(fortress, "nether_bricks")
            await self.probe.block(snap, fortress)
            after = await self.route.nether(snap, {}, bag, {ANCIENT}, {ANCIENT: 60}, 60)
            self.assertEqual(after[0][1], chest)
            self.assertEqual(self.route.state["nether_work"]["structure_order"], [BASTION, FORTRESS])
            self.assertEqual(self.route.state["nether_work"]["structure_target"], BASTION)
            self.assertEqual(visit.await_count, 2)

    async def test_nether_structure_search_cuts_the_next_slice_at_y40(self):
        snap = self.snapshot("nether", stand_position((0, 40, 0)))
        self.route.state["stage"] = 9
        observe_world = self.world.observe
        air = {(0, 40, 0), (0, 41, 0)}

        async def observe(name, args=None):
            if name == "get_block":
                return {"name": "air" if tuple(args["pos"]) in air else "netherrack"}
            return await observe_world(name, args)

        self.world.observe = observe
        bag = Counter(ancient_debris=16, diamond_pickaxe=1)
        for block in ((1, 41, 0), (1, 40, 0)):
            choices = await self.route.nether(snap, {}, bag, {ANCIENT}, {ANCIENT: 60}, 60)
            action = choices[0][1]
            self.assertEqual((action.name, action.evidence, action.block), ("dig", block, "netherrack"))
            air.add(block)
            self.probe.invalidate(block)
        choices = await self.route.nether(snap, {}, bag, {ANCIENT}, {ANCIENT: 60}, 60)
        self.assertEqual((choices[0][1].name, choices[0][1].evidence), ("move_to", (1, 40, 0)))

    async def test_nether_structures_use_only_observed_blocks_before_ancient_debris_confirmation(self):
        snap = self.snapshot("nether")
        bricks = (3, 64, 0)
        self.world.set(bricks, "nether_bricks")
        self.world.set((4, 64, 0), "gilded_blackstone")
        await self.probe.block(snap, bricks)
        self.world.calls.clear()

        self.assertEqual(await structure_hits(self.route, snap, set()), {FORTRESS: [("nether_bricks", bricks)]})
        self.assertEqual(self.world.calls, [])
        self.assertNotIn("nether_structure_scans", self.route.state)

    async def test_confirmed_nether_structure_search_expands_and_reuses_each_last_radius(self):
        origin = self.snapshot("nether")
        fortress = ("nether_bricks", (21, 64, 0))
        calls = []

        async def scan(snap, types, radius):
            goal, found = (FORTRESS, fortress) if types == FORTRESS_MARKERS else (BASTION, None)
            self.assertIn(types, (FORTRESS_MARKERS, BASTION_BLOCKS))
            calls.append((goal, radius))
            return [found] if found and math.dist(snap.pos, found[1]) <= radius else []

        self.route.hits = AsyncMock(side_effect=scan)
        done = {ANCIENT}
        self.assertEqual(await structure_hits(self.route, origin, done), {FORTRESS: [fortress]})
        self.assertEqual(calls, [(FORTRESS, 16), (FORTRESS, 32), (BASTION, 16), (BASTION, 32),
                                 (BASTION, 64), (BASTION, 128)])
        calls.clear()
        self.probe.invalidate()
        edge = self.snapshot("nether", pos=(32.5, 64, 0.5))
        self.assertEqual(await structure_hits(self.route, edge, done), {FORTRESS: [fortress]})
        self.assertEqual(calls, [])

        outside_fortress = self.snapshot("nether", pos=(33.5, 64, 0.5))
        self.assertEqual(await structure_hits(self.route, outside_fortress, done), {FORTRESS: [fortress]})
        self.assertEqual(calls, [(FORTRESS, 16)])
        calls.clear()
        outside_bastion = self.snapshot("nether", pos=(129.5, 64, 0.5))
        await structure_hits(self.route, outside_bastion, done)
        self.assertEqual([radius for goal, radius in calls if goal == BASTION], [16, 32, 64, 128])

    async def test_bastion_chests_are_not_actively_scanned_before_ancient_debris_confirmation(self):
        snap = self.snapshot("nether")
        self.route.state.update(stage=9, nether_work={"bastion_near": True})
        self.route.route_candidates = AsyncMock(return_value=[])
        self.world.set((3, 64, 0), "chest")

        self.assertEqual(await self.route.candidates(snap, {}, Counter(), set(), {}, 600), [])
        self.assertEqual(self.world.calls, [])

    async def test_smithing_uses_existing_armor_and_the_four_window_sections(self):
        snap = self.snapshot()
        self.strategy.station = AsyncMock(return_value=(1, 64, 0))
        bag = Counter({TEMPLATE: 4, "netherite_ingot": 4, "diamond_helmet": 1})
        action = await finish_upgrades(self.route, snap, {}, bag, set(), {NETHERITE_ARMOR: 100})
        self.assertEqual(action.item, "netherite_helmet")
        self.assertEqual(action.verify, "gain")
        self.assertEqual(action.args["ops"], [
            {"op": "put", "item": TEMPLATE, "count": 1, "to": "template"},
            {"op": "put", "item": "diamond_helmet", "count": 1, "to": "base"},
            {"op": "put", "item": "netherite_ingot", "count": 1, "to": "addition"},
            {"op": "take", "from": "output", "count": 1},
        ])
        bag.pop("diamond_helmet")
        bag["iron_helmet"] = 1
        inventory = {"armor": {"head": {"name": "diamond_helmet"}}}
        change = await finish_upgrades(self.route, snap, inventory, bag, set(), {})
        self.assertEqual(change.args, {"item": "iron_helmet", "slot": "head"})

    async def test_old_stronghold_checkpoint_skips_end_even_with_eyes_and_conditional_points(self):
        snap = self.snapshot()
        self.route.state["stage"] = 10
        self.assertEqual(await self.route.candidates(
            snap, {}, Counter(ender_eye=14), set(), {STRONGHOLD: 60, ENTER_END: 60}, 7200), [])
        self.assertEqual(self.route.state["stage"], 13)

    async def test_surface_chest_is_recorded_first_then_takes_all_of_a_future_requirement(self):
        snap = self.snapshot(food=20)
        point = (2, 64, 0)
        self.world.set(point, "chest")
        await self.probe.block(snap, point)
        self.world.calls.clear()
        bag = Counter(torch=5, bread=1)
        args = (self.route, snap, {"empty_slots": 2}, bag, set(), {ENCHANT: 30}, 0)
        self.assertIsNone(await visit_chest(*args, surface_allowed=False))
        self.assertIn("2,64,0", self.route.state["chests"]["overworld"])
        self.assertEqual(self.world.calls, [])
        view = await visit_chest(*args, surface_allowed=True)
        self.assertEqual(view.name, "window/view")
        self.assertEqual(self.world.calls, [])
        self.route.note_receipt(view, {"sections": {"container": [
            {"name": "lapis_lazuli", "count": 5}, {"name": "rotten_flesh", "count": 3},
        ]}}, snap)
        take = await visit_chest(*args, surface_allowed=False)
        self.assertEqual(take.args["ops"], [
            {"op": "take", "from": "container", "item": "lapis_lazuli", "count": 5},
        ])
        self.assertEqual(take.item, "lapis_lazuli")
        self.world.set(point, "stone")
        self.assertFalse(await self.route.precheck(take, snap))
        self.assertFalse(any(name == "find_blocks" for name, _ in self.world.calls))

    async def test_explicit_bastion_chest_search_only_scans_when_observations_have_no_candidate(self):
        snap = self.snapshot("nether")
        point = (3, 64, 0)
        self.world.set(point, "chest")
        args = (self.route, snap, {"empty_slots": 2}, Counter(), set(), {}, 4)

        self.assertIsNone(await visit_chest(*args, surface_allowed=False, structure=True))
        self.assertEqual(self.world.calls, [])
        self.assertEqual((await visit_chest(*args, surface_allowed=False, search_bastion=True)).name, "window/view")
        scans = [(name, data) for name, data in self.world.calls if name == "find_blocks"]
        self.assertEqual(scans, [("find_blocks", {"types": ["chest", "trapped_chest"], "radius": 12, "limit": 48})])
        self.assertEqual((await visit_chest(*args, surface_allowed=False, search_bastion=True)).name, "window/view")
        self.assertEqual(len([name for name, _ in self.world.calls if name == "find_blocks"]), 1)

    def test_chest_supplies_keep_food_at_full_hunger_and_torches_at_four(self):
        inventory, bag = {"empty_slots": 2}, Counter(torch=4)
        wanted = remaining_supplies(13, inventory, bag, {NETHERITE_ARMOR}, {ENCHANT: 30}, 0)
        taken = dict(supplies_to_take(inventory, bag, {"bread": 5, "torch": 12, "iron_ingot": 3}, wanted))
        self.assertEqual(taken, {"bread": 5, "torch": 12})

    def set_lava_compartment(self, source, stand):
        x, y, z = source
        self.world.set(source, "lava", level=0)
        self.world.set((x, y + 2, z), "stone")
        for dx, dz in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            point = (x + dx, y + 1, z + dz)
            if point != stand:
                self.world.set(point, "stone")

    def set_tunnel_walls(self, stand):
        x, y, z = stand
        self.world.set((x, y + 2, z), "stone")
        for side in (z - 1, z + 1):
            for level in (y, y + 1):
                self.world.set((x, level, side), "stone")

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
        bag = Counter(iron_ingot=16, diamond=34, wooden_pickaxe=1, cobblestone=20, stick=10,
                      oak_planks=10, crafting_table=1)
        inventory = {"armor": {}}
        crafted = []
        equipped = []
        while action := await self.route.equipment(snap, inventory, bag):
            item = action.item
            if action.name == "craft":
                crafted.append(item)
                output, materials, _ = RECIPES[item]
                quantity = action.args["count"]
                for material, count in materials.items():
                    if material in {"iron_ingot", "diamond"}:
                        bag[material] -= count * (quantity // output)
                bag[item] += quantity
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
        self.assertEqual(bag["diamond_pickaxe"], 2)
        self.assertEqual(bag["bucket"], 2)
        self.assertEqual((bag["iron_ingot"], bag["diamond"], self.route.state["stage"]), (2, 2, 6))

    async def test_first_diamond_mining_supplies_both_pickaxes(self):
        snap = self.snapshot()
        self.route.state["stage"] = 3
        inv = {"offhand": {"name": "shield"}}
        bag = Counter(iron_pickaxe=1, bucket=2, stick=4, diamond=5)
        del self.strategy.need
        gather = Action("dig", {}, "挖钻石", "gain", "diamond")
        self.strategy.gather = AsyncMock(return_value=gather)
        self.strategy.station = AsyncMock(return_value=(1, 64, 0))

        self.assertIs(await self.route.equipment(snap, inv, bag), gather)
        self.strategy.gather.assert_awaited_once_with(snap, inv, bag, "diamond")
        bag["diamond"] = 6
        action = await self.route.equipment(snap, inv, bag)
        self.assertEqual((action.name, action.item, action.args["count"]), ("craft", "diamond_pickaxe", 2))

        bag.update(diamond_pickaxe=1)
        bag["diamond"] = 3
        early = await self.route.equipment(snap, inv, bag)
        repair = await self.route.equipment(snap, inv, bag, repair=True)
        self.assertEqual((early.item, early.args["count"]), ("diamond_pickaxe", 1))
        self.assertEqual(repair.item, "diamond_sword")

    async def test_iron_reserve_gate(self):
        snap = self.snapshot()
        bag = Counter(iron_pickaxe=1, stone_pickaxe=1, furnace=1, bucket=1, water_bucket=1, iron_ingot=1)
        inventory = {"offhand": {"name": "shield"}, "armor": {"feet": {"name": "iron_boots"}}}
        action = await self.route.equipment(snap, inventory, bag)
        self.assertEqual((action.item, action.args["count"], self.route.state["stage"]), ("iron_ingot", 2, 2))

    async def test_equipment_keeps_diamond_armor_after_the_iron_armor_advancement(self):
        snap = self.snapshot()
        bag = Counter(stone_pickaxe=1, furnace=1, iron_pickaxe=1, bucket=2, iron_ingot=2)
        inventory = {"offhand": {"name": "shield"},
                     "armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
        action = await self.route.equipment(snap, inventory, bag, completed={IRON_ARMOR})
        self.assertEqual(action.item, "diamond_pickaxe")

    async def test_equipment_does_not_recraft_a_retired_pickaxe(self):
        snap = self.snapshot()
        action = await self.route.equipment(snap, {}, Counter(diamond_pickaxe=1), completed={UPGRADE_TOOLS})
        self.assertEqual(action.item, "furnace")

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
        source = (1, 63, 0)
        self.set_tunnel_walls((0, 64, 0))
        self.set_lava_compartment(source, (0, 64, 0))
        self.world.set((1, 62, 0), "stone")
        action = await liquids(self.route, snap, {}, Counter(bucket=1), set(), opportunistic=True)
        self.assertEqual((action.item, action.evidence), ("lava_bucket", source))
        self.assertTrue(await self.route.precheck(action, snap))
        self.world.set((2, 64, 0), "air")
        self.probe.invalidate((2, 64, 0))
        self.assertFalse(await self.route.precheck(action, snap))
        self.assertIsNone(await liquids(self.route, snap, {}, Counter(bucket=1), set(), opportunistic=False))
        self.world.set((2, 64, 0), "stone")
        self.probe.invalidate((2, 64, 0))
        self.world.set(source, "air")
        self.probe.invalidate(source)
        action = await liquids(self.route, snap, {}, Counter(lava_bucket=1), {LAVA_BUCKET}, opportunistic=True)
        self.assertEqual((action.item, action.args["item"], action.evidence), ("bucket", "lava_bucket", source))

    async def test_lava_bucket_checks_the_liquid_surface_ray(self):
        snap = self.snapshot()
        source = (2, 63, 0)
        self.assertEqual({point[1] for point in interaction_stands(source)}, {63, 64, 65})
        self.world.set(source, "lava", level=0)
        cap = (2, 64, 0)
        self.world.set(cap, "cobblestone")
        self.assertFalse(await self.route.bucket_reachable(snap, source, renewed=True))
        self.world.set(cap, "air")
        self.assertTrue(await self.route.bucket_reachable(snap, source, renewed=True))

        diagonal_source = (1, 63, 1)
        self.world.set(diagonal_source, "lava", level=0)
        corner = (1, 64, 0)
        self.world.set(corner, "stone")
        self.assertFalse(await self.route.bucket_reachable(snap, diagonal_source, renewed=True))
        self.world.set(corner, "air")
        self.assertTrue(await self.route.bucket_reachable(snap, diagonal_source, renewed=True))

    async def test_deep_pool_keeps_lava_and_crafts_another_bucket(self):
        snap = self.snapshot()
        source = (1, 63, 0)
        self.route.state["lava_source"] = list(source)
        self.world.set(source, "lava", level=2)
        self.world.set((1, 62, 0), "lava", level=0)
        bag = Counter(lava_bucket=1, diamond_pickaxe=1)
        action = await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False)
        self.assertEqual((action.name, action.item), ("craft", "bucket"))
        self.assertTrue(self.route.state["lava_retained"])

    async def test_water_bucket_approach_cuts_a_dry_supported_passage(self):
        snap = self.snapshot()
        stand, source = (1, 64, 0), (2, 63, 0)
        self.set_lava_compartment(source, stand)
        self.world.set(source, "water", level=0)
        for point in ((1, 64, 0), (1, 65, 0), (1, 66, 0), (1, 64, -1), (1, 65, -1),
                      (1, 64, 1), (1, 65, 1)):
            self.world.set(point, "stone")
        bag = Counter(bucket=1, diamond_pickaxe=1)

        action = await collect_water(self.route, snap, {}, bag)
        self.assertEqual((action.name, action.evidence), ("dig", (1, 65, 0)))
        self.assertTrue(await self.strategy.passage_precheck(snap, action.name, action.evidence))
        for y in (64, 65):
            self.world.set((1, y, 0), "air")
        self.probe.invalidate()
        snap = self.snapshot(pos=(1.5, 64, .5))
        action = await collect_water(self.route, snap, {}, bag)
        self.assertEqual((action.name, action.item, action.evidence), ("interact", "water_bucket", source))
        self.assertTrue(await self.route.precheck(action, snap))

    async def test_recovers_placed_water_through_flow_from_a_lower_stand(self):
        snap = self.snapshot()
        source, flow = (2, 65, 0), (1, 65, 0)
        self.world.set(source, "water", level=0)
        self.world.set(flow, "water", level=1)
        self.assertFalse(await self.route.bucket_reachable(snap, source))
        self.route.state["water_placement"] = list(source)
        self.assertTrue(await self.route.bucket_reachable(snap, source))
        self.world.set(flow, "water", level=0)
        self.assertFalse(await self.route.bucket_reachable(snap, source, renewed=True))
        self.assertFalse(await self.route.pour_reachable(snap, source))

    async def test_obsidian_route_can_use_the_recorded_exit_to_fetch_water(self):
        snap = self.snapshot()
        self.world.set((0, 68, 0), "stone")
        self.world.set((2, 68, 2), "stone")
        self.world.set((2, 64, 2), "lava", level=0)
        entrance, current = (0, 70, 0), (0, 64, 0)
        self.strategy.mine_exit.entrance = entrance
        self.strategy.passage_rooms.add(current)
        outbound = Action("move_to", {}, "surface", "move", evidence=(1, 65, 0))
        inbound = Action("move_to", {}, "mine", "move", evidence=current)
        self.strategy.return_to_mine_entrance = AsyncMock(return_value=outbound)
        self.strategy.follow_mine_route = AsyncMock(return_value=inbound)
        bag = Counter(bucket=1, diamond_pickaxe=1)
        self.assertEqual(await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False), outbound)
        self.assertEqual(self.route.state["obsidian_water_trip"]["stand"], list(current))

        surface = self.snapshot(pos=(.5, 70, .5))
        self.world.set((1, 69, 0), "water", level=0)
        action = await liquids(self.route, surface, {}, bag, {LAVA_BUCKET}, opportunistic=False)
        self.assertEqual((action.name, action.item), ("interact", "water_bucket"))
        bag = Counter(water_bucket=1, diamond_pickaxe=1)
        self.assertEqual(await liquids(self.route, surface, {}, bag, {LAVA_BUCKET}, opportunistic=False), inbound)
        self.strategy.follow_mine_route.assert_awaited_once_with(surface, current, repair_with=bag)
        bank = self.snapshot(pos=(3.5, 70, .5))
        self.route.state["obsidian_water_trip"]["surface"] = True
        self.strategy.follow_mine_route.return_value = None
        self.strategy.resource_route = AsyncMock(return_value=outbound)
        self.assertEqual(await liquids(self.route, bank, {}, bag, {LAVA_BUCKET}, opportunistic=False), outbound)
        self.strategy.resource_route.assert_awaited_once_with(
            bank, entrance, {entrance}, "带水返回矿道入口", partial=True)

    async def test_surface_water_trip_reuses_scouting_without_changing_the_gravel_search(self):
        snap = self.snapshot()
        trip = {"surface": True, "stand": [0, 60, 0]}
        self.route.state.update(obsidian_water_trip=trip, gravel_search={"heading": [-1, 0]})
        bag = Counter(bucket=1, diamond_pickaxe=1)

        first = await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False)
        self.assertEqual((first.name, first.evidence), ("move_to", (2, 64, 0)))
        self.assertEqual(trip["search"], {"heading": [1, 0]})

        for y in range(63, 67):
            self.world.set((3, y, 0), "lava")
        self.probe.invalidate()
        snap = self.snapshot(pos=stand_position(first.evidence))
        turn = await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False)
        self.assertEqual((turn.name, turn.evidence), ("move_to", (2, 64, 2)))
        self.assertEqual(trip["search"], {"heading": [0, 1]})
        self.assertEqual(self.route.state["gravel_search"], {"heading": [-1, 0]})

    async def test_mine_waits_for_full_diamond_armor_then_scans_once_and_approaches_lava(self):
        snap = self.snapshot()
        self.route.state["stage"] = 4
        self.strategy.mine_exit.entrance = (0, 70, 0)
        self.route.early = AsyncMock(return_value=[])
        self.strategy.work_block_reachable = AsyncMock(return_value=False)
        source = (1, 63, 0)
        self.set_lava_compartment(source, (0, 64, 0))
        self.set_tunnel_walls((0, 64, 0))
        self.world.set((0, 64, 4), "lava", level="2")
        self.world.set((4, 64, 0), "lava", level="0")
        armor = {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}
        boots = armor.pop("feet")
        inventory = {"armor": armor}
        bag = Counter(bucket=1, diamond_boots=1)

        self.assertEqual(await self.route.candidates(snap, inventory, bag, set(), {}, 600), [])
        self.route.early.assert_awaited_once()
        self.route.early.reset_mock()
        self.assertFalse(any(name == "find_blocks" and args["types"] == ["lava"]
                             for name, args in self.world.calls))

        armor["feet"] = boots
        del bag["diamond_boots"]

        for _ in range(2):
            choices = await self.route.candidates(snap, inventory, bag, set(), {}, 600)
            self.assertEqual((choices[0][1].name, choices[0][1].evidence), ("interact", source))
        self.assertEqual(self.route.state["lava_source"], list(source))
        self.assertEqual([args for name, args in self.world.calls if name == "find_blocks" and args["types"] == ["lava"]],
                         [{"types": ["lava"], "radius": 32, "limit": 48, "properties": {"level": 0}}])
        self.route.early.assert_not_awaited()

        surface = self.snapshot(pos=(0.5, 70, .5))
        self.assertIsNone(await self.route.underground_lava(surface, bag, set()))
        self.assertNotIn("underground_lava_sources", self.route.state)

    async def test_stage_six_extends_the_same_underground_heading_and_rescans(self):
        snap = self.snapshot(pos=(2.5, 64, .5))
        self.route.state.update(stage=6, lapis_mined_for_obsidian=True)
        self.strategy.mine_exit.entrance = (0, 64, 0)
        self.strategy.passage_rooms.add((2, 64, 0))
        self.world.set((2, 66, 0), "stone")
        self.world.set((3, 66, 0), "stone")
        self.world.set((3, 64, 1), "lava", level=0)
        self.strategy.return_to_mine_entrance = AsyncMock(return_value=None)
        self.strategy.descend = AsyncMock(return_value=None)
        first = Action("dig", {}, "extend", "dig", evidence=(3, 65, 0))
        self.strategy.continue_mining_passage = AsyncMock(return_value=first)
        inventory = {"armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
        bag = Counter(diamond_pickaxe=1, diamond_sword=1, bucket=1, diamond=2, lapis_lazuli=1)
        choices = await self.route.candidates(snap, inventory, bag, set(), {}, 600)
        self.assertEqual(choices[0][1], first)
        self.assertEqual(self.strategy.continue_mining_passage.await_args.kwargs["step"].landing, (3, 64, 0))

        snap = self.snapshot(pos=(3.5, 64, .5))
        self.strategy.continue_mining_passage.reset_mock()
        self.strategy.continue_mining_passage.return_value = None
        self.assertEqual(await self.route.candidates(snap, inventory, bag, set(), {}, 600), [])
        self.assertEqual(self.strategy.continue_mining_passage.await_count, 1)
        self.assertEqual(self.strategy.continue_mining_passage.await_args.kwargs["step"].landing, (4, 64, 0))
        self.strategy.return_to_mine_entrance.assert_not_awaited()
        self.assertEqual(self.strategy.descend.await_count, 2)
        self.assertEqual([args["radius"] for name, args in self.world.calls
                          if name == "find_blocks" and args["types"] == ["lava"]],
                         [32, 48, 64, 80, 96, 112, 128] * 2)

    async def test_stage_six_descends_after_all_underground_lava_scans_miss(self):
        for height in (-49, -54):
            with self.subTest(height=height):
                snap = self.snapshot(pos=(.5, height, .5))
                self.world.set((0, height + 2, 0), "stone")
                self.route.state.update(stage=6, lapis_mined_for_obsidian=True)
                self.route.state["lava_heading"] = [1, 0]
                descent = Action("move_to", {}, "descend", "move", evidence=(1, height - 1, 0))
                self.strategy.descend = AsyncMock(return_value=descent)
                self.strategy.continue_mining_passage = AsyncMock(return_value=None)
                inventory = {"armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
                bag = Counter(diamond_pickaxe=1, diamond_sword=1, bucket=1, lapis_lazuli=1)
                self.world.calls.clear()

                choices = await self.route.candidates(snap, inventory, bag, set(), {}, 600)
                if height == -49:
                    self.assertEqual(choices[0][1], descent)
                    self.strategy.descend.assert_awaited_once_with(snap, inventory, bag, item="diamond", passage_only=True)
                    self.strategy.continue_mining_passage.assert_not_awaited()
                else:
                    self.assertEqual(choices, [])
                    self.strategy.descend.assert_not_awaited()
                    self.assertEqual(self.strategy.continue_mining_passage.await_count, 1)
                    self.assertEqual(self.strategy.continue_mining_passage.await_args.kwargs["step"].landing,
                                     (1, height, 0))
                self.assertEqual(self.route.state["lava_heading"], [1, 0])
                self.assertEqual([args["radius"] for name, args in self.world.calls
                                  if name == "find_blocks" and args["types"] == ["lava"]],
                                 [32, 48, 64, 80, 96, 112, 128])

    async def test_stage_six_tries_expanded_lava_scan_before_extending_the_tunnel(self):
        snap = self.snapshot()
        source = (71, 64, 0)
        self.world.set((0, 66, 0), "stone")
        self.world.set((6, 64, 0), "lava", level=0)
        self.world.set((6, 65, 0), "stone")
        self.set_lava_compartment(source, (70, 65, 0))
        self.route.state.update(stage=6, lapis_mined_for_obsidian=True)
        self.strategy.continue_mining_passage = AsyncMock()
        approach = Action("dig", {}, "toward lava", "dig", evidence=(1, 65, 0))
        self.strategy.plan_mining_approach = AsyncMock(return_value=approach)
        inventory = {"armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
        bag = Counter(diamond_pickaxe=1, diamond_sword=1, bucket=1, lapis_lazuli=1)

        choices = await self.route.candidates(snap, inventory, bag, set(), {}, 600)
        self.assertEqual(choices[0][1], approach)
        self.strategy.plan_mining_approach.assert_awaited_once_with(
            snap, inventory, bag, [source], can_interact=self.route.lava_bucket_from_tunnel)
        self.strategy.continue_mining_passage.assert_not_awaited()
        self.assertEqual([args["radius"] for name, args in self.world.calls
                          if name == "find_blocks" and args["types"] == ["lava"]], [32, 48, 64, 80])

    async def test_stage_six_descends_without_scanning_an_exposed_surface_lava_pool(self):
        snap = self.snapshot()
        self.route.state.update(stage=6, lapis_mined_for_obsidian=True)
        self.world.set((2, 64, 0), "lava", level=0)
        descent = Action("move_to", {}, "descend", "move", evidence=(1, 63, 0))
        self.strategy.descend = AsyncMock(return_value=descent)
        inventory = {"armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
        bag = Counter(diamond_pickaxe=1, diamond_sword=1, bucket=1, lapis_lazuli=1)
        choices = await self.route.candidates(snap, inventory, bag, set(), {}, 600)
        self.assertEqual(choices[0][1], descent)
        self.assertFalse(any(name == "find_blocks" and args["types"] == ["lava"]
                             for name, args in self.world.calls))

    async def test_resumed_stage_six_seals_liquid_before_opening_exploration_passage(self):
        home, landing = (0, -49, 0), (1, -49, 0)
        pos = (0.5, -49, 0.5)
        self.snapshot(pos=pos)
        self.route.state.update(stage=6, lapis_mined_for_obsidian=True)
        await self.route.save()
        self.route = AchievementRoute(self.strategy, self.journal)
        await self.route.load()
        snap = self.snapshot(pos=pos)

        self.world.set((0, -50, 0), "deepslate")
        self.world.set((0, -47, 0), "deepslate")
        body, floor, sides, roofs, cap = MiningPassage(home, landing).layout()
        for point in (*body, *sides, *roofs, *cap):
            self.world.set(point, "deepslate")
        self.world.set(floor, "lava", level=1)
        for point in ((1, -51, 0), (-1, -51, 0), (0, -51, 1), (0, -51, -1)):
            self.world.set(point, "lava", level=1)
        inventory = {"armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
        bag = Counter(diamond_pickaxe=1, diamond_sword=1, bucket=1, cobbled_deepslate=8, lapis_lazuli=1)

        steps = [("place", floor), *(("dig", point) for point in body), ("move_to", landing)]
        for name, point in steps:
            choices = await self.route.candidates(snap, inventory, bag, set(), {}, 600)
            self.assertTrue(choices, self.strategy.blocked_reason)
            action = choices[0][1]
            self.assertEqual((action.name, action.evidence), (name, point))
            self.assertTrue(await self.strategy.passage_precheck(snap, name, point))
            if name == "place":
                self.world.set(point, action.item)
                bag[action.item] -= 1
            elif name == "dig":
                self.world.set(point, "air")
            self.probe.invalidate(point)

    async def test_stage_six_opens_a_supported_passage_toward_a_scanned_lava_source(self):
        snap = self.snapshot()
        for z in range(3):
            self.world.set((0, 66, z), "stone")
            for y in (64, 65):
                for x in (-1, 1):
                    self.world.set((x, y, z), "stone")
        for y in (64, 65):
            self.world.set((0, y, 1), "stone")
        self.set_lava_compartment((0, 63, 6), (0, 64, 5))
        self.strategy.resource_route = AsyncMock(return_value=None)
        self.route.state.update(stage=6, lava_heading=[1, 0], lapis_mined_for_obsidian=True)
        inventory = {"armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
        bag = Counter(diamond_pickaxe=1, diamond_sword=1, bucket=1, lapis_lazuli=1)

        mineral_step = MiningPassage((0, 64, 0), (0, 64, 1))
        self.assertEqual((await self.strategy.passage_work(snap, mineral_step))[1], "place")
        choices = await self.route.candidates(snap, inventory, bag, set(), {}, 600)
        action = choices[0][1]
        self.assertEqual((action.name, action.evidence, action.purpose), ("dig", (0, 65, 1), "passage_clearance"))
        self.assertEqual(self.route.state["lava_heading"], [1, 0])
        self.assertTrue(await self.strategy.passage_precheck(snap, action.name, action.evidence))

        front_floor = (0, 63, 2)
        for block in ("air", "water", "lava"):
            with self.subTest(block=block):
                self.world.set(front_floor, block)
                self.assertFalse(await self.strategy.passage_precheck(snap, action.name, action.evidence))

    async def test_lava_passage_can_cut_a_dry_supported_step_down(self):
        snap = self.snapshot()
        step = MiningPassage((0, 64, 0), (1, 63, 0), connect_dry=True)
        body, floor, sides, roofs, front = step.layout()
        for point in (*body, floor, *sides, *roofs, (2, 62, 0)):
            self.world.set(point, "stone")
        for point in front:
            self.world.set(point, "air")

        work = await self.strategy.passage_work(snap, step, renewed=True)
        self.assertEqual(work[1:3], ("dig", (1, 65, 0)))
        self.world.set(floor, "lava", level=0)
        self.assertIsNone(await self.strategy.passage_work(snap, step, renewed=True))

    async def test_lava_approach_opens_straight_to_a_source_below_the_tunnel_lip(self):
        snap = self.snapshot()
        source = (2, 63, 0)
        for x in range(-2, 5):
            for y in range(62, 68):
                for z in range(-2, 3):
                    self.world.set((x, y, z), "stone")
        for point in ((0, 64, 0), (0, 65, 0), (2, 64, 0)):
            self.world.set(point, "air")
        self.world.set(source, "lava", level=0)
        bag = Counter(diamond_pickaxe=1, bucket=1)

        action = await self.route.search_mine_for_lava(snap, {}, bag, set())

        self.assertEqual((action.name, action.evidence), ("dig", (1, 65, 0)))
        self.assertTrue(action.route["complete"], action.route)
        self.assertEqual((action.route["goal"], action.route["target"]), ((1, 64, 0), source))
        self.assertTrue(await self.strategy.passage_precheck(snap, action.name, action.evidence))
        self.world.set((3, 64, 0), "air")
        self.assertFalse(await self.strategy.passage_precheck(snap, action.name, action.evidence))
        self.world.set((3, 63, 0), "lava", level=0)
        self.assertTrue(await self.strategy.passage_precheck(snap, action.name, action.evidence))
        self.world.set((1, 63, 0), "lava", level=0)
        self.assertFalse(await self.strategy.passage_precheck(snap, action.name, action.evidence))

    async def test_lava_approach_follows_dry_passage_beyond_the_construction_lookahead(self):
        snap = self.snapshot()
        home, source = (0, 64, 0), (7, 63, 0)
        self.strategy.passage_rooms.add(home)
        self.set_lava_compartment(source, (6, 64, 0))
        for x in range(7):
            self.set_tunnel_walls((x, 64, 0))

        action = await self.strategy.plan_mining_approach(snap, {}, Counter(diamond_pickaxe=1), [source],
                                                          can_interact=self.route.lava_bucket_from_tunnel)
        self.assertEqual((action.name, action.evidence), ("move_to", (1, 64, 0)))
        self.assertTrue(action.route["complete"], action.route)
        self.assertGreaterEqual(action.route["goal"][0], 5)

    async def test_first_overworld_portal_stays_out_of_the_mine_on_a_surface_downhill_step(self):
        entrance, mine_stand, downhill = (5, 67, -10), (4, 66, -10), (6, 66, -10)
        mine = self.strategy.mine_exit
        mine.record(move(mine_stand, "下矿", purpose="mine_descent"), entrance, entrance=entrance)
        self.strategy.passage_rooms.add(entrance)
        self.world.set((5, 69, -10), "stone")
        below = self.snapshot(pos=stand_position(mine_stand))
        surface = self.snapshot(pos=stand_position(entrance))
        lower_surface = self.snapshot(pos=stand_position(downhill))
        backtrack = move(entrance, "返回入口", purpose="mine_exit")
        self.strategy.return_to_mine_entrance = AsyncMock(return_value=backtrack)
        placement = Action("place", {"item": "obsidian"}, "build", "place", "obsidian")
        bag = Counter(obsidian=14, flint_and_steel=1)
        with patch("mc_harness.achievement_portals.build_portal", new=AsyncMock(return_value=placement)) as build:
            self.assertEqual(await first_round_trip(self.route, below, {}, bag, set(), {}), backtrack)
            build.assert_not_awaited()
            self.assertTrue(self.route.in_mine(self.snapshot(pos=surface.pos, on_ground=False)))
            self.assertTrue(self.route.in_mine(self.snapshot(pos=surface.pos, in_water=True)))

            mine.record(backtrack, mine_stand)
            self.assertEqual(await first_round_trip(self.route, surface, {}, bag, set(), {}), placement)
            mine.record(move(downhill, "靠近已观察到的材料"), entrance)
            self.assertIn(downhill, mine.links)
            self.assertEqual(await first_round_trip(self.route, lower_surface, {}, bag, set(), {}), placement)
            self.assertEqual(build.await_count, 2)
            self.strategy.return_to_mine_entrance.assert_awaited_once_with(below, bag, direct=True)

            mine.record(move(entrance, "走回入口"), downhill)
            mine.record(move(mine_stand, "沿已核对的路走"), entrance)
            self.assertEqual(await first_round_trip(self.route, below, {}, bag, set(), {}), backtrack)
            self.strategy.return_to_mine_entrance.return_value = None
            with patch.object(self.strategy, "climb_surface", new=AsyncMock()) as climb:
                self.assertIsNone(await first_round_trip(self.route, below, {}, bag, set(), {}))
                climb.assert_not_awaited()
            self.assertEqual(build.await_count, 2)

    async def test_resume_replays_confirmed_mine_and_surface_walks(self):
        entrance, mine_stand, downhill = (5, 67, -10), (4, 66, -10), (6, 66, -10)
        walks = (
            (entrance, move(mine_stand, "下矿", purpose="mine_descent"), {"mine_exit_entrance": entrance}),
            (mine_stand, move(entrance, "返回入口", purpose="mine_exit"), {}),
            (entrance, move(downhill, "靠近已观察到的材料"), {}),
        )
        for origin, action, extra in walks:
            ident = await self.journal.start_action({
                "action": action.serialize(),
                "before": {"pos": stand_position(origin), "server": "server", "dimension": "overworld", "death": 0},
                **extra,
            })
            await self.journal.finish_action(ident, {"状态": "已确认", "mine_walk": True})

        resumed = self.snapshot(pos=stand_position(downhill), session=2)
        strategy = Strategy(self.world, self.probe)
        executor = Executor(self.world, None, self.probe, self.journal, strategy)
        await executor.restore_confirmed_state(resumed)
        route = AchievementRoute(strategy, self.journal)
        self.assertEqual(strategy.mine_exit.entrance, entrance)
        self.assertIn(downhill, strategy.mine_exit.links)
        self.assertFalse(route.in_mine(resumed))
        self.assertTrue(route.in_mine(self.snapshot(pos=stand_position(mine_stand), session=2)))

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
        self.strategy.mine_exit.record(move(higher, "下矿", purpose="mine_descent"), entrance, entrance=entrance)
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

    async def test_obsidian_conversion_collects_and_returns_water(self):
        snap = self.snapshot(pos=(.5, 65, .5))
        row = [(x, 64, 0) for x in range(2, 5)]
        for x in range(-2, 7):
            for y in range(61, 70):
                for z in range(-2, 3):
                    self.world.set((x, y, z), "deepslate")
        for x in range(5):
            self.world.set((x, 65, 0), "air")
        for point in ((0, 66, 0), (1, 64, 0), (1, 66, 0)):
            self.world.set(point, "air")
        for point in row:
            self.world.set(point, "lava", level=0)
        self.world.set((-1, 65, 0), "obsidian")
        self.world.set((-1, 66, 0), "air")
        self.strategy.enclosed_mining = True
        self.strategy.pickup = Strategy.pickup.__get__(self.strategy)
        self.probe.dropped_items = AsyncMock(return_value=[])
        self.strategy.work_block_reachable = Strategy.work_block_reachable.__get__(self.strategy)
        bag = Counter(water_bucket=1, diamond_pickaxe=1, obsidian=11)
        action = await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False)
        self.assertEqual((action.name, action.args["item"]), ("interact", "water_bucket"))
        self.assertTrue(await self.route.precheck(action, snap))
        basin = action.evidence
        self.assertEqual(basin, (1, 64, 0))
        self.world.set(basin, "water", level=0)
        for point in row:
            self.world.set(point, "obsidian")
        self.route.state["water_poured_at"] = time.time() - 3
        self.probe.invalidate()
        bag["water_bucket"] = 0
        bag["bucket"] = 1
        action = await liquids(self.route, snap, {}, bag, {LAVA_BUCKET}, opportunistic=False)
        self.assertEqual((action.args["item"], action.evidence), ("bucket", basin))
        await self.route.note_confirmed(action)
        self.assertNotIn("water_placement", self.route.state)
        self.assertEqual(bag["bucket"], 1)
        self.assertEqual(bag["water_bucket"], 0)

    async def test_obsidian_uses_the_same_mining_passage_as_other_ores(self):
        self.strategy.enclosed_mining = True
        target = (1, 64, 0)
        snap = self.snapshot()
        home = cell(snap.pos)
        obsidian = MiningPassage.for_ore(home, target, block="obsidian")
        diamond = MiningPassage.for_ore(home, target, block="diamond_ore")

        self.assertEqual(obsidian, diamond)
        self.assertFalse(obsidian.build_shell)
        self.world.set(target, "diamond_ore")
        self.probe.invalidate()
        diamond_work = await self.strategy.passage_work(snap, diamond)
        self.world.set(target, "obsidian")
        self.probe.invalidate()
        obsidian_work = await self.strategy.passage_work(snap, obsidian)
        self.assertEqual(obsidian_work[1:3], diamond_work[1:3])

    async def test_obsidian_mining_uses_the_regular_mineral_entry(self):
        snap = self.snapshot()
        self.strategy.pickup = AsyncMock(return_value=None)
        result = object()
        self.strategy.gather_mineral = AsyncMock(return_value=result)
        self.route.state["obsidian_batch"] = [[1, 64, 0]]
        inventory, bag = {}, Counter(diamond_pickaxe=1)

        self.assertIs(await mine_obsidian(self.route, snap, inventory, bag, opportunistic=False), result)
        self.strategy.gather_mineral.assert_awaited_once_with(
            snap, inventory, bag, "obsidian", local_only=False)
        self.route.state["portals"]["overworld"] = {"pos": [0, 65, 0], "valid": True}
        self.route.state["portal_sites"] = {"overworld": {"base": [0, 64, 0], "axis": "x"}}
        self.assertIs(await mine_obsidian(self.route, snap, inventory, bag, opportunistic=False), result)
        frame, _, _ = portal_layout((0, 64, 0), "x")
        self.assertEqual(self.strategy.gather_mineral.await_args.kwargs["exclude"], set(frame))

    async def test_obsidian_access_builds_a_wall_before_entering_and_preserves_the_low_port(self):
        snap = self.snapshot()
        home, landing, source = (0, 64, 0), (1, 64, 0), (2, 63, 0)
        self.set_tunnel_walls(home)
        self.set_tunnel_walls(landing)
        for point in ((-1, 64, 0), (-1, 65, 0), (2, 62, 0), (2, 66, 0)):
            self.world.set(point, "stone")
        self.world.set(source, "obsidian")
        bag = Counter(cobblestone=3, diamond_pickaxe=1)
        step = MiningPassage(home, landing, connect_dry=True, liquid_source=source,
                             liquid="obsidian", build_shell=True)
        wall = (2, 65, 0)

        action = await self.strategy.continue_mining_passage(snap, {}, bag, step=step)
        self.assertEqual((action.name, action.item, action.evidence), ("place", "cobblestone", wall))
        self.assertFalse(await self.strategy.passage_precheck(snap, "move_to", landing))
        self.assertTrue(await self.strategy.passage_precheck(snap, "place", wall))
        self.world.set(wall, "cobblestone")
        self.probe.invalidate()
        revisit = MiningPassage(home, landing, connect_dry=True, liquid="obsidian_drop", build_shell=True)
        self.assertEqual((await self.strategy.passage_work(snap, revisit))[1:3], ("move_to", landing))
        action = await self.strategy.continue_mining_passage(snap, {}, bag, step=step)
        self.assertEqual((action.name, action.evidence), ("move_to", landing))
        self.assertTrue(await self.strategy.passage_precheck(snap, "move_to", landing))

    async def test_obsidian_access_keeps_the_protected_stair_open_beside_a_lower_passage(self):
        home, landing, stair = (0, 64, 0), (1, 63, 0), (1, 64, -1)
        old_stand = (0, 65, -1)
        for x in range(-2, 4):
            for y in range(61, 70):
                for z in range(-3, 3):
                    self.world.set((x, y, z), "deepslate")
        for point in (home, (0, 65, 0), (0, 66, 0), old_stand, (0, 66, -1),
                      stair, (1, 65, -1), (1, 66, -1), (1, 65, 0), (-1, 64, 0)):
            self.world.set(point, "air")
        snap = self.snapshot(pos=stand_position(home))
        mine_exit = self.strategy.mine_exit
        mine_exit.entrance = old_stand
        for point in (home, stair):
            mine_exit.record(move(point, "return stair", purpose="mine_descent"), old_stand)
        terrain = Terrain(self.probe, snap)
        self.assertTrue(await terrain.sheltered_work_stand(home, {}))

        step = MiningPassage(home, landing, connect_dry=True, build_shell=True)
        work = await self.strategy.passage_work(snap, step)
        self.assertEqual(work[1:3], ("dig", (1, 64, 0)))
        self.world.set((-1, 65, 0), "air")
        self.world.set((-1, 66, 0), "air")
        self.world.set((-1, 67, 0), "air")
        self.probe.invalidate()
        self.assertFalse(await Terrain(self.probe, snap).sheltered_work_stand(home, {}))

    async def test_obsidian_drop_uses_regular_pickup_from_an_open_stand(self):
        strategy = self.strategy
        strategy.enclosed_mining = True
        strategy.pickup = Strategy.pickup.__get__(strategy)
        drop = (1, 64, 0)
        self.probe.dropped_items = AsyncMock(return_value=[{
            "id": 10, "item": "obsidianx1", "pos": stand_position(drop),
        }])
        snap = self.snapshot()

        action = await strategy.pickup(snap, "obsidian")

        self.assertIsNotNone(action)
        self.assertEqual((action.name, action.item, action.evidence), ("move_to", "obsidian", drop))

    async def test_obsidian_pickup_cannot_skip_through_the_wall_of_a_separate_tunnel(self):
        home, drop = (0, 64, 0), (1, 63, 2)
        for x in range(-2, 4):
            for y in range(60, 69):
                for z in range(-2, 5):
                    self.world.set((x, y, z), "deepslate")
        for x, y, z in (home, drop):
            self.world.set((x, y, z), "air")
            self.world.set((x, y + 1, z), "air")
        self.strategy.enclosed_mining = True
        self.strategy.passage_rooms.add(home)
        snap = self.snapshot(pos=stand_position(home))
        self.assertIsNone(await self.strategy.pickup_route(snap, stand_position(drop), "collect obsidian",
                                                           item="obsidian", drop_entity=14))

    async def test_gravel_reuses_one_drop_until_flint_is_collected(self):
        snap = self.snapshot()
        natural, other = (1, 64, 0), (2, 64, 0)
        for point in (natural, other):
            self.world.set(point, "gravel")
        self.strategy.pickup = Strategy.pickup.__get__(self.strategy)
        self.probe.dropped_items = AsyncMock(return_value=[])
        bag = Counter(iron_ingot=1)

        action = await gravel(self.route, snap, {}, bag)
        self.assertEqual((action.name, action.evidence), ("dig", natural))
        for dropped in ("gravel", "gravel", "flint"):
            self.assertEqual((action.verify, action.args["collect"]), ("break_block", False))
            point = action.evidence
            self.strategy.record_mined_drop(action, stock(bag, action.item))
            self.world.set(point, "air")
            self.probe.invalidate(point)
            self.probe.dropped_items.return_value = [
                {"id": 10, "item": f"{dropped}x1", "pos": stand_position(point)},
            ]

            pickup, _ = await self.strategy.recover_mined_drops(snap, bag)
            self.assertEqual((pickup.verify, pickup.item), ("gain", dropped))
            bag[dropped] += 1
            self.probe.dropped_items.return_value = []
            self.assertEqual(await self.strategy.recover_mined_drops(snap, bag), (None, False))
            action = await gravel(self.route, snap, {}, bag)
            if dropped == "gravel":
                self.assertEqual((action.name, action.item), ("place", "gravel"))
                self.assertTrue(await self.route.precheck(action, snap))
                point = action.evidence
                self.world.set(point, "gravel")
                self.probe.invalidate(point)
                bag["gravel"] -= 1
                action = await gravel(self.route, snap, {}, bag)
                self.assertEqual((action.name, action.evidence), ("dig", point))

        self.assertEqual((action.name, action.item), ("craft", "flint_and_steel"))
        self.assertEqual(self.world.blocks[other]["name"], "gravel")
        self.assertNotIn("gravel_work", self.route.state)

    async def test_gravel_resume_uses_reachable_gravel_after_retreating_above_old_work(self):
        home, old, nearby = (-21, 79, 188), (-14, 69, 191), (-19, 79, 188)
        for point in (old, nearby):
            self.world.set(point, "gravel")
        self.world.set((home[0], home[1] - 1, home[2]), "stone")
        self.strategy.work_block_reachable = Strategy.work_block_reachable.__get__(self.strategy)
        self.strategy.move_toward.return_value = Action(
            "move_to", {}, "靠近旧沙砾", "move", evidence=(-20, 79, 188), route={"complete": False, "target": old})
        snap = self.snapshot(pos=stand_position(home))
        self.route.state.update(stage=7, gravel_work={"dimension": "overworld", "pos": list(old)})
        await self.route.save()
        resumed = AchievementRoute(self.strategy, self.journal)
        await resumed.load()
        resumed.enter(snap)

        action = await first_round_trip(resumed, snap, {}, Counter(iron_ingot=1), set(), {})

        self.assertEqual((action.name, action.evidence), ("dig", nearby))
        self.assertNotIn("gravel_work", resumed.state)
        self.strategy.move_toward.assert_not_awaited()

    async def test_gravel_expands_past_a_blocked_source_until_it_can_approach_another(self):
        snap = self.snapshot()
        near, far = (2, 64, 0), (36, 64, 0)
        self.world.set(near, "gravel")
        self.world.set((2, 65, 0), "sand")
        self.world.set(far, "gravel")
        self.strategy.work_block_reachable = Strategy.work_block_reachable.__get__(self.strategy)
        self.strategy.move_toward = Strategy.move_toward.__get__(self.strategy)
        with patch.object(self.route, "dig_site", wraps=self.route.dig_site) as dig:
            action = await gravel(self.route, snap, {}, Counter())

        self.assertEqual((action.name, action.destination), ("move_to", far))
        self.assertEqual([call.args[1] for call in dig.await_args_list], [near, far])
        self.assertEqual([args["radius"] for name, args in self.world.calls if name == "find_blocks"],
                         [24, 40, 56, 72, 88, 104, 120, 128])
        self.assertEqual(self.route.state["gravel_search"]["distant"], list(far))

    async def test_gravel_prefers_an_immediate_dig_to_an_approach(self):
        snap = self.snapshot()
        obstructed, exposed = (2, 64, 0), (0, 64, 3)
        for point in (obstructed, exposed):
            self.world.set(point, "gravel")
        self.world.set((1, 64, 0), "stone")
        self.world.set((1, 65, 0), "stone")
        self.strategy.work_block_reachable = Strategy.work_block_reachable.__get__(self.strategy)
        self.assertFalse(await self.strategy.work_block_reachable(snap, obstructed))

        action = await gravel(self.route, snap, {}, Counter())

        self.assertEqual((action.name, action.evidence), ("dig", exposed))
        self.strategy.move_toward.assert_not_awaited()

    async def test_gravel_steps_off_its_own_floor_before_digging(self):
        point = (0, 63, 0)
        self.world.set(point, "gravel")
        self.strategy.work_block_reachable = Strategy.work_block_reachable.__get__(self.strategy)
        snap = self.snapshot()

        action = await gravel(self.route, snap, {}, Counter())

        self.assertEqual(action.name, "move_to")
        self.assertTrue(action.route["complete"])
        self.assertNotEqual(action.evidence[::2], point[::2])
        snap = self.snapshot(pos=stand_position(action.evidence))
        action = await gravel(self.route, snap, {}, Counter())
        self.assertEqual((action.name, action.evidence), ("dig", point))

    async def test_surface_search_clears_snow_before_collecting_gravel_or_dirt(self):
        point, cover = (1, 63, 0), (1, 64, 0)
        self.world.set((0, 63, 0), "ice")
        self.strategy.work_block_reachable = Strategy.work_block_reachable.__get__(self.strategy)
        snap = self.snapshot()
        for material in ("gravel", "dirt"):
            self.world.set(point, material)
            self.probe.invalidate(point)

            async def plan(target, block):
                return await surface_dig(self.route, snap, target, block, block)

            for layers in (1, 3):
                with self.subTest(material=material, layers=layers):
                    self.world.set(cover, "snow", layers=layers)
                    self.probe.invalidate(cover)
                    action = await find_surface_block(self.route, snap, {material}, (24,), plan)
                    self.assertEqual((action.name, action.block, action.evidence), ("dig", "snow", cover))
                    self.assertIsNone(await self.route.precheck(action, snap))

                    self.world.set(cover, "air")
                    self.probe.invalidate(cover)
                    action = await find_surface_block(self.route, snap, {material}, (24,), plan)
                    self.assertEqual((action.name, action.block, action.evidence), ("dig", material, point))

                    self.world.set(cover, "snow", layers=layers)
                    self.assertFalse(await self.route.precheck(action, snap))

        self.world.set(point, "gravel")
        self.world.set(cover, "powder_snow")
        self.probe.invalidate()
        action = await gravel(self.route, snap, {}, Counter())
        self.assertNotEqual(action.name, "dig")

    async def test_gravel_scan_exhausts_the_radius_then_turns_only_when_blocked(self):
        snap = self.snapshot()
        self.probe.walked.extend(((1, 64, 0), (2, 64, 0), (3, 64, 0), (4, 64, 0)))
        self.route.state["gravel_search"] = {"heading": [1, 0]}

        first = await gravel(self.route, snap, {}, Counter())
        self.assertEqual((first.name, first.evidence), ("move_to", (2, 64, 0)))
        self.assertEqual(self.route.state["gravel_search"]["heading"], [1, 0])
        radii = [24, 40, 56, 72, 88, 104, 120, 128]
        self.assertEqual([args["radius"] for name, args in self.world.calls if name == "find_blocks"], radii)

        snap = self.snapshot(pos=stand_position(first.evidence))
        second = await gravel(self.route, snap, {}, Counter())
        self.assertEqual((second.name, second.evidence), ("move_to", (4, 64, 0)))
        self.assertEqual([args["radius"] for name, args in self.world.calls if name == "find_blocks"], radii * 2)

        for y in range(63, 67):
            self.world.set((5, y, 0), "lava")
        self.probe.invalidate()
        snap = self.snapshot(pos=stand_position(second.evidence))
        turn = await gravel(self.route, snap, {}, Counter())
        self.assertEqual((turn.name, turn.evidence), ("move_to", (4, 64, 2)))
        self.assertEqual(self.route.state["gravel_search"]["heading"], [0, 1])
        snap = self.snapshot(pos=stand_position(turn.evidence))
        forward = await gravel(self.route, snap, {}, Counter())
        self.assertEqual((forward.name, forward.evidence), ("move_to", (4, 64, 4)))

    async def test_gravel_search_backtracks_to_a_new_stand_after_reaching_a_dead_end(self):
        home, previous, earlier = (0, 64, 0), (-1, 64, 0), (-2, 64, 0)
        snap = self.snapshot(pos=stand_position(home))
        visited = (earlier, previous, home)
        self.probe.walked.extend(visited)
        self.probe.visited_stands.update(visited)
        self.route.state["gravel_search"] = {"heading": [1, 0]}
        for x, z in ((1, 0), (0, 1), (0, -1)):
            for y in range(63, 67):
                self.world.set((x, y, z), "lava")

        back = await gravel(self.route, snap, {}, Counter())
        self.assertEqual((back.name, back.evidence), ("move_to", previous))
        branch = back.destination
        self.assertNotIn(branch, visited)
        self.assertEqual(self.route.state["gravel_search"], {"goal": list(branch)})

        snap = self.snapshot(pos=stand_position(back.evidence))
        onward = await gravel(self.route, snap, {}, Counter())
        self.assertEqual(onward.destination, branch)
        self.assertNotEqual(onward.evidence, home)

    async def test_gravel_search_keeps_heading_until_it_finds_reachable_gravel(self):
        snap = self.snapshot()
        self.route.state["gravel_search"] = {"heading": [1, 0]}
        self.world.set((0, 64, 36), "gravel")
        self.strategy.work_block_reachable = Strategy.work_block_reachable.__get__(self.strategy)
        self.strategy.move_toward.return_value = move((0, 64, 2), "靠近远处的资源")

        next_step = await gravel(self.route, snap, {}, Counter())
        self.assertEqual((next_step.name, next_step.evidence), ("move_to", (2, 64, 0)))
        self.strategy.move_toward.assert_not_awaited()

        nearby = (3, 64, 0)
        self.world.set(nearby, "gravel")
        self.probe.invalidate(nearby)
        snap = self.snapshot(pos=stand_position(next_step.evidence))
        action = await gravel(self.route, snap, {}, Counter())
        self.assertEqual((action.name, action.evidence), ("dig", nearby))

    async def test_gravel_search_starts_in_a_direction_that_stays_outside_the_mine(self):
        entrance, mine_stand = (0, 64, 0), (1, 63, 0)
        self.world.set(mine_stand, "air")
        self.world.set((1, 62, 0), "stone")
        self.strategy.mine_exit.record(move(mine_stand, "下矿", purpose="mine_descent"), entrance, entrance)
        snap = self.snapshot(pos=stand_position(entrance))

        action = await gravel(self.route, snap, {}, Counter())

        self.assertEqual((action.name, action.evidence), ("move_to", (-2, 64, 0)))
        self.assertEqual(self.route.state["gravel_search"]["heading"], [-1, 0])

    async def test_surface_search_resumes_legacy_gravel_checkpoint(self):
        snap = self.snapshot()
        self.route.state.update(gravel_heading=[0, 1], gravel_scout_goal=[3, 64, 4])
        await self.route.save()

        resumed = AchievementRoute(self.strategy, self.journal)
        await resumed.load()
        resumed.enter(snap)

        self.assertEqual(resumed.state["gravel_search"], {"heading": [0, 1], "goal": [3, 64, 4]})
        self.assertNotIn("gravel_heading", resumed.state)
        self.assertNotIn("gravel_scout_goal", resumed.state)

    async def test_carried_gravel_moves_to_dry_ground_instead_of_seeking_natural_gravel(self):
        home, dry_stand, natural = (0, 64, 0), (2, 64, 0), (0, 64, -6)
        for x in range(-3, 3):
            for z in range(-3, 4):
                if x < 0 or z != 0:
                    self.world.set((x, 63, z), "water")
                    self.world.set((x, 64, z), "water")
        self.world.set(natural, "gravel")
        self.route.hits = AsyncMock(return_value=[("gravel", natural)])
        snap = self.snapshot(pos=stand_position(home))
        bag = Counter(gravel=4)

        action = await first_round_trip(self.route, snap, {}, bag, set(), {})
        self.assertEqual((action.name, action.evidence), ("move_to", dry_stand))
        self.assertNotIn("gravel_work", self.route.state)

        snap = self.snapshot(pos=stand_position(dry_stand))
        action = await first_round_trip(self.route, snap, {}, bag, set(), {})
        self.assertEqual((action.name, action.args["item"]), ("place", "gravel"))
        self.assertTrue(await self.route.precheck(action, snap))
        self.route.hits.assert_not_awaited()

    async def test_full_achievement_inventory_frees_a_slot_before_recovering_a_drop(self):
        snap = self.snapshot()
        surplus = {"name": "cobbled_deepslate", "count": 64}
        gravel_stack = {"name": "gravel", "count": 4}
        iron = {"name": "iron_ingot", "count": 1}
        items = [surplus, surplus, surplus, gravel_stack, iron]
        self.strategy.recover_mined_drops = AsyncMock(return_value=(
            Action("move_to", {}, "拾取燧石", "gain", "flint"), False))

        choices = await self.strategy.candidates(
            snap, {"empty_slots": 0, "items": items}, set(), {}, achievement_route=self.route)
        action = choices[0].action
        self.assertEqual((action.name, action.verify), ("drop", "spend"))
        self.assertEqual(action.args, {"item": "cobbled_deepslate", "count": 128})
        self.strategy.recover_mined_drops.assert_not_awaited()

        choices = await self.strategy.candidates(
            snap, {"empty_slots": 2, "items": items[2:]}, set(), {}, achievement_route=self.route)
        self.assertEqual((choices[0].action.name, choices[0].action.item), ("move_to", "flint"))

    async def test_inventory_cleanup_continues_after_taking_out_the_first_stack(self):
        snap = self.snapshot()
        bag = Counter(rotten_flesh=3, redstone=13, raw_copper=4, copper_ingot=3, redstone_ore=1,
                      deepslate_copper_ore=1, cobblestone=65, andesite=31, dirt=32, granite=64,
                      iron_boots=1, feather=3, glow_ink_sac=1, bone=1, string=1,
                      raw_iron=4, gold_ore=1, lapis_lazuli=10, diamond=2)
        inventory = {"empty_slots": 1, "armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
        self.assertIsNone(self.strategy.inventory_cleanup_candidate(snap, inventory, bag))
        inventory["empty_slots"] = 0
        expected = [("rotten_flesh", 3), ("redstone", 13), ("raw_copper", 4), ("copper_ingot", 3),
                    ("deepslate_copper_ore", 1), ("redstone_ore", 1), ("cobblestone", 1),
                    ("andesite", 31), ("iron_boots", 1)]
        for item, amount in expected:
            action = self.strategy.inventory_cleanup_candidate(snap, inventory, bag).action
            self.assertEqual(action.args, {"item": item, "count": amount})
            bag[item] -= amount
            self.strategy.record_inventory_cleanup(action)
            inventory["empty_slots"] = 1
            bag["spider_eye"] = 1
        self.assertIsNone(self.strategy.inventory_cleanup_candidate(snap, inventory, bag))

    async def test_inventory_cleanup_respects_item_goals_armor_and_cooldowns(self):
        snap = self.snapshot()
        bag = Counter(cobblestone=76, raw_copper=7, iron_boots=1, rotten_flesh=1)
        inventory = {"empty_slots": 0, "armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR[:-1]}}
        self.probe.defer("drop", "rotten_flesh")
        self.assertIsNone(self.strategy.inventory_cleanup_candidate(
            snap, inventory, bag, protected_goals=("@stone", "raw_copper")))
        inventory["armor"]["feet"] = {"name": "diamond_boots"}
        action = self.strategy.inventory_cleanup_candidate(
            snap, inventory, bag, protected_goals=("@stone", "raw_copper")).action
        self.assertEqual(action.args, {"item": "iron_boots", "count": 1})

    async def test_inventory_cleanup_discards_wood_and_stone_only_after_their_replacements(self):
        snap = self.snapshot()
        cases = (
            ({"held": {"name": "copper_pickaxe"}}, {}, []),
            ({}, {"iron_pickaxe": 1}, [("wooden_pickaxe", 2)]),
            ({"offhand": {"name": "diamond_pickaxe"}}, {}, []),
            ({"held": {"name": "netherite_pickaxe"}}, {}, [("wooden_pickaxe", 2), ("stone_pickaxe", 1)]),
        )
        for equipment, replacements, expected in cases:
            with self.subTest(equipment=equipment, replacements=replacements):
                inventory = {"empty_slots": 0, **equipment}
                bag = Counter(wooden_pickaxe=2, stone_pickaxe=1, golden_pickaxe=1, **replacements)
                for item, count in expected:
                    action = self.strategy.inventory_cleanup_candidate(snap, inventory, bag).action
                    self.assertEqual(action.args, {"item": item, "count": count})
                    bag[item] -= count
                    inventory["empty_slots"] += count
                    self.strategy.record_inventory_cleanup(action)
                self.assertIsNone(self.strategy.inventory_cleanup_candidate(snap, inventory, bag))

    async def test_inventory_cleanup_defers_stone_pickaxe_while_the_route_needs_the_advancement(self):
        snap = self.snapshot()
        inventory = {"empty_slots": 0, "items": [
            {"name": "stone_pickaxe", "count": 1}, {"name": "diamond_pickaxe", "count": 1},
        ]}
        pickup = Action("move_to", {}, "拾取燧石", "gain", "flint")
        self.strategy.recover_mined_drops = AsyncMock(return_value=(pickup, False))
        choices = await self.strategy.candidates(snap, inventory, set(), {}, achievement_route=self.route)
        self.assertEqual(choices[0].action, pickup)
        choices = await self.strategy.candidates(snap, inventory, {UPGRADE_TOOLS}, {}, achievement_route=self.route)
        self.assertEqual(choices[0].action.args, {"item": "stone_pickaxe", "count": 1})

    async def test_gravel_placement_uses_ice_and_replaces_only_a_thin_snow_layer(self):
        snap = self.snapshot()
        self.strategy.work_block_reachable = Strategy.work_block_reachable.__get__(self.strategy)
        target = (1, 64, 0)
        self.world.set((1, 63, 0), "ice")
        probe = self.probe
        for floor in ("ice", "packed_ice", "blue_ice", "grass_block"):
            self.world.set((1, 63, 0), floor)
            for layers, allowed in ((1, True), (2, False)):
                with self.subTest(floor=floor, layers=layers):
                    self.world.set(target, "snow", layers=layers)
                    probe.invalidate()
                    action = await place(self.route, snap, target, "gravel", nearby=True)
                    self.assertEqual(action is not None, allowed)
                    if action:
                        self.assertTrue(await self.route.precheck(action, snap))

    async def test_gravel_placement_rechecks_its_floor(self):
        snap = self.snapshot()
        action = await gravel(self.route, snap, {}, Counter(gravel=1))
        x, y, z = action.evidence
        self.world.set((x, y - 1, z), "air")
        self.world.set((x * 2, y, z * 2), "stone")
        self.assertFalse(await self.route.precheck(action, snap))

    async def test_stage_six_uses_lapis_inventory_before_obsidian(self):
        snap = self.snapshot()
        self.route.state["stage"] = 5
        inventory = {"armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR},
                     "offhand": {"name": "shield"}}
        bag = Counter(iron_pickaxe=1, diamond_pickaxe=2, diamond_sword=1, diamond=2, bucket=2,
                      lapis_lazuli=1)
        obsidian = Action("dig", {}, "采黑曜石", "break_block", "obsidian", block="obsidian")
        self.strategy.gather = AsyncMock()
        with patch("mc_harness.achievement_route.liquids", new=AsyncMock(return_value=obsidian)) as liquids_plan:
            choices = await self.route.candidates(snap, inventory, bag, {LAVA_BUCKET}, {}, 600)
            self.assertEqual(choices[0][1], obsidian)
            self.assertEqual(self.route.state["stage"], 6)
            self.strategy.gather.assert_not_awaited()
            self.strategy.need.assert_not_awaited()
            liquids_plan.assert_awaited_once()

            liquids_plan.reset_mock()
            bag["lapis_lazuli"] = 0
            pickup = Action("move_to", {}, "拾取青金石", "gain", "lapis_lazuli")
            self.strategy.need.side_effect = None
            self.strategy.need.return_value = pickup
            choices = await self.route.candidates(snap, inventory, bag, {LAVA_BUCKET}, {}, 600)
            self.assertEqual(choices[0][1], pickup)
            self.strategy.need.assert_awaited_once_with(snap, inventory, bag, "lapis_lazuli", 1)
            liquids_plan.assert_not_awaited()

            retreat = Action("move_to", {}, "沿已走過的礦道找礦", "move", evidence=(0, 65, 0))
            self.strategy.need.return_value = None
            self.route.scout = AsyncMock(return_value=retreat)
            choices = await self.route.candidates(snap, inventory, bag, {LAVA_BUCKET}, {}, 600)
            self.assertEqual(choices[0][1], retreat)
            self.route.scout.assert_awaited_once_with(snap, surface=True, inventory=inventory, bag=bag)
            liquids_plan.assert_not_awaited()

    async def test_stage_six_waits_for_fourteen_obsidian_before_starting_portal(self):
        snap = self.snapshot()
        self.route.state.update(stage=6, lapis_mined_for_obsidian=True)
        inventory = {"armor": {slot: {"name": item} for slot, _, item in DIAMOND_ARMOR}}
        bag = Counter(obsidian=13, bucket=1, diamond_pickaxe=1, diamond_sword=1, lapis_lazuli=1)
        self.route.search_mine_for_lava = AsyncMock(return_value=None)
        with patch("mc_harness.achievement_route.first_round_trip", new=AsyncMock(return_value=None)) as trip:
            await self.route.candidates(snap, inventory, bag, {LAVA_BUCKET}, {}, 600)
            self.assertEqual(self.route.state["stage"], 6)
            trip.assert_not_awaited()

            bag["obsidian"] = 14
            await self.route.candidates(snap, inventory, bag, {LAVA_BUCKET}, {}, 600)
            self.assertEqual(self.route.state["stage"], 7)
            trip.assert_awaited_once()

    async def test_obsidian_first_returns_water_to_the_source_to_free_the_bucket(self):
        snap = self.snapshot()
        source = (2, 64, 0)
        self.route.state["obsidian_water_source"] = list(source)
        bag = Counter(water_bucket=1, diamond_pickaxe=1, obsidian=14)
        action = await liquids(self.route, snap, {}, bag, set(), opportunistic=False)
        self.assertEqual((action.name, action.item, action.args["item"], action.evidence),
                         ("interact", "bucket", "water_bucket", source))
        await self.route.note_confirmed(action)
        self.assertNotIn("water_poured_at", self.route.state)

    async def test_portal_frame_and_checkpointed_dimension_transitions(self):
        snap = self.snapshot()
        bag = Counter(obsidian=14, cobblestone=4, flint_and_steel=1, diamond_pickaxe=1)
        self.route.state["stage"] = 7
        self.strategy.mine_exit.protected.add((1, 64, 0))
        for _ in range(14):
            action = await build_portal(self.route, snap, {}, bag)
            self.assertEqual(action.name, "place")
            self.assertTrue(await self.route.precheck(action, snap))
            self.world.set(action.evidence, action.item)
            self.probe.invalidate(action.evidence)
            bag[action.item] -= 1
        action = await build_portal(self.route, snap, {}, bag)
        self.assertEqual((action.name, action.args["item"]), ("interact", "flint_and_steel"))
        self.assertEqual(bag["obsidian"], 4)
        site = self.route.state["portal_sites"]["overworld"]
        self.assertNotEqual(site["ramp"], [1, 64, 0])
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

    async def test_portal_builds_under_a_roof_on_ice_with_thin_snow(self):
        for x in range(-7, 8):
            for z in range(-7, 8):
                self.world.set((x, 63, z), "ice")
                self.world.set((x, 64, z), "snow", layers=1)
                self.world.set((x, 70, z), "stone")
        observer = Observer(self.world)
        observer.publish({"ready": True, "alive": True, "on_ground": True, "dimension": "overworld",
                          "pos": (0.5, 64, 0.5)})
        snap = observer.latest
        self.probe.enter(snap)
        self.route.enter(snap)
        self.strategy.work_block_reachable = Strategy.work_block_reachable.__get__(self.strategy)
        self.strategy.move_toward = Strategy.move_toward.__get__(self.strategy)
        executor = Executor(self.world, observer, self.probe, self.journal, self.strategy,
                            achievement_route=self.route)
        bag = Counter(obsidian=14, cobblestone=4, flint_and_steel=1)
        removed = set()
        interior_snow = None

        for _ in range(48):
            action = await build_portal(self.route, snap, {}, bag)
            self.assertIsNotNone(action)
            self.assertTrue(await executor.precheck(action, snap), action)
            point = action.evidence
            if action.name == "move_to":
                observer.publish({**snap.status, "pos": stand_position(point)})
                snap = observer.latest
            elif action.name == "dig":
                self.assertEqual(action.block, "snow")
                if not removed:
                    self.world.set(point, "snow", layers=2)
                    self.probe.invalidate(point)
                    self.assertFalse(await executor.precheck(action, snap))
                self.world.set(point, "air")
                self.probe.invalidate(point)
                removed.add(point)
            elif action.name == "place":
                self.world.set(point, action.item)
                self.probe.invalidate(point)
                bag[action.item] -= 1
                if action.item == "obsidian" and interior_snow is None:
                    x, y, z = point
                    interior_snow = x, y + 1, z
                    self.world.set(interior_snow, "snow", layers=1)
                    self.probe.invalidate(interior_snow)
            else:
                self.assertEqual((action.name, action.args["item"]), ("interact", "flint_and_steel"))
                break
        else:
            self.fail("The portal did not reach ignition")

        site = self.route.state["portal_sites"]["overworld"]
        frame, inside, _ = portal_layout(tuple(site["base"]), site["axis"])
        self.assertTrue(set(frame[:2]).issubset(removed))
        self.assertIn(interior_snow, inside)
        self.assertIn(interior_snow, removed)
        self.assertEqual(bag["obsidian"], 4)
        x, _, z = site["base"]
        self.assertEqual(self.world.blocks[(x, 70, z)]["name"], "stone")
        for point in inside:
            self.world.set(point, "nether_portal", axis=site["axis"])
            self.probe.invalidate(point)
        await build_portal(self.route, snap, {}, bag)
        self.assertTrue(self.route.state["portals"]["overworld"]["valid"])

    async def test_nether_portal_round_trip_leaves_and_reenters_from_a_lower_floor_surface(self):
        portal, stand = (34, 69, 25), (34, 69, 26)
        for point in (portal, (35, 69, 25), (34, 70, 25), (35, 70, 25)):
            self.world.set(point, "nether_portal", axis="x")
        self.world.set((33, 69, 25), "obsidian")
        self.world.set((34, 68, 25), "obsidian")
        self.world.set((34, 68, 24), "soul_sand")
        self.world.set((34, 68, 26), "soul_sand")
        snap = self.snapshot("nether", stand_position(portal))
        self.route.state["stage"] = 7
        self.route.state["portals"]["nether"] = {"pos": list(portal), "valid": True}

        action = await first_round_trip(self.route, snap, {}, Counter(), set(), {})
        self.assertEqual((action.name, action.verify, action.evidence), ("control", "route_portal_exit", stand))
        self.assertTrue(await self.route.precheck(action, snap))
        landed = (34.5, 68.9, 26.5)
        observer = SimpleNamespace(status_after=AsyncMock(return_value={"pos": landed, "on_ground": True}))
        self.assertTrue(await self.route.verify(action, {}, {}, snap, observer, 1.0))

        snap = self.snapshot("nether", landed)
        self.assertIsNone(await first_round_trip(self.route, snap, {}, Counter(), set(), {}))
        self.assertNotIn("portal_exiting", self.route.state)
        self.route.state["portal_clear_after"] = time.time() - 1
        action = await first_round_trip(self.route, snap, {}, Counter(), set(), {})
        self.assertEqual((action.name, action.verify, action.evidence), ("control", "route_crossing", portal))
        self.assertTrue(await self.route.precheck(action, snap))

    async def test_nether_portal_can_exit_onto_nylium_and_roots(self):
        portal, stand = (-9, 34, 1), (-8, 34, 1)
        for point in (portal, (-9, 34, 2), (-9, 35, 1), (-9, 35, 2)):
            self.world.set(point, "nether_portal", axis="z")
        self.world.set((-9, 33, 1), "obsidian")
        self.world.set((-9, 33, 2), "obsidian")
        snap = self.snapshot("nether", stand_position(portal))
        self.route.state.update(stage=7, portals={"nether": {"pos": list(portal), "valid": True}})
        self.strategy.move_toward = Strategy.move_toward.__get__(self.strategy)

        for floor, cover in (("crimson_nylium", "air"), ("netherrack", "crimson_roots"),
                             ("crimson_nylium", "crimson_roots"), ("warped_nylium", "nether_sprouts")):
            with self.subTest(floor=floor, cover=cover):
                self.world.set((-8, 33, 1), floor)
                self.world.set(stand, cover)
                self.probe.invalidate()

                action = await first_round_trip(self.route, snap, {}, Counter(), set(), {})

                self.assertIsNotNone(action, self.strategy.blocked_reason)
                self.assertEqual((action.name, action.evidence), ("move_to", stand))

    async def test_portal_top_repositions_when_the_bot_is_directly_below_it(self):
        snap = self.snapshot()
        top = (0, 67, 0)
        next_stand = (1, 64, 0)
        move = Action("move_to", {}, "step aside", "move", evidence=next_stand)
        self.strategy.resource_route = AsyncMock(return_value=move)

        self.assertEqual(await place(self.route, snap, top, "obsidian", "route_portal_frame"), move)
        _, target, stands, _ = self.strategy.resource_route.await_args.args
        self.assertEqual(target, top)
        self.assertIn(next_stand, stands)
        self.assertTrue(all(stand[::2] != top[::2] for stand in stands))

    async def test_portal_approach_targets_a_stand_that_can_enter(self):
        snap = self.snapshot()
        portal, stand = (4, 65, 0), (3, 65, 0)
        self.world.set(portal, "nether_portal", axis="z")
        self.world.set((4, 64, 0), "obsidian")
        self.world.set((3, 64, 0), "stone")
        self.route.state["portals"]["overworld"] = {"pos": list(portal), "valid": True}
        action = await portal_travel(self.route, snap, "nether", "first_enter")
        self.assertEqual(action.route["goal"], stand)
        self.assertEqual([args["types"] for name, args in self.world.calls if name == "find_blocks"],
                         [["nether_portal"]])

        snap = self.snapshot(pos=(3.5, 65, .5))
        self.route.state["portal_exiting"] = "overworld"
        self.assertIsNone(await portal_travel(self.route, snap, "nether", "first_enter"))
        self.route.state["portal_clear_after"] = time.time() - 1
        crossing = await portal_travel(self.route, snap, "nether", "first_enter")
        self.assertEqual((crossing.name, crossing.evidence), ("control", portal))

    async def test_distant_portal_uses_move_to_then_falls_back_after_no_path(self):
        observer = Observer(self.world)
        observer.publish({"pos": (0.5, 64, 0.5), "dimension": "overworld", "on_ground": True,
                          "move_to_require_full_path": True})
        snap = observer.latest
        self.probe.enter(snap)
        self.route.enter(snap)
        portal, stand = (84, 65, 0), (83, 65, 0)
        self.world.set(portal, "nether_portal", axis="z")
        self.world.set((84, 64, 0), "obsidian")
        self.world.set((83, 64, 0), "stone")
        self.route.state["portals"]["overworld"] = {"pos": list(portal), "valid": True}
        self.route.hits = AsyncMock(return_value=[])

        with patch("mc_harness.strategy.find_walk_route", new_callable=AsyncMock, return_value=None) as segmented:
            action = await portal_travel(self.route, snap, "nether", "nether_enter")
            self.assertEqual((action.name, action.evidence, action.route["kind"]), ("move_to", stand, "pathfinder"))
            self.assertTrue(action.args["require_full_path"])
            self.assertFalse(action.args["allow_partial"])
            segmented.assert_not_awaited()

            executor = Executor(self.world, observer, self.probe, self.journal, self.strategy)
            self.assertTrue(await executor.precheck(action, snap))
            await executor.reject_route(action, "path_not_found", 30)
            self.strategy.note_navigation_failure(action, snap.pos, "path_not_found")
            self.assertIsNone(self.strategy.climb_target)
            self.assertIsNone(await portal_travel(self.route, snap, "nether", "nether_enter"))
            segmented.assert_awaited_once()

    async def test_known_portal_uses_a_single_move_to_that_allows_swimming(self):
        home, bank, portal = (0, 63, 0), (5, 63, 0), (6, 63, 0)
        self.world.set(portal, "nether_portal", axis="z")
        self.world.set((6, 62, 0), "obsidian")
        observe_world = self.world.observe

        async def observe(name, args=None):
            if name == "get_block":
                point = tuple(args["pos"])
                if point in self.world.blocks:
                    return self.world.blocks[point]
                if point[1] == 62:
                    return {"name": "water" if 1 <= point[0] <= 4 else "stone"}
                return {"name": "air"}
            return await observe_world(name, args)

        self.world.observe = observe
        observer = Observer(self.world)
        observer.publish({"pos": stand_position(home), "dimension": "overworld", "on_ground": True,
                          "move_to_require_full_path": True, "move_to_path_corridor": True, "move_to_allow_water": True})
        snap = observer.latest
        self.probe.enter(snap)
        self.route.enter(snap)
        self.route.state["portals"]["overworld"] = {"pos": list(portal), "valid": True}

        action = await portal_travel(self.route, snap, "nether", "nether_enter")
        self.assertEqual((action.name, action.verify, action.route["kind"], action.evidence),
                         ("move_to", "move", "pathfinder", bank))
        self.assertTrue(action.args["allow_water"])
        self.assertNotIn("path_corridor", action.args)
        self.assertIsNone(self.strategy.surface_crossing)
        executor = Executor(self.world, observer, self.probe, self.journal, self.strategy)
        self.assertTrue(await executor.precheck(action, snap))

    async def test_fishing_aims_at_the_surface_with_water_in_front_of_the_target(self):
        snap = self.snapshot(pos=(3.7, 64, .5))
        self.world.set((4, 63, 0), "water", level=0)
        self.world.set((5, 63, 0), "water", level=0)
        action = await fish(self.route, snap, {}, Counter(fishing_rod=1), False)
        self.assertEqual(action.evidence, (5, 63, 0))
        self.assertEqual(action.args["target"], {"pos": [5.5, 64, .5]})

    async def test_fishing_walks_to_the_dry_block_next_to_water_before_casting(self):
        inland = self.snapshot(move_to_require_full_path=True, move_to_allow_water=True)
        for x in (4, 5):
            self.world.set((x, 62, 0), "water", level=0)
            self.world.set((x, 63, 0), "air")
        bag = Counter(fishing_rod=1)

        self.assertIsNone(await fish(self.route, inland, {}, bag, False))
        action = await fish(self.route, inland, {}, bag, False, proactive=True)
        self.assertEqual((action.name, action.route["goal"]), ("move_to", (3, 64, 0)))
        self.assertNotIn("allow_water", action.args)

        bank = self.snapshot(pos=stand_position(action.route["goal"]))
        action = await fish(self.route, bank, {}, bag, False)
        self.assertEqual((action.name, action.evidence), ("use_item", (5, 62, 0)))
        self.assertEqual(action.args["target"], {"pos": [5.5, 63, .5]})

    async def test_lodestone_confirms_server_advancement_without_inventory_delta(self):
        snap = self.snapshot()
        self.world.set((1, 64, 0), "lodestone")
        action = await lodestone(self.route, snap, {}, Counter(compass=1), False)
        observer = SimpleNamespace(latest=snap, usable=lambda _: True)
        self.assertFalse(await self.route.verify(action, {}, {"changed": False}, snap, observer, None))
        self.world.progress.append({"id": LODESTONE, "status": "completed"})
        self.assertTrue(await self.route.verify(action, {}, {"changed": False}, snap, observer, None))

    async def test_pour_requires_the_support_face_and_a_source_at_the_target(self):
        snap = self.snapshot()
        point = (2, 64, 0)
        action = await self.route.interact(snap, point, "air", "lava_bucket", "pour", "route_pour", expected="bucket")
        self.assertTrue(await self.route.precheck(action, snap))
        self.world.set((1, 65, 0), "stone")
        self.assertFalse(await self.route.precheck(action, snap))
        receipt = {"gained": {"bucket": 1}}
        self.assertFalse(await self.route.verify(action, {}, receipt, snap, None, None))
        self.world.set(point, "lava", level=0)
        self.assertTrue(await self.route.verify(action, {}, receipt, snap, None, None))

    async def test_pour_rejects_a_diagonal_between_two_solid_corners(self):
        snap = self.snapshot()
        point = (1, 63, 1)
        self.world.set(point, "air")
        self.world.set((1, 62, 1), "stone")
        self.world.set((1, 64, 0), "stone")
        self.world.set((0, 64, 1), "stone")
        self.assertFalse(await self.route.pour_reachable(snap, point))
        self.assertTrue(await self.route.pour_reachable(snap, point, origin=(1.5, 64, 2.5)))

    async def test_overworld_consults_once_per_round_and_advances_after_three_fresh_stalls(self):
        snap = self.snapshot()
        self.route.state["stage"] = 8
        self.route.scout = AsyncMock(return_value=None)
        self.route.nether = AsyncMock(return_value=[])
        self.route.overworld_advisor = AsyncMock(return_value=None)
        with patch("mc_harness.achievement_route.optional", AsyncMock(return_value=[])):
            for round_number in range(3):
                await self.route.overworld(snap, {}, Counter(), set(), {ENCHANT: 30}, 1000)
                work = self.route.state["overworld_work"]
                work["idle_until"] = 0.01
                await self.route.overworld(snap, {}, Counter(), set(), {ENCHANT: 30}, 1000)
                self.assertEqual(work["rounds"], round_number)
                self.assertEqual(self.route.overworld_advisor.await_count, round_number + 1)
                self.route.nether.assert_not_awaited()
                snap.revision += 1
                await self.route.overworld(snap, {}, Counter(), set(), {ENCHANT: 30}, 1000)
                self.assertEqual(work["rounds"], round_number + 1)
        self.assertEqual(self.route.state["stage"], 9)
        self.route.nether.assert_awaited_once()
        checkpoint = await self.journal.achievement_checkpoint()
        self.assertEqual(checkpoint["overworld_exit"]["missing"], [ENCHANT])

    async def test_overworld_prerequisite_progress_breaks_the_streak(self):
        snap = self.snapshot()
        self.route.state["stage"] = 8
        self.route.scout = AsyncMock(return_value=None)
        self.route.nether = AsyncMock(return_value=[])
        scores = {ENCHANT: 30}
        with patch("mc_harness.achievement_route.optional", AsyncMock(return_value=[])):
            await self.route.overworld(snap, {}, Counter(), set(), scores, 1000)
            work = self.route.state["overworld_work"]
            work["idle_until"] = 0.01
            snap.revision += 1
            await self.route.overworld(snap, {}, Counter(), set(), scores, 1000)
            self.assertEqual(work["rounds"], 1)
            await self.route.overworld(snap, {}, Counter(), set(), scores, 1000)
            work["round"]["until"] = 0.01
            snap.revision += 1
            await self.route.overworld(snap, {}, Counter(lapis_lazuli=1), set(), scores, 1000)
        self.assertEqual(work["rounds"], 0)
        self.assertEqual(self.route.state["stage"], 8)

    async def test_overworld_only_skips_an_explicitly_unavailable_missing_advancement(self):
        snap = self.snapshot()
        self.route.state["stage"] = 8
        self.route.unavailable = {SLEEP: "场次禁用床"}
        self.route.nether = AsyncMock(return_value=[])
        await self.route.overworld(snap, {}, Counter(), {ENCHANT}, {ENCHANT: 30, SLEEP: 5}, 1000)
        self.assertEqual(self.route.state["stage"], 9)
        self.assertEqual(self.route.state["overworld_exit"]["unavailable"], self.route.unavailable)

    async def test_overworld_bucket_fish_does_not_hold_the_stage_gate(self):
        snap = self.snapshot()
        self.route.state["stage"] = 8
        self.route.nether = AsyncMock(return_value=[])
        self.route.overworld_advisor = AsyncMock()
        await self.route.overworld(snap, {}, Counter(), {PLANT}, {PLANT: 5, BUCKET_FISH: 15}, 1000)
        self.assertEqual(self.route.state["stage"], 9)
        self.assertEqual(self.route.state["overworld_exit"]["missing"], [])
        self.route.overworld_advisor.assert_not_awaited()

    async def test_overworld_can_till_and_plant_the_same_block_in_a_round(self):
        snap = self.snapshot()
        self.route.state["stage"] = 8
        point = (2, 64, 0)
        self.world.set(point, "dirt")
        bag = Counter(wheat_seeds=1, wooden_hoe=1)
        first = await self.route.overworld(snap, {}, bag, set(), {PLANT: 5}, 1000)
        self.assertEqual(first[0][1].args["item"], "wooden_hoe")
        self.world.set(point, "farmland")
        self.probe.invalidate()
        snap.revision += 1
        second = await self.route.overworld(snap, {}, bag, set(), {PLANT: 5}, 1000)
        self.assertEqual(second[0][1].args["item"], "wheat_seeds")

    async def test_stage_eight_can_prepare_a_bed_by_day_then_wake_after_sleeping(self):
        snap = self.snapshot(is_day=True)
        bed = await sleep(self.route, snap, False, {}, Counter(white_bed=1), proactive=True)
        self.assertEqual(bed.purpose, "route_bed")
        self.world.set(bed.evidence, "white_bed")
        snap.status["is_day"] = False
        action = await sleep(self.route, snap, False)
        self.assertEqual(action.verify, "route_sleep")
        self.route.note_receipt(action, {"slept": True}, snap)
        wake = await self.route.wake(snap)
        self.assertEqual((wake.verify, wake.args), ("route_wake", action.args))
        self.route.note_receipt(wake, {"woke": True}, snap)
        self.assertIsNone(await self.route.wake(snap))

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

    async def test_breaking_portal_frame_refreshes_cached_interior(self):
        snap = self.snapshot("nether")
        interior = (2, 65, 0)
        self.route.state["portals"]["nether"] = {"pos": list(interior), "valid": True}
        self.world.set(interior, "nether_portal", axis="z")
        self.assertEqual((await self.probe.block(snap, interior))["name"], "nether_portal")
        self.world.set(interior, "air")
        action = Action("dig", {"pos": [2, 64, 0]}, "dismantle", "dig", purpose="route_dismantle")
        await self.route.note_confirmed(action)
        self.assertEqual((await self.probe.block(snap, interior))["name"], "air")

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

    async def test_enchant_prefers_diamond_gear_and_skips_shields(self):
        snap = self.snapshot(xp_level=4)
        self.world.set((2, 64, 0), "enchanting_table")
        self.world.set((0, 64, 2), "anvil")
        shield = {"name": "shield", "count": 1}
        book = {"name": "enchanted_book", "count": 1, "enchantments": [{"name": "mending", "level": 1}]}
        iron = {"name": "iron_pickaxe", "count": 1}
        boots = {"name": "diamond_boots", "count": 1}
        diamond = {"name": "diamond_pickaxe", "count": 1}
        enchanted_diamond = {**diamond, "enchantments": [{"name": "efficiency", "level": 1}]}
        for items, expected in (([shield, book, iron, boots, diamond], "diamond_pickaxe"),
                                ([shield, book, iron, boots, enchanted_diamond], "diamond_boots"),
                                ([shield, book, iron, enchanted_diamond], "iron_pickaxe")):
            with self.subTest(expected=expected):
                action = await enchant(self.route, snap, {"items": items}, Counter(lapis_lazuli=1))
                self.assertEqual(action.block, "enchanting_table")
                self.assertEqual(action.args["ops"][0]["item"], expected)

        action = await enchant(self.route, snap, {"items": [shield, book]}, Counter(lapis_lazuli=1), proactive=True)
        self.assertEqual(action.item, "stone_pickaxe")

    async def test_enchant_retries_after_reaching_the_level_reported_by_the_table(self):
        snap = self.snapshot(xp_level=1)
        self.world.set((2, 64, 0), "enchanting_table")
        inventory = {"items": [{"name": "diamond_sword", "count": 1}]}
        bag = Counter(diamond_sword=1, lapis_lazuli=1)
        action = await enchant(self.route, snap, inventory, bag)
        active = {"until": time.time() + 25, "attempted": [overworld_attempt(action)], "advised": False}
        self.route.state.update(stage=8, overworld_work={"round": active, "rounds": 0, "visited": [], "progress": {}})
        error = GameError("option_unavailable", details={"option": {"level_required": 2}})
        await self.route.note_enchant_requirement(action, snap, error)

        self.assertEqual(active["attempted"], [])
        self.assertIsNone(await enchant(self.route, snap, inventory, bag))
        ready = self.snapshot(xp_level=2)
        choices = await self.route.overworld(ready, inventory, bag, set(), {ENCHANT: 30}, 200)
        self.assertEqual(choices[0][1], action)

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
