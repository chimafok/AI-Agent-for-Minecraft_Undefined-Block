"""Tests for the quick-action fast path (member B)."""
import unittest

from mcagent import quick_actions as qa
from mcagent import task_graph as tg


def world(counts=None, blocks=None):
    return {
        "status": {"pos": [0.5, 64.0, 0.5], "health": 20, "food": 20,
                   "alive": True, "ready": True},
        "inventory": {"counts": counts or {}},
        "blocks": blocks or [],
        "candidates": [],
        "entities": [],
        "advancements": ["minecraft:story/root"],
        "recent": [],
    }


TABLE = [{"name": "crafting_table", "pos": [2, 64, 0]}]


class QuickActionTest(unittest.TestCase):
    def test_logs_become_planks(self):
        d = qa.quick_action(world({"birch_log": 1}))
        self.assertEqual(d["action"], "craft")
        self.assertEqual(d["args"]["item"], "birch_planks")

    def test_planks_become_a_table(self):
        d = qa.quick_action(world({"oak_planks": 4}))
        self.assertEqual(d["args"]["item"], "crafting_table")

    def test_a_carried_table_is_placed(self):
        d = qa.quick_action(world({"oak_planks": 4, "crafting_table": 1}))
        self.assertEqual(d["action"], "place")

    def test_wooden_pickaxe_when_the_table_is_down(self):
        w = world({"oak_planks": 3, "stick": 2}, blocks=TABLE)
        d = qa.quick_action(w)
        self.assertEqual(d["args"]["item"], "wooden_pickaxe")

    def test_stone_pickaxe_from_cobble(self):
        w = world({"wooden_pickaxe": 1, "cobblestone": 3}, blocks=TABLE)
        d = qa.quick_action(w)
        self.assertEqual(d["args"]["item"], "stone_pickaxe")

    def test_furnace_with_enough_cobble(self):
        w = world({"stone_pickaxe": 1, "cobblestone": 8}, blocks=TABLE)
        d = qa.quick_action(w)
        self.assertEqual(d["args"]["item"], "furnace")

    def test_route_complete_abstains(self):
        counts = {item: 1 for item in tg.TASK_ROUTE}
        self.assertIsNone(qa.quick_action(world(counts)))

    def test_nothing_obvious_abstains(self):
        self.assertIsNone(qa.quick_action(world()))

    def test_does_not_regress_to_wooden_tier(self):
        # Owning a stone pickaxe must not send us back to sticks or a wood pick.
        w = world({"stone_pickaxe": 1, "oak_planks": 4, "stick": 0}, blocks=TABLE)
        self.assertIsNone(qa.quick_action(w))


class GoalScopingTest(unittest.TestCase):
    """A pinned goal restricts the fast path to that goal's own chain."""

    def test_chain_includes_tools_and_their_inputs(self):
        steps = qa.chain_steps("iron_ingot")
        for needed in ("wooden_pickaxe", "stone_pickaxe", "furnace",
                       "iron_ingot", "stick", "planks"):
            self.assertIn(needed, steps)

    def test_no_goal_means_no_constraint(self):
        self.assertIsNone(qa.chain_steps(None))

    def test_does_not_exceed_a_wooden_goal(self):
        # Plenty of cobble, but the goal only asked for a wooden pick.
        w = world({"wooden_pickaxe": 1, "cobblestone": 8}, blocks=TABLE)
        self.assertIsNone(qa.quick_action(w, goal_item="wooden_pickaxe"))

    def test_proceeds_toward_the_pinned_goal(self):
        w = world({"wooden_pickaxe": 1, "cobblestone": 3}, blocks=TABLE)
        d = qa.quick_action(w, goal_item="stone_pickaxe")
        self.assertEqual(d["args"]["item"], "stone_pickaxe")

    def test_unpinned_still_takes_the_obvious_step(self):
        w = world({"wooden_pickaxe": 1, "cobblestone": 3}, blocks=TABLE)
        d = qa.quick_action(w)
        self.assertEqual(d["args"]["item"], "stone_pickaxe")


if __name__ == "__main__":
    unittest.main()
