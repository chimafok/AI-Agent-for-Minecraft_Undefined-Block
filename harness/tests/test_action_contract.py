"""Framework contract tests: every action must return {status, result, error}.

The class of bug we are eliminating: an action (or a composite helper) returns
None or {status: None}, the engine records an empty outcome, and the failure
handler then sees "unknown error" - a real bug surfaces as a mystery instead of
a clear failure.  This test enumerates every action with a fake API and checks
the contract, so the same class cannot come back silently.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "harness"))

from mcagent.modules.api_action import ActionRunner  # noqa: E402


class FakeApi:
    """Minimal API: reads succeed with safe defaults, actions report ok."""

    def __init__(self):
        self.calls = []

    def observe(self, name, args=None):
        self.calls.append((name, args))
        if name == "status":
            return {"pos": [0, 64, 0], "yaw": 0.0, "health": 20, "food": 20,
                    "feet": "stone", "head": "air", "biome": "plains",
                    "on_ground": True}
        if name == "inventory":
            return {"counts": {"wooden_pickaxe": 1, "oak_log": 8,
                               "stick": 4, "crafting_table": 1,
                               "cobblestone": 12, "bread": 2},
                    "items": []}
        if name == "get_block":
            return {"name": "stone"}
        if name == "find_blocks":
            return {"blocks": [{"name": "stone", "pos": [0, 63, 0],
                                "dist": 1.0}]}
        if name == "events":
            return {"events": [], "last_seq": 0}
        return {}

    def act(self, name, args=None):
        self.calls.append((name, args))
        return {"ok": True}

    def close(self):
        pass


class ActionContractTest(unittest.TestCase):
    """Every entry in the dispatch table must satisfy the return contract."""

    def _runner(self):
        return ActionRunner(FakeApi())

    def assert_contract(self, outcome, label):
        self.assertIsInstance(outcome, dict,
                              f"{label} returned {type(outcome).__name__}")
        self.assertIn("status", outcome, f"{label} has no status")
        self.assertIsNotNone(outcome.get("status"),
                             f"{label} returned status=None")
        self.assertIn(outcome["status"], ("success", "failed"),
                      f"{label} returned status={outcome['status']!r}")
        if outcome["status"] == "failed":
            self.assertIsInstance(outcome.get("error"), dict,
                                  f"{label} failed without an error dict")
            self.assertTrue(outcome["error"].get("code"),
                            f"{label} failed without an error code")

    def test_recurring_actions(self):
        cases = [
            ("dig", {"pos": [0, 63, 0], "collect": True}),
            ("place", {"item": "cobblestone", "pos": [1, 64, 0]}),
            ("move_to", {"pos": [2, 64, 2], "range": 1}),
            ("tunnel", {"strategy": "straight", "length": 1}),
            ("descend", {"target_y": 60, "max_steps": 1}),
            ("craft", {"item": "stick", "count": 4}),
            ("smelt", {"item": "raw_iron"}),
            ("attack", {"entity_id": 1}),
            ("interact", {"pos": [0, 63, 0]}),
            ("equip", {"item": "wooden_pickaxe"}),
            ("use_item", {"item": "bread"}),
            ("eat", {}),
            ("bunker", {"pos": [0, 64, 0], "depth": 1}),
            ("craft_manual", {"item": "wooden_pickaxe",
                              "table_pos": [1, 64, 0]}),
        ]
        for action, args in cases:
            with self.subTest(action=action):
                outcome = self._runner().execute(action, args)
                self.assert_contract(outcome, action)

    def test_unknown_action(self):
        outcome = self._runner().execute("definitely_not_an_action", {})
        self.assert_contract(outcome, "unknown-action")


if __name__ == "__main__":
    unittest.main()
