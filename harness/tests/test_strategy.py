"""Tests for member B's task graph and material planning (offline, no network)."""
import unittest

from mcagent import task_graph as tg
from mcagent import strategy as strat
from mcagent import advancements as adv


class RecipeBasicsTest(unittest.TestCase):
    def test_count_of_aggregates_wood_families(self):
        counts = {"oak_log": 2, "birch_log": 1, "oak_planks": 4, "birch_planks": 2}
        self.assertEqual(tg.count_of(counts, "log"), 3)
        self.assertEqual(tg.count_of(counts, "planks"), 6)
        self.assertEqual(tg.count_of(counts, "stick"), 0)

    def test_wood_prefix_prefers_held_family(self):
        self.assertEqual(tg.wood_prefix({}), tg.DEFAULT_WOOD)
        self.assertEqual(tg.wood_prefix({"birch_log": 1}), "birch")
        self.assertEqual(tg.wood_prefix({"oak_log": 1, "birch_log": 3}), "birch")

    def test_concrete_name_resolves_wood(self):
        self.assertEqual(tg.concrete_name("log", "birch"), "birch_log")
        self.assertEqual(tg.concrete_name("planks", "birch"), "birch_planks")
        self.assertEqual(tg.concrete_name("stick", "birch"), "stick")


class PlanMaterialsTest(unittest.TestCase):
    def test_from_empty_inventory_table_needs_one_log(self):
        plan = tg.plan_materials("crafting_table", 1, {})
        self.assertEqual(plan["gather"], {"oak_log": 1})
        self.assertEqual([(c["item"], c["count"]) for c in plan["craft"]],
                         [("oak_planks", 4), ("crafting_table", 1)])
        self.assertEqual(plan["stations"], [])
        self.assertEqual(plan["blocked"], [])

    def test_existing_planks_skip_gathering(self):
        plan = tg.plan_materials("crafting_table", 1, {"oak_planks": 4})
        self.assertEqual(plan["gather"], {})
        self.assertEqual([c["item"] for c in plan["craft"]], ["crafting_table"])

    def test_planks_are_consumed_not_double_counted(self):
        # 4 planks must all go into the table; nothing is left for other steps.
        plan = tg.plan_materials("crafting_table", 1, {"oak_planks": 4})
        self.assertEqual(plan["gather"], {})

    def test_stone_pickaxe_needs_table_logs_cobble_and_a_pickaxe(self):
        plan = tg.plan_materials("stone_pickaxe", 1, {})
        self.assertEqual(plan["gather"], {"oak_log": 1, "cobblestone": 3})
        self.assertEqual(plan["stations"], ["crafting_table"])
        self.assertIn("wooden_pickaxe", plan["blocked"])
        items = [c["item"] for c in plan["craft"]]
        # bottom-up ordering: table before the tool that needs it
        self.assertLess(items.index("crafting_table"), items.index("stone_pickaxe"))

    def test_pickaxe_present_clears_blocked(self):
        plan = tg.plan_materials("stone_pickaxe", 1, {"wooden_pickaxe": 1})
        self.assertEqual(plan["blocked"], [])

    def test_held_logs_reduce_gather(self):
        plan = tg.plan_materials("crafting_table", 1, {"oak_log": 1})
        self.assertEqual(plan["gather"], {})

    def test_birch_inventory_uses_birch_names(self):
        plan = tg.plan_materials("crafting_table", 1, {"birch_log": 2})
        self.assertEqual(plan["gather"], {})
        self.assertIn("birch_planks", [c["item"] for c in plan["craft"]])

    def test_batches_round_up(self):
        # 3 sticks needed: one craft makes 4, so a single batch is enough.
        self.assertEqual(tg.craft_batches("stick", 3), 1)
        self.assertEqual(tg.craft_batches("stick", 5), 2)
        self.assertEqual(tg.craft_batches("unknown_item", 1), 0)

    def test_station_needed_reports_missing_table(self):
        self.assertEqual(tg.station_needed("stone_pickaxe", {}), "crafting_table")
        self.assertIsNone(tg.station_needed("stone_pickaxe", {"crafting_table": 1}))
        self.assertIsNone(tg.station_needed("crafting_table", {}))


class RouteTest(unittest.TestCase):
    def test_next_task_walks_the_route(self):
        self.assertEqual(tg.next_task({}), "crafting_table")
        self.assertEqual(tg.next_task({"crafting_table": 1}), "wooden_pickaxe")
        self.assertEqual(tg.next_task({"crafting_table": 1, "wooden_pickaxe": 1}),
                         "stone_pickaxe")

    def test_all_milestones_complete_returns_none(self):
        counts = {item: 1 for item in tg.TASK_ROUTE}
        self.assertIsNone(tg.next_task(counts))

    def test_plan_next_returns_none_when_route_finished(self):
        counts = {item: 1 for item in tg.TASK_ROUTE}
        self.assertIsNone(tg.plan_next(counts))

    def test_describe_plan_is_human_readable(self):
        text = tg.describe_plan(tg.plan_materials("crafting_table", 1, {}))
        self.assertIn("crafting_table", text)
        self.assertIn("gather oak_log x1", text)


def world(status=None, counts=None, candidates=None, advancements=None):
    return {
        "status": status if status is not None else {"ready": True, "alive": True,
                                                     "health": 20, "food": 20, "busy": None},
        "inventory": {"counts": counts or {}},
        "candidates": candidates or [],
        "advancements": advancements or [],
    }


class StrategyTest(unittest.TestCase):
    def test_busy_bot_waits(self):
        d = strat.decide(world(status={"ready": True, "alive": True, "busy": "digging",
                                       "health": 20, "food": 20}))
        self.assertEqual(d["action"], "wait")

    def test_not_ready_waits(self):
        d = strat.decide(world(status={"ready": False, "alive": True}))
        self.assertEqual(d["action"], "wait")

    def test_low_health_eats_when_food_available(self):
        d = strat.decide(world(status={"ready": True, "alive": True, "health": 4, "food": 20},
                               counts={"bread": 2}))
        self.assertEqual(d["action"], "use_item")
        self.assertEqual(d["args"]["item"], "bread")

    def test_crafts_ready_item_before_gathering(self):
        # 4 planks are enough for a crafting table, so no gather should happen.
        d = strat.decide(world(counts={"oak_planks": 4}))
        self.assertEqual(d["action"], "craft")
        self.assertEqual(d["args"]["item"], "crafting_table")

    def test_gathers_log_when_candidate_is_near(self):
        candidates = [{"kind": "block", "name": "oak_log", "pos": [1, 64, 0],
                       "distance": 2.0, "score": 2.0, "risk": 0,
                       "dig": {"pos": [1, 64, 0], "collect": True}}]
        d = strat.decide(world(candidates=candidates))
        self.assertEqual(d["action"], "dig")
        self.assertEqual(d["args"]["pos"], [1, 64, 0])

    def test_moves_toward_far_candidate(self):
        candidates = [{"kind": "block", "name": "oak_log", "pos": [9, 64, 0],
                       "distance": 9.0, "score": 9.0, "risk": 0,
                       "move_to": {"pos": [9, 64, 0], "range": 2}}]
        d = strat.decide(world(candidates=candidates))
        self.assertEqual(d["action"], "move_to")

    def test_searches_when_material_not_observed(self):
        d = strat.decide(world())
        self.assertEqual(d["action"], "find_blocks")
        self.assertIn("oak_log", d["args"]["types"])

    def test_danger_uses_observed_risk(self):
        candidates = [{"kind": "entity", "name": "zombie", "distance": 3.0, "risk": 3}]
        self.assertEqual(strat.danger_level(world(candidates=candidates)), 2)

    def test_defer_to_llm_when_route_finished(self):
        counts = {item: 1 for item in tg.TASK_ROUTE}
        self.assertIsNone(strat.decide(world(counts=counts)))

    def test_describe_reports_milestone(self):
        info = strat.describe(world())
        self.assertEqual(info["next_milestone"], "crafting_table")
        self.assertEqual(info["danger"], 0)


class AdvancementTest(unittest.TestCase):
    def test_completed_from_world_accepts_ids_and_objects(self):
        w = {"advancements": ["minecraft:story/root",
                              {"id": "minecraft:story/mine_stone"}]}
        done = adv.completed_from_world(w)
        self.assertEqual(done, {"minecraft:story/root", "minecraft:story/mine_stone"})

    def test_requirements_met_respects_prereqs(self):
        self.assertFalse(adv.requirements_met("minecraft:story/mine_stone", set()))
        self.assertTrue(adv.requirements_met(
            "minecraft:story/mine_stone", {"minecraft:story/root"}))

    def test_next_targets_skips_completed_and_sorts_by_difficulty(self):
        targets = adv.next_targets({"minecraft:story/root"})
        self.assertNotIn("minecraft:story/root", targets)
        self.assertIn("minecraft:story/mine_stone", targets)
        difficulties = [adv.ADVANCEMENTS[t]["difficulty"] for t in targets]
        self.assertEqual(difficulties, sorted(difficulties))

    def test_pending_api_only_excludes_unsupported(self):
        ids = adv.pending(set(), api_only=True)
        self.assertNotIn("minecraft:end/kill_dragon", ids)
        self.assertIn("minecraft:story/mine_stone", ids)

    def test_score_uses_injected_table(self):
        ids = ["minecraft:story/mine_stone"]
        self.assertEqual(adv.score(ids), 0)  # draft table has no confirmed points
        self.assertEqual(adv.score(ids, {"minecraft:story/mine_stone": 5}), 5)

    def test_rules_metadata_is_marked_unconfirmed(self):
        meta = adv.rules_metadata()
        self.assertFalse(meta["confirmed"])
        self.assertEqual(meta["rules_version"], adv.RULES_VERSION)

    def test_progress_reports_unknown_ids(self):
        report = adv.progress({"advancements": ["minecraft:story/root", "custom:weird"]})
        self.assertEqual(report["completed"], 1)
        self.assertEqual(report["unknown_ids"], ["custom:weird"])


if __name__ == "__main__":
    unittest.main()
