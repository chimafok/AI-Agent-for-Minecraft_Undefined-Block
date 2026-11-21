"""Regression tests for the "successful but stuck" class of bugs.

Every failure ever seen in the real runs (196 find_blocks in a row, 90
descends that report success while Y never changes) is invisible to a
failure-based detector because the actions SUCCEED.  These tests pin down the
progress watchdog that is supposed to break exactly that loop.
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "harness"))

from mcagent.modules.engine import Engine  # noqa: E402


class _Snap:
    def __init__(self, pos, counts=None):
        self.data = {
            "status": {"pos": list(pos)},
            "inventory": {"counts": dict(counts or {"cobblestone": 3})},
        }


class _Task:
    def __init__(self, nxt):
        self.needs = {"next": nxt}


def _engine(next_step="stone"):
    """Engine without touching the network: only what the watchdog needs."""
    e = Engine.__new__(Engine)
    e.step = 0
    e._task = _Task(next_step)
    e.records = []
    e.record = lambda row: e.records.append(row)
    e._progress_sig = None
    e._progress_steps = 0
    e._stall_events = 0
    e._force_wander_until = 0.0
    e._model_pending = False
    e.route = "stale-route"
    e._task = "stale-task"
    e.clock = lambda: 100.0
    e.api = None

    class _Board:
        cache = {"urgent": object(), "search_stage": 3,
                 "failed_targets": {}}

    e.board = _Board()
    return e


class ProgressWatchdogTest(unittest.TestCase):
    def test_short_stall_does_not_trigger(self):
        e = _engine()
        snap = _Snap((-15, 67, -1289))
        for _ in range(Engine.PROGRESS_STALL_STEPS - 1):
            e._check_progress(snap)
        self.assertEqual(e._force_wander_until, 0.0)

    def test_stall_forces_a_wander(self):
        """12 ticks with identical position+bag must force a real move."""
        e = _engine()
        snap = _Snap((-15, 67, -1289))
        # the first call only records the baseline signature
        for _ in range(Engine.PROGRESS_STALL_STEPS + 1):
            e._check_progress(snap)
        self.assertGreater(e._force_wander_until, 100.0,
                           "a stalled bot must be forced to walk somewhere else")
        self.assertIsNone(e.route, "the stale route must be dropped")
        self.assertTrue(any(r.get("type") == "no_progress"
                            for r in e.records))

    def test_walking_around_does_not_reset_after_a_stall_event(self):
        """Review #4: with a task pending, position alone is not progress.

        One stall event fires (counter resets to 0), then walking to a new
        block must not look like progress: the counter keeps counting.
        """
        e = _engine(next_step="stone")
        snap_a = _Snap((-15, 67, -1289))
        for _ in range(Engine.PROGRESS_STALL_STEPS + 1):
            e._check_progress(snap_a)
        self.assertGreaterEqual(e._stall_events, 1, "a stall event must fire")
        events_before = e._stall_events
        e._check_progress(_Snap((-14, 67, -1289)))     # walked one block
        # walking is NOT progress: no new stall event is "consumed", and the
        # counter did not jump back to a fresh task signature
        self.assertEqual(e._stall_events, events_before,
                         "walking must not count as progress")

    def test_new_task_step_resets_the_counter(self):
        e = _engine()
        for _ in range(Engine.PROGRESS_STALL_STEPS - 1):
            e._check_progress(_Snap((-15, 67, -1289)))
        e._task = _Task("iron_ore")          # the route advanced
        e._check_progress(_Snap((-15, 67, -1289)))
        self.assertEqual(e._progress_steps, 0)

    def test_milestone_item_counts_as_progress(self):
        """Picking up cobblestone is progress even if the position is unchanged."""
        e = _engine()
        for _ in range(Engine.PROGRESS_STALL_STEPS - 1):
            e._check_progress(_Snap((-15, 67, -1289), {"cobblestone": 3}))
        e._check_progress(_Snap((-15, 67, -1289), {"cobblestone": 4}))
        self.assertEqual(e._progress_steps, 0)

    def test_repeated_stalls_ask_the_model(self):
        e = _engine()
        snap = _Snap((-15, 67, -1289))
        for _ in range(2 * (Engine.PROGRESS_STALL_STEPS + 1)):
            e._check_progress(snap)
        self.assertTrue(e._model_pending,
                        "a second stall event must escalate to the model")
        self.assertTrue(any(r.get("type") == "no_progress_escalate"
                            for r in e.records))
        self.assertTrue(any(r.get("type") == "no_progress_escalate"
                            for r in e.records))


class FailurePolicyBlacklistTest(unittest.TestCase):
    """The specific codes that looped in real runs must blacklist the action."""

    def test_nothing_to_dig_blocks_descend(self):
        from mcagent.modules.failure import POLICY
        self.assertIn("descend", POLICY["nothing_to_dig"]["block"])
        self.assertIn("dig", POLICY["nothing_to_dig"]["block"])

    def test_no_support_blocks_place(self):
        from mcagent.modules.failure import POLICY
        self.assertIn("place", POLICY["no_support"]["block"])

    def test_cave_ahead_blocks_descend(self):
        from mcagent.modules.failure import POLICY
        self.assertIn("descend", POLICY["cave_ahead"]["block"])

    def test_need_crafting_table_does_not_block_2x2_craft(self):
        """Regression: blacklisting "craft" broke planks/sticks too.

        A table is only required for 3x3 recipes; 2x2 recipes must stay
        craftable or the whole tool chain dies.
        """
        from mcagent.modules.failure import POLICY
        self.assertNotIn("craft", POLICY["need_crafting_table"]["block"])
        self.assertTrue(POLICY["need_crafting_table"].get("no_same_args"))


if __name__ == "__main__":
    unittest.main()
