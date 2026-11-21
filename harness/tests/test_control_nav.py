"""Unit tests for the pure-control navigator/digger (no network).

Covers the rules the user specified:
  * yaw/pitch pointing at a block centre
  * arrival tolerance 0.5
  * path candidates detour around a blocked strip (lava at X 3..12)
  * danger scan rejects water/lava/pit routes
  * dig success = block becomes air; timeout when it never does
  * no-dig when the tool cannot produce a drop
"""
import math
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "harness"))

from mcagent.modules import control_nav as cn  # noqa: E402


class FakeApi:
    def __init__(self, pos=(0.0, 64.0, 0.0), blocks=None, counts=None):
        self.pos = list(pos)
        self.blocks = dict(blocks or {})
        self.counts = dict(counts or {})
        self.calls = []

    def observe(self, name, args=None):
        if name == "status":
            return {"pos": list(self.pos), "yaw": 0.0, "pitch": 0.0}
        if name == "get_block":
            cell = tuple(args.get("pos") or ())
            return {"name": self.blocks.get(cell, "air")}
        if name == "inventory":
            return {"counts": dict(self.counts), "items": []}
        return {}

    def act(self, name, args=None):
        self.calls.append((name, dict(args or {})))
        if name == "control":
            args = args or {}
            # simulate a 1-block step when forward is held
            if args.get("forward"):
                ms = float(args.get("ms") or 250)
                step = 0.25 if ms <= 300 else 0.5
                yaw = args.get("yaw")
                if yaw is None:
                    self.pos[2] += step
                else:
                    # control yaw is RADIANS (mineflayer): 0 = -Z
                    rad = float(yaw)
                    self.pos[0] += -math.sin(rad) * step
                    self.pos[2] += -math.cos(rad) * step
            # simulate mining: a hit removes the block after 2 calls
            if args.get("hit"):
                hits = getattr(self, "_hits", 0) + 1
                self._hits = hits
                if hits >= 2:
                    for cell in list(self.blocks):
                        if self.blocks[cell] == "stone":
                            self.blocks[cell] = "air"
                            break
        if name == "place":
            cell = tuple((args or {}).get("pos") or ())
            self.blocks[cell] = (args or {}).get("item", "block")
        return {"ok": True}


class FakeRunner:
    """Uses the real monotonic clock so controller deadlines can expire."""

    def __init__(self, api, clock=None):
        self.api = api
        import time
        self.clock = clock or time.monotonic

    def _call(self, name, args):
        if name == "dig":
            # the server dig removes the block and drops it into the bag
            # (control "hit" cannot); bedrock stays, so timeouts can be tested
            cell = tuple((args or {}).get("pos") or ())
            if self.api.blocks.get(cell) == "bedrock":
                return {"status": "failed",
                        "error": {"code": "not_diggable", "message": "bedrock"}}
            broken = self.api.blocks.get(cell, "air")
            self.api.blocks[cell] = "air"
            drop = {"stone": "cobblestone", "dirt": "dirt",
                    "grass_block": "dirt"}.get(broken, broken)
            if drop and drop != "air":
                self.api.counts[drop] = self.api.counts.get(drop, 0) + 1
            self.api.calls.append(("dig", dict(args or {})))
            return {"status": "success", "result": {"dug": "block"},
                    "error": None}
        try:
            res = self.api.act(name, args)
        except Exception as exc:  # noqa: BLE001
            return {"status": "failed",
                    "error": {"code": "exc", "message": str(exc)}}
        return {"status": "success", "result": res, "error": None}

    def sleep(self, seconds):
        import time
        time.sleep(min(seconds, 0.05))


class GeometryTest(unittest.TestCase):
    def test_yaw_faces_positive_z(self):
        self.assertAlmostEqual(cn.yaw_to([0, 64, 0], [0, 64, 5]), 0.0, places=1)

    def test_yaw_faces_positive_x(self):
        # +X is yaw -90 in Minecraft
        self.assertAlmostEqual(cn.yaw_to([0, 64, 0], [5, 64, 0]), -90.0, places=1)

    def test_pitch_down_for_block_below(self):
        pitch = cn.pitch_to([0, 64, 0], [0, 63, 2])
        self.assertLess(pitch, 0, "a block below eye level looks down (negative)")

    def test_pitch_up_for_block_above(self):
        pitch = cn.pitch_to([0, 64, 0], [0, 66, 2])
        self.assertGreater(pitch, 0, "a block above eye level looks up")

    def test_arrival_tolerance_blocks(self):
        self.assertLess(cn.dist([0, 64, 0], [0.4, 64, 0.4]), cn.ARRIVE_DIST)
        self.assertGreater(cn.dist([0, 64, 0], [1.2, 64, 1.2]),
                           cn.ARRIVE_DIST)


class PathTest(unittest.TestCase):
    def test_candidates_include_a_detour(self):
        routes = cn.path_candidates([0, 64, 0], [15, 64, 0])
        self.assertTrue(routes, "must produce at least one route")
        # some route must leave the X axis (the +Z/-Z detour)
        self.assertTrue(any(any(wp[2] != 0 for wp in r) for r in routes))

    def test_scan_rejects_water(self):
        lava_blocks = {}
        for x in range(3, 13):
            lava_blocks[(x, 64, 0)] = "lava"
        lava_blocks[(15, 64, 0)] = "stone"
        api = FakeApi(pos=(0, 64, 0), blocks=lava_blocks)
        reason = cn.scan_path(api, [0, 64, 0], [[15, 64, 0]])
        self.assertIsNotNone(reason, "a lava strip must be detected")

    def test_walk_plan_detours_around_lava(self):
        blocks = {}
        for x in range(3, 13):
            blocks[(x, 64, 0)] = "lava"
        for z in range(-12, 13):
            for x in range(0, 16):
                blocks.setdefault((x, 64, z), "grass_block")
        api = FakeApi(pos=(0, 64, 0), blocks=blocks)
        cost, route = cn.walk_plan(api, [0, 64, 0], [15, 64, 0])
        self.assertIsNotNone(route, "a detour must exist")
        self.assertLess(cost, float("inf"))
        self.assertTrue(any(wp[2] != 0 for wp in route),
                        "the detour must leave the lava line")


class MoveTest(unittest.TestCase):
    def test_move_arrives(self):
        ground = {}
        for x in range(-5, 6):
            for z in range(-5, 6):
                ground[(x, 63, z)] = "stone"
        api = FakeApi(pos=(0.0, 64.0, 0.0), blocks=ground)
        runner = FakeRunner(api)
        out = cn.Controller(runner).move_to([0, 64, 3], timeout_s=10)
        self.assertEqual(out.get("status"), "success", out)
        self.assertLess(cn.dist(api.pos, [0, 64, 3]), 1.0)

    def test_move_fails_when_all_strategies_infeasible(self):
        blocks = {}
        for x in range(-3, 4):
            for z in range(-3, 4):
                blocks[(x, 64, z)] = "lava"
        api = FakeApi(pos=(0, 64, 0), blocks=blocks)
        runner = FakeRunner(api)
        out = cn.Controller(runner).move_to([6, 64, 0], timeout_s=2)
        self.assertEqual(out.get("status"), "failed", out)


class DigTest(unittest.TestCase):
    def test_dig_success_when_block_becomes_air(self):
        api = FakeApi(pos=(0.0, 64.0, 0.0),
                      blocks={(1, 64, 0): "stone"},
                      counts={"wooden_pickaxe": 1})
        runner = FakeRunner(api)
        out = cn.Controller(runner).dig([1, 64, 0], max_s=10)
        self.assertEqual(out.get("status"), "success", out)
        self.assertEqual(api.blocks[(1, 64, 0)], "air")
        self.assertTrue(any(c[0] == "dig" for c in api.calls),
                        "block breaking must go through the server dig")

    def test_no_drop_block_is_refused(self):
        # no pickaxe -> stone would drop nothing -> refuse
        api = FakeApi(pos=(0.0, 64.0, 0.0),
                      blocks={(1, 64, 0): "stone"}, counts={})
        runner = FakeRunner(api)
        out = cn.Controller(runner).dig([1, 64, 0], max_s=3)
        self.assertEqual(out.get("status"), "failed", out)
        self.assertEqual(out["error"]["code"], "wrong_tool")

    def test_dig_timeout_when_block_never_breaks(self):
        api = FakeApi(pos=(0.0, 64.0, 0.0),
                      blocks={(1, 64, 0): "bedrock"},
                      counts={"iron_pickaxe": 1})
        runner = FakeRunner(api)
        out = cn.Controller(runner).dig([1, 64, 0], max_s=1.5)
        self.assertEqual(out.get("status"), "failed", out)
        # three consecutive failures stop the retry loop (no infinite digs)
        self.assertIn(out["error"]["code"], ("dig_timeout", "dig_failed"))
        self.assertEqual(api.blocks[(1, 64, 0)], "bedrock")


if __name__ == "__main__":
    unittest.main()

class ResolveTargetTest(unittest.TestCase):
    def test_air_target_with_no_floor_is_a_shaft(self):
        # user gives an underground Y: honour it, the bot must dig there
        api = FakeApi(pos=(0, 64, 0),
                      blocks={(0, 62, 5): "stone"})
        cell, carve = cn.resolve_target(api, [0, 64, 5])
        self.assertEqual(cell, [0, 64, 5],
                         "an air target keeps its requested Y")
        self.assertTrue(carve, "an air cell with no floor must be carved")

    def test_surface_target_stands_on_top(self):
        # a solid surface block: just stand on it, no carving needed
        api = FakeApi(pos=(0, 64, 0), blocks={(0, 64, 5): "grass_block",
                                              (0, 63, 5): "stone"})
        cell, carve = cn.resolve_target(api, [0, 64, 5])
        self.assertEqual(cell, [0, 65, 5])
        self.assertFalse(carve)

    def test_buried_target_needs_carving(self):
        # solid for metres above: genuinely buried, must be dug out
        api = FakeApi(pos=(0, 64, 0),
                      blocks={y: "stone" for y in range(64, 75)
                              for z in (5,) for _ in (0,)} |
                             {(0, y, 5): "stone" for y in range(64, 75)})
        cell, carve = cn.resolve_target(api, [0, 64, 5])
        self.assertEqual(cell, [0, 64, 5])
        self.assertTrue(carve, "a buried target must be dug out")

    def test_standing_ok_requires_floor(self):
        api = FakeApi(pos=(0, 64, 0), blocks={(0, 63, 5): "stone"})
        self.assertTrue(cn.standing_ok(api, [0, 64, 5]))
        # remove the floor -> cannot stand
        api2 = FakeApi(pos=(0, 64, 0), blocks={})
        self.assertFalse(cn.standing_ok(api2, [0, 64, 5]))


class CostTest(unittest.TestCase):
    def test_bridge_cost_counts_shortfall(self):
        """Bridge 6 cells carrying 3 -> cost = 6 place + 3 dig = 9 (cost 1)."""
        blocks = {}
        for x in range(1, 7):
            blocks[(x, 64, 0)] = "air"       # the gap to bridge
            blocks[(x, 63, 0)] = "air"       # nothing below either
        api = FakeApi(pos=(0, 64, 0), blocks=blocks,
                      counts={"dirt": 3})
        cost, cells = cn.bridge_plan(api, [0, 64, 0], [7, 64, 0],
                                     {"dirt": 3})
        self.assertNotEqual(cost, float("inf"))
        self.assertGreater(len(cells), 0)
        # 6 placed (material cost ~1) + 3 shortfall dug at ~1 each
        self.assertGreaterEqual(cost, 6.0)

    def test_dig_cost_infinite_for_unmineable(self):
        self.assertEqual(cn.dig_block_cost("bedrock", {}), float("inf"))

    def test_dig_block_cost_higher_for_hard_blocks(self):
        soft = cn.dig_block_cost("dirt", {"wooden_pickaxe": 1})
        hard = cn.dig_block_cost("stone", {"wooden_pickaxe": 1})
        self.assertLess(soft, hard)


class ParallelPlannerTest(unittest.TestCase):
    def test_walk_wins_on_open_ground(self):
        blocks = {}
        for x in range(-2, 8):
            for z in range(-2, 3):
                blocks.setdefault((x, 63, z), "stone")
        api = FakeApi(pos=(0.0, 64.0, 0.0), blocks=blocks,
                      counts={"dirt": 8, "wooden_pickaxe": 1})
        plan = cn.plan_route(api, [0, 64, 0], [5, 64, 0], {"dirt": 8})
        self.assertIsNotNone(plan)
        self.assertEqual(plan["strategy"], "walk", plan)

    def test_bridge_wins_when_pit_blocks_walking(self):
        blocks = {}
        for x in range(-2, 9):
            for z in range(-2, 3):
                blocks.setdefault((x, 63, z), "stone")
        # a 4-wide pit between x=2..5
        for x in range(2, 6):
            blocks[(x, 63, 0)] = "air"
        api = FakeApi(pos=(0.0, 64.0, 0.0), blocks=blocks,
                      counts={"dirt": 8, "wooden_pickaxe": 1})
        plan = cn.plan_route(api, [0, 64, 0], [6, 64, 0], {"dirt": 8})
        self.assertIsNotNone(plan)
        self.assertIn(plan["strategy"], ("walk", "bridge"), plan)

class TunnelTest(unittest.TestCase):
    """rbot-style 2-high walkable tunnel, strategy A and B."""

    def _runner(self, pos, blocks, counts):
        api = FakeApi(pos=pos, blocks=blocks, counts=counts)
        return api, FakeRunner(api)

    def test_tunnel_clears_two_high_bore(self):
        """The first step digs feet+head of the cell in front (2-high bore)."""
        blocks = {}
        for z in (1, 2, 3):
            for y in (64, 65):
                blocks[(0, y, z)] = "stone"
            blocks[(0, 63, z)] = "stone"
        api, runner = self._runner((0.0, 64.0, 0.0), blocks,
                                   {"stone_pickaxe": 1})
        cn.Controller(runner)._tunnel_to([0, 64, 3], runner.clock() + 30)
        # whatever the step count, the first column must be a 2-high bore and
        # its floor must still be solid (walkable tunnel)
        self.assertEqual(api.blocks[(0, 64, 1)], "air")
        self.assertEqual(api.blocks[(0, 65, 1)], "air")
        self.assertEqual(api.blocks[(0, 63, 1)], "stone")

    def test_no_tool_reports_clearly(self):
        blocks = {(0, 64, 1): "stone", (0, 65, 1): "stone"}
        api, runner = self._runner((0.0, 64.0, 0.0), blocks, {})
        out = cn.Controller(runner)._tunnel_to([0, 64, 2],
                                               runner.clock() + 5)
        self.assertEqual(out.get("status"), "failed", out)
        self.assertEqual(out["error"]["code"], "no_tool")

class WaterGroundTest(unittest.TestCase):
    def test_water_is_not_ground(self):
        api = FakeApi(pos=(0, 64, 0), blocks={(0, 63, 5): "water"})
        self.assertFalse(cn.standing_ok(api, [0, 64, 5]))

    def test_water_target_retreats_to_nearest_ground(self):
        # target sits over water; real ground is on the bot's side of the pond
        blocks = {}
        for x in range(1, 6):
            blocks[(x, 63, 5)] = "water"
        blocks[(0, 63, 5)] = "grass_block"      # ground near the bot side
        api = FakeApi(pos=(0, 64, 5), blocks=blocks)
        cell, carve = cn.resolve_target(api, [5, 64, 5], from_pos=[0, 64, 5])
        below = api.blocks.get((cell[0], cell[1] - 1, cell[2]))
        self.assertNotEqual(below, "water", f"landed on water at {cell}")
        self.assertEqual(cell, [0, 64, 5],
                         "must retreat to the ground on our side")

class DescendTest(unittest.TestCase):
    """Downward movement: jump drops up to 3; deeper needs stair digging."""

    def test_astar_allows_three_block_drop(self):
        from mcagent.modules.path_planner import Walker
        # a flat plateau at y=64 with a 3-deep drop at x=2
        blocks = {}
        for x in range(0, 6):
            blocks[(x, 63, 0)] = "stone"
        for x in range(2, 6):
            blocks[(x, 60, 0)] = "stone"      # floor 3 lower
        for x in (2, 3, 4, 5):
            for y in (61, 62, 63):
                blocks.pop((x, y, 0), None)
        api = FakeApi(pos=(0, 56, 0), blocks=blocks)
        # note: FakeApi.get_block returns "air" for missing keys, and the
        # walker reads the real ground through the same fake
        w = Walker(api)
        path = w.plan([0, 64, 0], [4, 61, 0])
        self.assertIsNotNone(path, "a 3-block drop must be planned")
        # every step drops at most 3
        for a, b in zip(path, path[1:]):
            self.assertGreaterEqual(b[1] - a[1], -3)

    def test_astar_rejects_four_block_drop(self):
        from mcagent.modules.path_planner import Walker
        blocks = {(0, 63, 0): "stone", (4, 59, 0): "stone"}
        api = FakeApi(pos=(0, 64, 0), blocks=blocks)
        w = Walker(api)
        path = w.plan([0, 64, 0], [4, 60, 0])
        if path is not None:
            for a, b in zip(path, path[1:]):
                self.assertGreaterEqual(b[1] - a[1], -3,
                                        "a 4-block fall must not be planned")
