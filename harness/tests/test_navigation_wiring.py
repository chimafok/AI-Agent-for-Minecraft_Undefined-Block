"""Regression: a stalled move_to must run navigation._detour and retry.

navigation._detour was dead code for a long time: move_to failures went
straight to the failure policy, so nothing ever corrected the path.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "harness"))

from mcagent.api import MinecraftError          # noqa: E402
from mcagent.modules import api_action          # noqa: E402


class FakeApi:
    def __init__(self):
        self.calls = []

    def observe(self, name, args=None):
        if name == "status":
            return {"pos": [0, 64, 0], "yaw": 0.0}
        return {}

    def act(self, name, args=None):
        self.calls.append(name)
        if name == "move_to" and self.calls.count("move_to") <= 1:
            raise MinecraftError("stalled", "pathfinder made no progress")
        return {"ok": True}

    def close(self):
        pass


class NavigationWiringTest(unittest.TestCase):
    def setUp(self):
        # control_nav now owns move_to; this test pins the server-path detour
        import os
        os.environ["MC_AGENT_CONTROL_NAV"] = "0"

    def tearDown(self):
        import os
        os.environ.pop("MC_AGENT_CONTROL_NAV", None)

    def test_stalled_move_runs_detour_and_retries(self):
        api = FakeApi()
        runner = api_action.ActionRunner(api)
        out = runner.execute("move_to", {"pos": [2, 64, 0], "range": 1})
        self.assertEqual(out.get("status"), "success",
                         "the retry after detour should succeed")
        self.assertIn("control", api.calls,
                      "navigation._detour must be executed on a stall")
        self.assertGreaterEqual(api.calls.count("move_to"), 2,
                                "move_to must be retried after the detour")


if __name__ == "__main__":
    unittest.main()
