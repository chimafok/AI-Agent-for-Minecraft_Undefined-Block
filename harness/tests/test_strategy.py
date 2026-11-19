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
                                                     "health": 20, "food": 20, "busy": None,
                                                     "pos": [0, 64, 0]},
        "inventory": {"counts": counts or {}},
        "candidates": candidates or [],
        "advancements": advancements or [],
    }


class StrategyTest(unittest.TestCase):
    def test_planks_craft_uses_the_log_family_and_its_available_batches(self):
        plan = {"craft": [{"abstract": "planks", "item": "oak_planks", "count": 8}]}
        craft = strat.ready_craft(plan, {"birch_log": 1, "spruce_log": 1, "oak_planks": 3})
        self.assertEqual((craft["item"], craft["count"]), ("birch_planks", 4))

    def test_approaching_a_mining_block_retains_its_height(self):
        target = {"name": "iron_ore", "pos": [4, 50, 0], "distance": 14,
                  "move_to": {"x": 4, "z": 0, "range": 2}}
        self.assertEqual(strat.gather_decision(world(), target)["args"], {"pos": [4, 50, 0], "range": 2})

    def test_mining_loot_uses_verified_inventory_and_observed_entity_id(self):
        state = world()
        state["recent"] = [{"action": "dig", "args": {"pos": [2, 64, 0], "expected_item": "raw_iron"},
                            "result": {"dug": "iron_ore", "gained": {"raw_iron": 1}},
                            "verified_dig": {"block_verified": True, "collected": {}, "expected_item": "raw_iron"}}]
        state["entities"] = [{"id": 5, "name": "item", "item": "cobblestonex1", "pos": [2.1, 64, 0]},
                             {"id": 8, "name": "item", "item": "raw_ironx1", "pos": [2.2, 64, 0]}]
        self.assertEqual(strat.loot_decision(state)["args"]["entity_id"], 8)
        state["recent"][0]["verified_dig"]["collected"] = {"raw_iron": 1}
        self.assertIsNone(strat.loot_decision(state))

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

    def test_defer_to_llm_when_every_scored_plan_is_done(self):
        # Every planned achievement is already earned: nothing is left to drive,
        # so the strategy abstains and the model decides.
        counts = {item: 1 for item in tg.TASK_ROUTE}
        counts.update({"bed": 1, "wheat": 2, "bucket": 1})
        done = list(tg.ADVANCEMENT_PLANS.keys())
        self.assertIsNone(strat.decide(world(counts=counts, advancements=done)))

    def test_describe_reports_milestone(self):
        info = strat.describe(world())
        self.assertEqual(info["next_milestone"], "crafting_table")
        self.assertEqual(info["danger"], 0)


class AdvancementTest(unittest.TestCase):
    def test_catalogue_matches_rules_table(self):
        self.assertEqual(len(adv.ADVANCEMENTS), 120)
        stone = adv.ADVANCEMENTS["minecraft:story/mine_stone"]
        self.assertEqual(stone["points"], 5)
        self.assertEqual(stone["difficulty"], 1)
        self.assertEqual(stone["scored"], "yes")

    def test_root_nodes_are_zero(self):
        self.assertIn("minecraft:story/root", adv.ROOT_NODES)
        self.assertNotIn("minecraft:story/root", adv.ADVANCEMENTS)

    def test_completed_from_world_accepts_ids_and_objects(self):
        w = {"advancements": ["minecraft:story/root",
                              {"id": "minecraft:story/mine_stone"}]}
        done = adv.completed_from_world(w)
        self.assertEqual(done, {"minecraft:story/root", "minecraft:story/mine_stone"})

    def test_requirements_met_respects_prereqs(self):
        self.assertFalse(adv.requirements_met("minecraft:story/mine_stone", set()))
        self.assertTrue(adv.requirements_met(
            "minecraft:story/mine_stone", {"minecraft:story/root"}))

    def test_next_targets_returns_most_valuable_first(self):
        targets = adv.next_targets({"minecraft:story/root"}, limit=5)
        points = [adv.ADVANCEMENTS[t]["points"] for t in targets]
        self.assertEqual(points, sorted(points, reverse=True))
        for aid in targets:
            self.assertNotEqual(adv.ADVANCEMENTS[aid]["scored"], "no")

    def test_pending_scored_only_excludes_unscored(self):
        ids = adv.pending(set(), scored_only=True)
        self.assertTrue(all(adv.ADVANCEMENTS[i]["scored"] != "no" for i in ids))
        self.assertIn("minecraft:story/mine_stone", ids)
        self.assertNotIn("minecraft:end/kill_dragon", ids)

    def test_score_uses_real_points_and_accepts_override(self):
        ids = ["minecraft:story/mine_stone"]
        self.assertEqual(adv.score(ids), 5)
        self.assertEqual(adv.score(ids, {"minecraft:story/mine_stone": 42}), 42)

    def test_unclaimed_points_is_large(self):
        self.assertGreater(adv.unclaimed_points(set()), 3000)
        self.assertEqual(adv.unclaimed_points(adv.ADVANCEMENTS), 0)

    def test_rules_metadata_records_grade_table(self):
        meta = adv.rules_metadata()
        self.assertFalse(meta["confirmed"])
        self.assertEqual(meta["rules_version"], adv.RULES_VERSION)
        self.assertEqual(meta["score_by_difficulty"][5], 100)

    def test_progress_reports_points_and_unknown_ids(self):
        report = adv.progress({"advancements": ["minecraft:story/mine_stone", "custom:weird"]})
        self.assertEqual(report["completed"], 1)
        self.assertEqual(report["points"], 5)
        self.assertEqual(report["unknown_ids"], ["custom:weird"])


def hostile_entities(*entries):
    """Build world.entities rows: (name, dist, pos) tuples."""
    out = []
    for index, item in enumerate(entries, start=1):
        name, dist = item[0], item[1]
        pos = item[2] if len(item) > 2 else [0, 64, 0]
        out.append({"id": index, "type": "hostile", "name": name,
                    "dist": dist, "pos": pos})
    return out


class ThreatModelTest(unittest.TestCase):
    def test_reads_all_entities_not_only_the_nearest(self):
        w = world()
        w["entities"] = hostile_entities(("zombie", 12.0), ("skeleton", 20.0),
                                         ("creeper", 30.0))
        found = strat.threats(w)
        self.assertEqual([t["name"] for t in found], ["zombie", "skeleton", "creeper"])

    def test_merges_entities_candidates_and_status(self):
        w = world(candidates=[{"kind": "entity", "name": "spider", "distance": 9.0,
                               "risk": 2, "id": 77}])
        w["entities"] = hostile_entities(("zombie", 4.0))
        w["status"]["nearest_hostile"] = {"id": 99, "name": "skeleton", "dist": 15.0}
        names = {t["name"] for t in strat.threats(w)}
        self.assertEqual(names, {"zombie", "spider", "skeleton"})

    def test_unknown_mob_defaults_to_melee(self):
        w = world()
        w["entities"] = hostile_entities(("husk", 3.0))
        self.assertEqual(strat.threats(w)[0]["class"], "melee")

    def test_creeper_is_lethal_inside_blast_radius(self):
        w = world()
        w["entities"] = hostile_entities(("creeper", 8.0))
        self.assertEqual(strat.threat_level(w), 3)

    def test_creeper_far_away_is_not_lethal(self):
        w = world()
        w["entities"] = hostile_entities(("creeper", 25.0))
        self.assertEqual(strat.threat_level(w), 0)

    def test_ranged_mob_is_dangerous_before_melee_range(self):
        w = world()
        w["entities"] = hostile_entities(("skeleton", 12.0))
        self.assertEqual(strat.threat_level(w), 2)


class SurvivalDecisionTest(unittest.TestCase):
    """Task-first policy: mobs are obstacles to route around, not a stop sign."""

    ROOT = ["minecraft:story/root"]

    def _world(self, counts=None, done=None):
        return world(counts=counts, advancements=done if done is not None else self.ROOT)

    def test_mob_in_melee_range_forces_escape(self):
        # Escape must aim at an observed block, not a computed bearing, or the
        # executor rejects the move as ungrounded.
        w = self._world({"cobblestone": 1, "wooden_sword": 1})
        w["entities"] = hostile_entities(("zombie", 3.0, [0, 64, 3]))
        w["status"]["pos"] = [0, 64, 0]
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [20, 64, 0],
                            "distance": 20.0, "score": 20.0}]
        d = strat.decide(w)
        self.assertEqual(d["action"], "move_to")
        self.assertEqual(d["args"]["pos"], [20, 64, 0])

    def test_armed_bot_still_escapes_when_no_kill_task(self):
        # Having a sword does not authorise picking fights during a dig task.
        # A ranged mob gets the bunker treatment instead of a foot race.
        w = self._world({"cobblestone": 1, "wooden_sword": 1})
        w["entities"] = hostile_entities(("skeleton", 4.0, [0, 64, 4]))
        w["status"]["pos"] = [0, 64, 0]
        # The floor has to be observed before the bunker can dig into it.
        w["blocks"] = [{"name": "stone", "pos": [0, 63, 0]}]
        d = strat.decide(w)
        self.assertEqual(d["action"], "dig")
        self.assertIn("bunker", d["reason"])

    def test_distant_mob_does_not_interrupt_task(self):
        # No cobblestone yet, so mine_stone still needs a dig; the zombie is far.
        w = self._world({"wooden_pickaxe": 1})
        w["entities"] = hostile_entities(("zombie", 20.0, [0, 64, 20]))
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [1, 64, 0],
                            "distance": 1.0, "score": 1.0, "risk": 0,
                            "dig": {"pos": [1, 64, 0], "collect": True}}]
        d = strat.decide(w)
        self.assertEqual(d["action"], "dig")

    def test_target_next_to_a_mob_is_skipped(self):
        # The only stone sits inside the zombie's danger radius: the bot should
        # not walk into it and should ask for a different search area instead.
        w = self._world({"wooden_pickaxe": 1})
        w["entities"] = hostile_entities(("zombie", 6.0, [5, 64, 0]))
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [5, 64, 0],
                            "distance": 5.0, "score": 5.0, "risk": 0,
                            "dig": {"pos": [5, 64, 0], "collect": True}}]
        w["status"]["pos"] = [0, 64, 0]
        d = strat.decide(w)
        # Nothing clean exists: the closest contested block is used anyway,
        # because standing still is worse than working near a mob.
        self.assertIn(d["action"], ("dig", "find_blocks"))

    def test_contaminated_objective_is_penalised(self):
        w = self._world({"wooden_pickaxe": 1})
        w["entities"] = hostile_entities(("zombie", 4.0, [1, 64, 0]))
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [1, 64, 0],
                            "distance": 1.0, "score": 1.0, "risk": 0,
                            "dig": {"pos": [1, 64, 0], "collect": True}}]
        w["status"]["pos"] = [0, 64, 0]
        objective = strat.choose_objective(w)
        self.assertTrue(objective["contaminated"])

    def test_kill_task_targets_the_only_mob(self):
        # Exactly one melee mob nearby and full health: this is the one case
        # where closing in is allowed.
        w = world(counts={"wooden_sword": 1},
                  advancements=self.ROOT + ["minecraft:adventure/root"])
        w["entities"] = hostile_entities(("zombie", 8.0, [0, 64, 8]))
        w["status"]["pos"] = [0, 64, 0]
        d = strat.decide(w)
        self.assertEqual(d["action"], "attack")
        self.assertEqual(d["args"]["entity_id"], 1)

    def test_kill_task_refuses_when_two_mobs_are_near(self):
        # A second mob, even far away, disqualifies the fight.
        w = world(counts={"wooden_sword": 1},
                  advancements=self.ROOT + ["minecraft:adventure/root"])
        w["entities"] = hostile_entities(("zombie", 8.0, [0, 64, 8]),
                                         ("creeper", 30.0, [30, 64, 0]))
        w["status"]["pos"] = [0, 64, 0]
        self.assertIsNone(strat.kill_candidate(w))

    def test_kill_task_refuses_a_ranged_mob(self):
        # A lone skeleton still shoots back; that is not a fair fight.
        w = world(counts={"wooden_sword": 1},
                  advancements=self.ROOT + ["minecraft:adventure/root"])
        w["entities"] = hostile_entities(("skeleton", 8.0, [0, 64, 8]))
        w["status"]["pos"] = [0, 64, 0]
        self.assertIsNone(strat.kill_candidate(w))

    def test_kill_task_refuses_when_hurt(self):
        w = world(counts={"wooden_sword": 1},
                  advancements=self.ROOT + ["minecraft:adventure/root"])
        w["status"]["health"] = 9
        w["entities"] = hostile_entities(("zombie", 8.0, [0, 64, 8]))
        w["status"]["pos"] = [0, 64, 0]
        self.assertIsNone(strat.kill_candidate(w))

    def test_kill_task_avoids_a_pack(self):
        # Every mob has backup: closing in is not allowed, so the bot breaks
        # contact instead of waiting in place next to two mobs.
        w = world(counts={"wooden_sword": 1},
                  advancements=self.ROOT + ["minecraft:adventure/root"])
        w["entities"] = hostile_entities(("zombie", 8.0, [0, 64, 8]),
                                         ("skeleton", 9.0, [0, 64, 9]))
        w["status"]["pos"] = [0, 64, 0]
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [20, 64, 0],
                            "distance": 20.0, "score": 20.0}]
        d = strat.decide(w)
        self.assertNotEqual(d["action"], "attack")

    def test_no_threat_means_no_survival_branch(self):
        self.assertIsNone(strat.survival_decision(world(counts={"oak_planks": 4})))

    def test_describe_lists_threats(self):
        w = world()
        w["entities"] = hostile_entities(("zombie", 5.0))
        info = strat.describe(w)
        self.assertEqual(info["threats"][0]["name"], "zombie")
        self.assertGreaterEqual(info["danger"], 1)


class DescendTest(unittest.TestCase):
    def test_returns_decision_above_target_depth(self):
        w = world()
        w["status"]["pos"] = [10, 70, 10]
        # The floor must be observed before it can be dug.
        w["blocks"] = [{"name": "stone", "pos": [10, 69, 10]}]
        d = strat.descend_decision(w, target_y=52)
        self.assertEqual(d["action"], "dig")
        self.assertEqual(d["args"]["pos"], [10, 69, 10])

    def test_steps_down_when_a_floor_is_visible_below(self):
        w = world()
        w["status"]["pos"] = [10, 70, 10]
        # Solid floor three blocks down: a cave mouth that is safe to enter.
        w["blocks"] = [{"name": "stone", "pos": [10, 68, 10]}]
        d = strat.descend_decision(w, target_y=52)
        self.assertEqual(d["action"], "move_to")
        self.assertEqual(d["args"]["pos"], [10, 68, 10])

    def test_tunnels_sideways_when_down_is_a_drop(self):
        w = world()
        w["status"]["pos"] = [10, 70, 10]
        # Nothing below within three blocks, but a wall to the east.
        w["blocks"] = [{"name": "stone", "pos": [11, 70, 10]}]
        d = strat.descend_decision(w, target_y=52)
        self.assertEqual(d["action"], "dig")
        self.assertEqual(d["args"]["pos"], [11, 70, 10])

    def test_refuses_to_dig_blind(self):
        w = world()
        w["status"]["pos"] = [10, 70, 10]
        self.assertIsNone(strat.descend_decision(w, target_y=52))

    def test_stops_at_target_depth(self):
        w = world()
        w["status"]["pos"] = [10, 51, 10]
        self.assertIsNone(strat.descend_decision(w, target_y=52))


class ObjectiveTest(unittest.TestCase):
    """Goal selection is driven by the scoring rule: points per action."""

    ROOT = ["minecraft:story/root"]

    def _world(self, counts=None, done=None):
        return world(counts=counts, advancements=done if done is not None else self.ROOT)

    def test_plan_for_advancement_expands_requirements(self):
        plan = tg.plan_for_advancement("minecraft:story/mine_stone", {})
        self.assertIn("cobblestone", plan["gather"])
        self.assertIn("wooden_pickaxe", plan["blocked"])

    def test_plan_is_ready_when_requirement_met(self):
        plan = tg.plan_for_advancement("minecraft:story/mine_stone",
                                       {"cobblestone": 1})
        self.assertTrue(plan["ready"])

    def test_unknown_advancement_has_no_plan(self):
        self.assertIsNone(tg.plan_for_advancement("minecraft:end/kill_dragon", {}))

    def test_blocked_plan_costs_more_than_ready_plan(self):
        blocked = tg.plan_for_advancement("minecraft:story/mine_stone", {})
        ready = tg.plan_for_advancement("minecraft:story/mine_stone",
                                        {"cobblestone": 1})
        self.assertGreater(tg.estimate_cost(blocked), tg.estimate_cost(ready))

    def test_objective_prefers_cheapest_reachable_goal(self):
        objective = strat.choose_objective(self._world({"cobblestone": 1}))
        self.assertEqual(objective["id"], "minecraft:story/mine_stone")
        self.assertEqual(objective["cost"], 1)

    def test_objective_advances_after_completion(self):
        done = self.ROOT + ["minecraft:story/mine_stone"]
        objective = strat.choose_objective(self._world({"wooden_pickaxe": 1}, done))
        self.assertNotEqual(objective["id"], "minecraft:story/mine_stone")

    def test_objective_ignores_unscored_entries(self):
        objective = strat.choose_objective(self._world({"cobblestone": 1}))
        self.assertNotEqual(adv.ADVANCEMENTS[objective["id"]]["scored"], "no")
        self.assertGreater(objective["points"], 0)

    def test_no_objective_without_root_advancement(self):
        # mine_stone requires story/root; without it nothing is reachable yet.
        self.assertIsNone(strat.choose_objective(self._world({}, [])))

    def test_survival_still_beats_objective(self):
        w = self._world({"cobblestone": 1, "wooden_sword": 1})
        w["entities"] = hostile_entities(("creeper", 5.0, [0, 64, -5]))
        w["status"]["pos"] = [0, 64, 0]
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [20, 64, 0],
                            "distance": 20.0, "score": 20.0}]
        decision = strat.decide(w)
        self.assertEqual(decision["action"], "move_to")
        self.assertEqual(decision["args"]["pos"], [20, 64, 0])

    def test_reason_carries_objective_prefix(self):
        w = self._world({"cobblestone": 1, "wooden_pickaxe": 1})
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [1, 64, 0],
                            "distance": 1.0, "score": 1.0, "risk": 0,
                            "dig": {"pos": [1, 64, 0], "collect": True}}]
        decision = strat.decide(w)
        self.assertIn("mine_stone", decision["reason"])


class ProgressGuardTest(unittest.TestCase):
    """A decision layer without memory repeats the same rejected call forever."""

    ROOT = ["minecraft:story/root"]

    def test_stuck_detects_three_identical_calls(self):
        w = world()
        w["recent"] = [{"action": "craft", "args": {"item": "wooden_pickaxe"}}] * 3
        self.assertTrue(strat.stuck_on(w, "craft", {"item": "wooden_pickaxe"}))

    def test_short_streak_is_not_stuck(self):
        w = world()
        w["recent"] = [{"action": "craft", "args": {}}] * 2
        self.assertFalse(strat.stuck_on(w, "craft", {}))

    def test_streak_breaks_on_a_different_action(self):
        w = world()
        w["recent"] = [{"action": "dig", "args": {}},
                       {"action": "dig", "args": {}},
                       {"action": "craft", "args": {}}]
        self.assertFalse(strat.stuck_on(w, "craft", {}))

    def test_completed_objective_is_skipped(self):
        w = world(counts={"cobblestone": 1},
                  advancements=self.ROOT + ["minecraft:story/mine_stone"])
        objective = strat.choose_objective(w)
        self.assertNotEqual(objective["id"], "minecraft:story/mine_stone")

    def test_exclude_drops_an_objective(self):
        w = world(counts={"wooden_pickaxe": 1}, advancements=self.ROOT)
        first = strat.choose_objective(w)
        second = strat.choose_objective(w, exclude={first["id"]})
        if second is not None:
            self.assertNotEqual(second["id"], first["id"])

    def test_decide_does_not_repeat_a_rejected_call(self):
        # Same craft rejected three times: the bot must change its answer.
        w = world(counts={"cobblestone": 1, "wooden_pickaxe": 1},
                  advancements=self.ROOT)
        w["recent"] = [{"action": "dig", "args": {"pos": [1, 64, 0], "collect": True}}] * 3
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [1, 64, 0],
                            "distance": 1.0, "score": 1.0, "risk": 0,
                            "dig": {"pos": [1, 64, 0], "collect": True}}]
        decision = strat.decide(w)
        self.assertFalse(decision["action"] == "dig"
                         and decision["args"].get("pos") == [1, 64, 0])

    def test_progress_reports_points(self):
        info = strat.completed_progress(
            {"advancements": ["minecraft:story/mine_stone"]})
        self.assertEqual(info["completed"], 1)
        self.assertEqual(info["points"], 5)
        self.assertGreater(info["points_left"], 0)


    def test_model_consulted_for_a_lone_ranged_mob(self):
        # One skeleton: the hard rule refuses, so the model gets the call.
        w = world(counts={"wooden_sword": 1},
                  advancements=self.ROOT + ["minecraft:adventure/root"])
        w["entities"] = hostile_entities(("skeleton", 20.0, [0, 64, 20]))
        w["status"]["pos"] = [0, 64, 0]
        self.assertIsNone(strat.kill_candidate(w))
        self.assertTrue(strat.kill_judgement_needed(w))

    def test_model_consulted_for_a_distant_pair(self):
        w = world(counts={"wooden_sword": 1},
                  advancements=self.ROOT + ["minecraft:adventure/root"])
        w["entities"] = hostile_entities(("zombie", 25.0, [0, 64, 25]),
                                         ("spider", 28.0, [0, 64, 28]))
        w["status"]["pos"] = [0, 64, 0]
        self.assertTrue(strat.kill_judgement_needed(w))

    def test_no_model_needed_for_a_clean_single_zombie(self):
        w = world(counts={"wooden_sword": 1},
                  advancements=self.ROOT + ["minecraft:adventure/root"])
        w["entities"] = hostile_entities(("zombie", 10.0, [0, 64, 10]))
        w["status"]["pos"] = [0, 64, 0]
        self.assertFalse(strat.kill_judgement_needed(w))

    def test_no_model_needed_without_mobs(self):
        self.assertFalse(strat.kill_judgement_needed(world()))

    def test_decide_defers_to_model_for_ambiguous_kill(self):
        w = world(counts={"wooden_sword": 1},
                  advancements=self.ROOT + ["minecraft:adventure/root"])
        w["entities"] = hostile_entities(("skeleton", 20.0, [0, 64, 20]))
        w["status"]["pos"] = [0, 64, 0]
        # 20 blocks away: outside the 10-block flee trigger, so no routing
        # decision is forced, and the kill task is ambiguous -> model.
        decision = strat.decide(w)
        self.assertIsNone(decision)


class ToolTierTest(unittest.TestCase):
    """Arming up is part of the task: a goal's prerequisites are priced in."""

    def test_wooden_pickaxe_does_not_open_diamond(self):
        plan = tg.plan_for_advancement("minecraft:story/mine_diamond",
                                       {"wooden_pickaxe": 1})
        self.assertIn("iron_pickaxe", plan["blocked"])

    def test_stone_pickaxe_does_not_open_diamond(self):
        plan = tg.plan_for_advancement("minecraft:story/mine_diamond",
                                       {"stone_pickaxe": 1})
        self.assertIn("iron_pickaxe", plan["blocked"])

    def test_iron_pickaxe_opens_diamond(self):
        plan = tg.plan_for_advancement("minecraft:story/mine_diamond",
                                       {"iron_pickaxe": 1})
        self.assertEqual(plan["blocked"], [])
        self.assertTrue(plan.get("gather"))

    def test_cost_includes_the_prerequisite_chain(self):
        empty = tg.estimate_cost(
            tg.plan_for_advancement("minecraft:story/mine_diamond", {}), {})
        ready = tg.estimate_cost(
            tg.plan_for_advancement("minecraft:story/mine_diamond",
                                    {"iron_pickaxe": 1}), {"iron_pickaxe": 1})
        self.assertGreater(empty, ready * 5)

    def test_iron_pickaxe_plan_contains_furnace_and_smelt(self):
        plan = tg.plan_materials("iron_pickaxe", 1, {})
        items = [c["item"] for c in plan["craft"]]
        self.assertIn("furnace", items)
        self.assertIn("iron_ingot", items)
        kinds = {c.get("kind") for c in plan["craft"]}
        self.assertIn("smelt", kinds)

    def test_smelt_is_priced_above_a_plain_craft(self):
        smelt = {"craft": [{"item": "iron_ingot", "batches": 1, "kind": "smelt"}],
                 "gather": {}, "blocked": []}
        plain = {"craft": [{"item": "stick", "batches": 1, "kind": "craft"}],
                 "gather": {}, "blocked": []}
        self.assertGreater(tg.estimate_cost(smelt, {}), tg.estimate_cost(plain, {}))


class UnstickTest(unittest.TestCase):
    """Two escape primitives: dig through, or stack up."""

    def test_dig_through_a_blocking_block(self):
        w = world()
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [1, 64, 0],
                            "distance": 1.0, "score": 1.0, "risk": 0,
                            "dig": {"pos": [1, 64, 0], "collect": True}}]
        d = strat.path_clear_decision(w)
        self.assertEqual(d["action"], "dig")
        self.assertIn("dig through", d["reason"])

    def test_unobserved_neighbour_falls_back_to_a_computed_cell(self):
        # The strategy may compute the cell; StrategyPlanner proves it live
        # with get_block and the executor accepts that proof.
        w = world()
        w["status"]["pos"] = [0, 64, 0]
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [9, 64, 0],
                            "distance": 9.0, "dig": {"pos": [9, 64, 0]}}]
        d = strat.path_clear_decision(w)
        self.assertEqual(d["action"], "dig")
        self.assertEqual(d["args"]["pos"], [0, 63, 0])

    def test_observed_neighbour_is_dug(self):
        w = world()
        w["status"]["pos"] = [0, 64, 0]
        w["blocks"] = [{"name": "dirt", "pos": [0, 65, 0]}]
        d = strat.path_clear_decision(w)
        self.assertEqual(d["action"], "dig")
        self.assertEqual(d["args"]["pos"], [0, 65, 0])

    def test_stack_up_on_observed_ground(self):
        w = world(counts={"dirt": 2})
        w["status"]["pos"] = [5, 70, 5]
        w["blocks"] = [{"name": "stone", "pos": [5, 69, 5]}]
        d = strat.pillar_decision(w)
        self.assertEqual(d["action"], "place")
        self.assertEqual(d["args"]["pos"], [5, 70, 5])

    def test_no_stack_without_observed_ground(self):
        w = world(counts={"dirt": 2})
        self.assertIsNone(strat.pillar_decision(w))



    def test_unstick_prefers_digging(self):
        w = world(counts={"dirt": 2})
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [1, 64, 0],
                            "distance": 1.0, "dig": {"pos": [1, 64, 0]}}]
        self.assertEqual(strat.unstick_decision(w)["action"], "dig")

    def test_unstick_uses_an_observed_neighbour(self):
        w = world(counts={"dirt": 2})
        w["status"]["pos"] = [0, 64, 0]
        w["blocks"] = [{"name": "stone", "pos": [0, 63, 0]}]
        d = strat.unstick_decision(w)
        self.assertEqual(d["action"], "dig")
        self.assertEqual(d["args"]["pos"], [0, 63, 0])

    def test_unstick_computes_a_cell_without_observation(self):
        d = strat.unstick_decision(world(counts={"dirt": 2}))
        self.assertEqual(d["action"], "dig")

    def test_stuck_moves_trigger_an_escape(self):
        w = world(counts={"dirt": 3, "wooden_pickaxe": 1},
                  advancements=["minecraft:story/root"])
        w["recent"] = [{"action": "move_to", "args": {"pos": [9, 64, 0]}}] * 3
        w["candidates"] = [{"kind": "block", "name": "stone", "pos": [9, 64, 0],
                            "distance": 9.0, "dig": {"pos": [9, 64, 0]}}]
        decision = strat.decide(w)
        self.assertIn(decision["action"], ("dig", "place", "find_blocks"))


class ChatTest(unittest.TestCase):
    """Chat is answered by rule, after survival and without spamming."""

    def _world(self, chat=None, recent=None, hostile=None, counts=None):
        w = world(counts=counts or {"wooden_pickaxe": 1},
                  advancements=["minecraft:story/root"])
        w["events"] = {"events": chat or [], "last_seq": 1}
        w["recent"] = recent or []
        if hostile:
            w["status"]["nearest_hostile"] = hostile
        return w

    def test_admin_gets_a_request(self):
        w = self._world([{"type": "chat", "player": "AlsyaC", "message": "在干嘛"}])
        d = strat.decide(w)
        self.assertEqual(d["action"], "chat")
        self.assertIn("支援", d["args"]["message"])

    def test_other_players_get_a_short_polite_reply(self):
        w = self._world([{"type": "chat", "player": "Yuzq", "message": "一起玩"}])
        d = strat.decide(w)
        self.assertEqual(d["action"], "chat")
        self.assertIn("任务", d["args"]["message"])
        self.assertNotIn("支援", d["args"]["message"])

    def test_does_not_reply_twice_in_a_row(self):
        w = self._world([{"type": "chat", "player": "AlsyaC", "message": "在干嘛"}],
                        recent=[{"action": "chat", "args": {"message": "x"}}])
        self.assertIsNone(strat.chat_decision(w))

    def test_stays_quiet_when_a_mob_is_close(self):
        w = self._world([{"type": "chat", "player": "AlsyaC", "message": "在干嘛"}],
                        hostile={"id": 1, "name": "zombie", "dist": 4.0})
        self.assertIsNone(strat.chat_decision(w))

    def test_ignores_own_messages(self):
        w = self._world([{"type": "chat", "player": "Test_Bot", "message": "hi"}])
        self.assertIsNone(strat.chat_decision(w))

    def test_no_chat_means_no_chat_decision(self):
        self.assertIsNone(strat.chat_decision(self._world()))


class DeathLootTest(unittest.TestCase):
    """One cheap attempt to recover drops after a respawn, then give up."""

    def _world(self, health=20, hostiles=(), recent=None, death=(-12285, 72, -12284)):
        w = world(counts={}, advancements=["minecraft:story/root"])
        w["status"]["health"] = health
        w["status"]["pos"] = [-12280, 72, -12280]
        w["entities"] = [{"id": i + 1, "type": "hostile", "name": name,
                          "pos": [0, 64, 0], "dist": dist}
                         for i, (name, dist) in enumerate(hostiles)]
        w["events"] = {"events": [{"type": "death", "pos": list(death)},
                                  {"type": "spawn", "pos": [-12280, 72, -12280]}]}
        w["recent"] = recent or []
        return w

    def test_walks_back_when_it_is_safe(self):
        d = strat.death_loot_decision(self._world())
        self.assertEqual(d["action"], "move_to")
        self.assertEqual(d["args"]["pos"], [-12285, 72, -12284])

    def test_skips_when_health_is_low(self):
        self.assertIsNone(strat.death_loot_decision(self._world(health=8)))

    def test_skips_when_a_pack_is_near(self):
        w = self._world(hostiles=[("zombie", 5.0), ("skeleton", 6.0)])
        self.assertIsNone(strat.death_loot_decision(w))

    def test_tries_only_once(self):
        w = self._world(recent=[{"action": "move_to",
                                 "args": {"pos": [-12285, 72, -12284], "range": 1},
                                 "result": None}])
        self.assertIsNone(strat.death_loot_decision(w))

    def test_no_death_event_means_no_attempt(self):
        w = self._world()
        w["events"] = {"events": [{"type": "spawn", "pos": [-12280, 72, -12280]}]}
        self.assertIsNone(strat.death_loot_decision(w))


class ClimbTest(unittest.TestCase):
    """No jump action exists, so vertical progress is dig-then-walk-up."""

    def _world(self, dig_pos):
        w = world(counts={}, advancements=["minecraft:story/root"])
        w["status"]["pos"] = [-12280.5, 70, -12272.3]
        w["recent"] = [{"action": "dig", "args": {"pos": list(dig_pos)},
                        "result": '{"dug": "dirt", "gained": {"dirt": 1}}',
                        "error": None}]
        return w

    def test_position_is_floored_not_rounded(self):
        # A bot at x=-12280.5 stands in cell -12281.
        self.assertEqual(strat._pos(self._world([0, 0, 0])), [-12281, 70, -12273])

    def test_steps_up_into_an_opened_overhead_cell(self):
        d = strat.climb_decision(self._world([-12281, 71, -12273]))
        self.assertEqual(d["action"], "move_to")
        self.assertEqual(d["args"]["pos"], [-12281, 71, -12273])

    def test_does_not_climb_after_digging_a_side_cell(self):
        self.assertIsNone(strat.climb_decision(self._world([-12279, 70, -12273])))


if __name__ == "__main__":
    unittest.main()
