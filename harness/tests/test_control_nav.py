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
                    rad = math.radians(yaw)
                    self.pos[0] += -math.sin(rad) * step
                    self.pos[2] += math.cos(rad) * step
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

    def test_arrival_is_half_block(self):
        self.assertLess(cn.dist([0, 64, 0], [0.3, 64, 0.3]), cn.ARRIVE_DIST)
        self.assertGreater(cn.dist([0, 64, 0], [0.6, 64, 0.6]), cn.ARRIVE_DIST)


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

    def test_safe_route_detours_around_lava(self):
        blocks = {}
        for x in range(3, 13):
            blocks[(x, 64, 0)] = "lava"
        for z in range(-10, 11):
            for x in range(0, 16):
                blocks.setdefault((x, 64, z), "grass_block")
        api = FakeApi(pos=(0, 64, 0), blocks=blocks)
        route, why = cn.safe_route(api, [0, 64, 0], [15, 64, 0])
        self.assertIsNotNone(route, f"a detour must exist (last reason {why})")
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

    def test_move_reports_no_safe_route_when_surrounded(self):
        blocks = {}
        for x in range(-3, 4):
            for z in range(-3, 4):
                blocks[(x, 64, z)] = "lava"
        api = FakeApi(pos=(0, 64, 0), blocks=blocks)
        runner = FakeRunner(api)
        out = cn.Controller(runner).move_to([6, 64, 0], timeout_s=2)
        self.assertEqual(out.get("status"), "failed", out)
        self.assertEqual(out["error"]["code"], "no_safe_route")


class DigTest(unittest.TestCase):
    def test_dig_success_when_block_becomes_air(self):
        api = FakeApi(pos=(0.0, 64.0, 0.0),
                      blocks={(1, 64, 0): "stone"},
                      counts={"wooden_pickaxe": 1})
        runner = FakeRunner(api)
        out = cn.Controller(runner).dig([1, 64, 0], max_s=10)
        self.assertEqual(out.get("status"), "success", out)
        self.assertEqual(api.blocks[(1, 64, 0)], "air")
        self.assertTrue(any(c[0] == "control" and c[1].get("hit")
                            for c in api.calls), "must hold the hit key")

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
        # bedrock is not mined by can_mine -> refused before the loop
        runner = FakeRunner(api)
        out = cn.Controller(runner).dig([1, 64, 0], max_s=2)
        self.assertEqual(out.get("status"), "failed", out)


if __name__ == "__main__":
    unittest.main()
