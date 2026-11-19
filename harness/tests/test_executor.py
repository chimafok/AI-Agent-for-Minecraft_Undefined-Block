"""成员 C 执行器的游戏效果、来源证据和故障注入测试。"""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from mcagent.api import MinecraftError, TransportError
from mcagent.executor import Executor
from mcagent.perception import observe_world
from mcagent.quick_actions import quick_action
from mcagent.runner import FakeAPI
from mcagent.skills.crafting import prepare_craft
from mcagent.strategy import food_decision


def decision(action="craft", **args):
    return {"reason": "执行器测试", "action": action, "args": args}


class DropAPI(FakeAPI):
    def __init__(self):
        super().__init__()
        self.drop = {"id": 9, "name": "item", "type": "other", "item": "birch_logx1", "pos": [2.1, 64, -0.2]}
        self.dim = "overworld"
        self.pos = [0, 64, 0]
        self.collect = True
        self.seen_args = None

    def observe(self, name, args=None):
        if name == "get_entities" and (args or {}).get("types") != ["hostile"]:
            return {"entities": [deepcopy(self.drop)] if self.drop else []}
        result = super().observe(name, args)
        if name == "status":
            result.update(pos=self.pos.copy(), dimension=self.dim)
        return result

    def act(self, name, args):
        self.actions.append(name)
        self.seen_args = dict(args)
        self.pos = [args[key] for key in ("x", "y", "z")]
        if self.collect:
            self.items["birch_log"] += 1
        return {"pos": self.pos.copy()}


class ExecutorTest(TestCase):
    def make_executor(self, api=None):
        api = api or FakeAPI()
        return api, observe_world(api), Executor(api, sleep=lambda _: None, verification_interval=0)

    def make_stale_drop(self):
        api, world, executor = self.make_executor(DropAPI())
        source = world["entities"][0]["source"]
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=8)).isoformat()
        source["observed_at"] = stamp
        world["observations"][source["observation_id"]]["observed_at"] = stamp
        return api, world, executor

    def make_stale_block(self):
        api, world, executor = self.make_executor()
        source = world["blocks"][0]["source"]
        stamp = (datetime.now(timezone.utc) - timedelta(seconds=31)).isoformat()
        source["observed_at"] = stamp
        world["observations"][source["observation_id"]]["observed_at"] = stamp
        return api, world, executor

    def test_workbench_requires_materials_and_verified_inventory_gain(self):
        api, world, executor = self.make_executor()
        api.items["oak_planks"] = 4
        result = executor.execute(decision(item="crafting_table", count=1), world)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["verification"]["before"], {"oak_planks": 4})
        self.assertEqual(result["verification"]["after"], {"crafting_table": 1})
        self.assertEqual(api.actions, ["craft"])

    def test_insufficient_materials_do_not_send_action(self):
        api, world, executor = self.make_executor()
        api.items["oak_planks"] = 3
        result = executor.execute(decision(item="crafting_table"), world)
        self.assertEqual(result["error"]["code"], "missing_ingredients")
        self.assertEqual(api.actions, [])

    def test_b_and_c_share_crafting_table_reach(self):
        class TableAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"name": "crafting_table", "pos": [5, 64, 0]}]}
                result = super().observe(name, args)
                if name == "status":
                    result["pos"] = [0.2, 64, 0]
                return result

            def act(self, name, args):
                self.actions.append(name)
                self.items[args["item"]] += 1
                return {"crafted": args["item"], "gained": 1}

        api = TableAPI()
        api.items.update(oak_planks=3, stick=2)
        _, world, executor = self.make_executor(api)
        plan = quick_action(world, goal_item="wooden_pickaxe")
        self.assertEqual(plan["args"]["item"], "wooden_pickaxe")
        self.assertEqual(executor.execute(plan, world)["status"], "success")

    def test_inventory_full_stops_before_crafting(self):
        class FullAPI(FakeAPI):
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "inventory":
                    result["empty_slots"] = 0
                return result
        api, world, executor = self.make_executor(FullAPI())
        api.items["oak_planks"] = 4
        result = executor.execute(decision(item="crafting_table"), world)
        self.assertEqual(result["error"]["code"], "inventory_full")
        self.assertEqual(api.actions, [])

    def test_false_api_success_does_not_count_as_crafted(self):
        class FalseSuccessAPI(FakeAPI):
            def act(self, name, args):
                self.actions.append(name)
                return {"crafted": args["item"], "gained": 1}
        api, world, executor = self.make_executor(FalseSuccessAPI())
        api.items["oak_planks"] = 4
        result = executor.execute(decision(item="crafting_table"), world)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["code"], "postcondition_failed")
        self.assertFalse(executor.has_pending)
        self.assertEqual(api.actions, ["craft"])

    def test_lost_response_is_resolved_by_inventory_without_replay(self):
        class LostReplyAPI(FakeAPI):
            def act(self, name, args):
                super().act(name, args)
                raise TransportError("响应丢失")
        api, world, executor = self.make_executor(LostReplyAPI())
        api.items["oak_planks"] = 4
        result = executor.execute(decision(item="crafting_table"), world)
        self.assertEqual(result["status"], "success")
        self.assertTrue(result["verification"]["resolved_after_uncertainty"])
        self.assertEqual(result["verification"]["uncertainty"]["code"], "transport_error")
        self.assertEqual(api.actions, ["craft"])
        self.assertEqual(api.items["crafting_table"], 1)

    def test_interrupted_furnace_batch_is_not_replayed(self):
        class FurnaceAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"pos": [1, 64, 0], "name": "furnace"}]}
                return super().observe(name, args)

            def act(self, name, args):
                self.actions.append(name)
                self.items["raw_iron"] -= 1
                raise MinecraftError("no_item", "fuel rejected", {"done": [
                    {"op": "put", "put": "raw_iron", "count": 1, "to": "input"}]})

        api, world, executor = self.make_executor(FurnaceAPI())
        api.items["raw_iron"] = 1
        request = decision("window/act", target={"pos": [1, 64, 0]}, ops=[
            {"op": "put", "item": "raw_iron", "count": 1, "to": "input"},
            {"op": "put", "item": "coal", "count": 1, "to": "fuel"},
        ])

        invalid = executor.execute({**request, "args": {**request["args"], "target": None}}, world)
        self.assertEqual(invalid["error"]["code"], "invalid_decision")
        self.assertEqual(api.actions, [])
        result = executor.execute(request, world)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["verification"]["uncertainty"]["details"]["done"][0]["put"], "raw_iron")
        self.assertEqual(executor.reconcile(world)["status"], "unknown")
        self.assertEqual(executor.execute(request, world)["error"]["code"], "pending_action")
        self.assertEqual(api.actions, ["window/act"])

    def test_interrupted_action_preserves_original_error_during_reconciliation(self):
        class InterruptedAPI(FakeAPI):
            def act(self, name, args):
                self.actions.append(name)
                raise MinecraftError("interrupted", "角色动作被打断", {"cause": "damage", "health": 18})
        api, world, executor = self.make_executor(InterruptedAPI())
        api.items["oak_planks"] = 4
        result = executor.execute(decision(item="crafting_table"), world)
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["verification"]["uncertainty"]["code"], "interrupted")
        checked = executor.reconcile(world)
        self.assertEqual(checked["verification"]["uncertainty"]["details"]["cause"], "damage")
        self.assertEqual(api.actions, ["craft"])

    def test_unknown_result_blocks_new_actions_across_executors(self):
        class UnknownAPI(FakeAPI):
            def act(self, name, args):
                self.actions.append(name)
                raise TransportError("服务端结果未知")
        api, world, executor = self.make_executor(UnknownAPI())
        api.items["oak_planks"] = 4
        request = decision(item="crafting_table")
        self.assertEqual(executor.execute(request, world)["status"], "unknown")
        other = Executor(api, sleep=lambda _: None, verification_interval=0)
        self.assertEqual(other.execute(request, world)["error"]["code"], "pending_action")
        self.assertEqual(executor.reconcile(world)["status"], "unknown")
        self.assertEqual(api.actions, ["craft"])
        api.items["crafting_table"] = 1
        self.assertEqual(other.reconcile(world)["status"], "success")
        self.assertFalse(executor.has_pending)

    def test_failed_post_action_observation_stays_unknown_until_resync(self):
        class FailingVerificationAPI(FakeAPI):
            fail = False
            def act(self, name, args):
                result = super().act(name, args)
                self.fail = True
                return result
            def observe(self, name, args=None):
                if name == "inventory" and self.fail:
                    raise TransportError("背包查询超时")
                return super().observe(name, args)
        api, world, executor = self.make_executor(FailingVerificationAPI())
        api.items["oak_planks"] = 4
        self.assertEqual(executor.execute(decision(item="crafting_table"), world)["status"], "unknown")
        api.fail = False
        self.assertEqual(executor.reconcile(world)["status"], "success")
        self.assertEqual(api.actions, ["craft"])

    def test_status_is_refreshed_after_planning_before_any_action(self):
        class StatusAPI(FakeAPI):
            override = {}
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result.update(self.override)
                return result
        for override, code in [({"ready": False}, "not_ready"), ({"alive": False}, "dead"),
                               ({"busy": "dig"}, "busy"), ({"ready": None}, "not_ready")]:
            with self.subTest(override=override):
                api, world, executor = self.make_executor(StatusAPI())
                api.items["oak_planks"] = 4
                api.override = override
                result = executor.execute(decision(item="crafting_table"), world)
                self.assertEqual(result["error"]["code"], code)
                self.assertEqual(api.actions, [])

    def test_dig_rechecks_stale_block_and_records_fresh_evidence(self):
        api, world, executor = self.make_stale_block()
        original = deepcopy(world["blocks"][0]["source"])
        observe = api.observe

        def read_block(name, args=None):
            if name == "get_block":
                self.assertEqual(api.actions, [])
                return {"pos": api.wood_pos, "name": "oak_log", "diggable": True}
            return observe(name, args)

        with patch.object(api, "observe", side_effect=read_block) as observed:
            result = executor.execute(decision("dig", pos=api.wood_pos, collect=True), world)
        self.assertEqual(result["status"], "success")
        self.assertEqual(api.actions, ["dig"])
        self.assertEqual([call.args[1] for call in observed.call_args_list if call.args[0] == "get_block"],
                         [{"pos": api.wood_pos}])
        source = world["blocks"][0]["source"]
        self.assertEqual(source["endpoint"], "get_block")
        self.assertGreater(source["observed_at"], original["observed_at"])
        self.assertEqual(world["observations"][original["observation_id"]]["observed_at"], original["observed_at"])

    def test_dig_stops_when_stale_block_cannot_be_confirmed(self):
        for case, code in (("changed", "invalid_target"), ("wrong_pos", "transport_error"),
                           ("not_loaded", "not_loaded"), ("dimension_changed", "ungrounded_target")):
            with self.subTest(case=case):
                api, world, executor = self.make_stale_block()
                observe = api.observe
                checked = False

                def read_block(name, args=None):
                    nonlocal checked
                    if name == "get_block":
                        checked = True
                        if case == "not_loaded":
                            raise MinecraftError("not_loaded")
                        return {"pos": [3, 64, 0] if case == "wrong_pos" else api.wood_pos,
                                "name": "air" if case == "changed" else "oak_log"}
                    result = observe(name, args)
                    if name == "status" and checked and case == "dimension_changed":
                        result["dimension"] = "the_nether"
                    return result

                with patch.object(api, "observe", side_effect=read_block):
                    result = executor.execute(decision("dig", pos=api.wood_pos), world)
                self.assertTrue(checked)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"]["code"], code)
                self.assertEqual(api.actions, [])
                self.assertFalse(executor.has_pending)

    def test_dig_rejects_invalid_evidence_without_rechecking(self):
        for case in ("future", "cross_dimension", "forged", "summary_only", "invalidated"):
            with self.subTest(case=case):
                api, world, executor = self.make_stale_block()
                block = world["blocks"][0]
                if case == "future":
                    source = block["source"]
                    stamp = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
                    source["observed_at"] = stamp
                    world["observations"][source["observation_id"]]["observed_at"] = stamp
                elif case == "cross_dimension":
                    source = block["source"]
                    source["dimension"] = "nether"
                    world["observations"][source["observation_id"]]["dimension"] = "nether"
                elif case == "forged":
                    block["pos"] = [3, 64, 0]
                    api.wood_pos = [3, 64, 0]
                elif case == "summary_only":
                    world.pop("observations")
                else:
                    block["invalidated"] = "consumed"
                with patch.object(api, "observe", wraps=api.observe) as observed:
                    result = executor.execute(decision("dig", pos=api.wood_pos, collect=True), world)
                self.assertEqual(result["error"]["code"], "ungrounded_target")
                self.assertNotIn("get_block", [call.args[0] for call in observed.call_args_list])
                self.assertEqual(api.actions, [])

    def test_successful_dig_checks_inventory_and_invalidates_consumed_target(self):
        api, world, executor = self.make_executor()
        result = executor.execute(decision("dig", pos=api.wood_pos, collect=True), world)
        self.assertEqual(result["status"], "success")
        self.assertEqual(world["inventory"]["counts"], {"oak_log": 1})
        self.assertEqual(world["blocks"][0]["invalidated"], "consumed")
        self.assertEqual(executor.execute(decision("dig", pos=api.wood_pos), world)["error"]["code"], "ungrounded_target")
        self.assertEqual(api.actions, ["dig"])

    def test_stone_requires_pickaxe_and_cobblestone_gain(self):
        class StoneAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"name": "stone", "pos": self.wood_pos}]}
                return super().observe(name, args)
            def act(self, name, args):
                self.actions.append(name)
                return {"dug": "stone", "gained": {}}
        api, world, executor = self.make_executor(StoneAPI())
        request = decision("dig", pos=api.wood_pos, collect=True)
        self.assertEqual(executor.execute(request, world)["error"]["code"], "missing_tool")
        self.assertEqual(api.actions, [])
        api.items["wooden_pickaxe"] = 1
        result = executor.execute(request, world)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["error"]["code"], "pickup_pending")
        self.assertTrue(result["verification"]["block_verified"])
        self.assertEqual(api.actions, ["dig"])

    def test_grass_block_requires_verified_dirt_gain(self):
        class GrassAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"name": "grass_block", "pos": self.wood_pos}]}
                return super().observe(name, args)

            def act(self, name, args):
                if self.collect:
                    self.items["dirt"] += 1
                return {"dug": "grass_block", "gained": {"dirt": 1}}

        for collect in (True, False):
            with self.subTest(collect=collect):
                api = GrassAPI()
                api.collect = collect
                api.items["dirt"] = 2
                api, world, executor = self.make_executor(api)
                result = executor.execute(decision("dig", pos=api.wood_pos, collect=True), world)
                self.assertEqual(result["status"], "success" if collect else "partial")
                self.assertEqual(result["verification"]["after"]["dirt"], 3 if collect else 2)

    def test_iron_and_deepslate_iron_use_verified_reported_drop(self):
        class OreAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"name": self.block, "pos": self.wood_pos}]}
                return super().observe(name, args)

            def act(self, name, args):
                self.actions.append(name)
                self.items.update(self.collected)
                self.sent_args = args
                return {"dug": self.block, "gained": self.claimed}

        for block in ("iron_ore", "deepslate_iron_ore"):
            for collected, claimed, status, error in (
                ({"raw_iron": 2}, {"raw_iron": 3}, "success", None),
                ({}, {"raw_iron": 1}, "partial", "pickup_pending"),
                ({"dirt": 1}, {"dirt": 1}, "partial", "expected_item_not_collected"),
            ):
                with self.subTest(block=block, collected=collected):
                    api = OreAPI()
                    api.block, api.collected, api.claimed = block, collected, claimed
                    api.items.update(wooden_pickaxe=1, raw_iron=5)
                    api, world, executor = self.make_executor(api)
                    request = decision("dig", pos=api.wood_pos, collect=True, expected_item="raw_iron")
                    rejected = executor.execute(request, world)
                    self.assertEqual(rejected["error"]["details"]["required"], "stone_pickaxe")
                    self.assertEqual(api.actions, [])
                    api.items.update(stone_pickaxe=1)
                    result = executor.execute(request, world)
                    self.assertEqual(result["status"], status)
                    self.assertEqual((result["error"] or {}).get("code"), error)
                    self.assertEqual(result["verification"]["collected"], collected)
                    self.assertEqual(result["verification"]["expected_item"], "raw_iron")
                    self.assertTrue(result["verification"]["block_verified"])
                    self.assertNotIn("expected_item", api.sent_args)
                    self.assertEqual(world["blocks"][0]["invalidated"], "consumed")

    def test_movement_uses_observed_position_instead_of_response_claim(self):
        class MovingAPI(FakeAPI):
            move = False
            pos = [0, 64, 0]
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["pos"] = list(self.pos)
                return result
            def act(self, name, args):
                self.actions.append(name)
                if self.move:
                    self.pos = list(self.wood_pos)
                return {"pos": list(self.wood_pos)}
        for moves in (False, True):
            with self.subTest(moves=moves):
                api, world, executor = self.make_executor(MovingAPI())
                api.move = moves
                result = executor.execute(decision("move_to", x=2, z=0, range=0.5), world)
                self.assertEqual(result["status"], "success" if moves else "failed")

    def test_walk_verifies_pathfinder_cells_and_3d_near_distance(self):
        target = [-12277, 79, -12283]

        class WalkingAPI(FakeAPI):
            pos = [-12273.5, 82, -12278.5]

            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"name": "crafting_table", "pos": target}]}
                response = super().observe(name, args)
                if name == "status":
                    response["pos"] = self.pos
                return response

            def act(self, name, args):
                self.pos = self.arrival
                return {"pos": target}

        for label, args, arrival, expected in (
                ("真实日志终点", {"pos": target, "range": 2}, [-12275.5, 79, -12281.5], "success"),
                ("三维近距离快路径", {"pos": target, "range": 2}, [-12275, 79, -12282], "success"),
                ("水平移动忽略高度", {"x": target[0], "z": target[2], "range": 2},
                 [-12275.5, 92, -12281.5], "success"),
                ("三维移动检查高度", {"pos": target, "range": 2}, [-12275.5, 92, -12281.5], "failed"),
                ("默认范围为一格", {"pos": target}, [-12275, 79, -12283], "failed"),
        ):
            with self.subTest(label=label):
                api, world, executor = self.make_executor(WalkingAPI())
                api.arrival = arrival
                result = executor.execute(decision("move_to", **args), world)
                self.assertEqual(result["status"], expected)

    def test_stale_pickup_refreshes_entity_and_verifies_inventory(self):
        for selector in ({"pos": [2.1, 64, -0.2]}, {"entity_id": 9}, {"x": 2.1, "y": 64, "z": -0.2}):
            with self.subTest(selector=selector):
                api, world, executor = self.make_stale_drop()
                api.drop["pos"] = [3.4, 63, 0.35]
                result = executor.execute(decision("move_to", **selector, range=2, timeout=3000), world)
                self.assertEqual(result["status"], "success")
                self.assertEqual(api.actions, ["move_to"])
                self.assertEqual(api.seen_args, {"x": 3.4, "y": 63, "z": 0.35, "range": 0.5, "timeout": 3000})
                self.assertEqual(result["verification"]["kind"], "inventory_gain")
                self.assertEqual(result["verification"]["before"], {})
                self.assertEqual(result["verification"]["after"], {"birch_log": 1})

    def test_pickup_requires_the_same_drop_in_the_new_observation(self):
        for change in ("gone", "different_item", "different_dimension", "missing_proof"):
            with self.subTest(change=change):
                api, world, executor = self.make_stale_drop()
                if change == "gone":
                    api.drop = None
                elif change == "different_item":
                    api.drop["item"] = "oak_logx1"
                elif change == "different_dimension":
                    api.dim = "the_nether"
                else:
                    world["observations"].pop(world["entities"][0]["source"]["observation_id"])
                result = executor.execute(decision("move_to", entity_id=9), world)
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["error"]["code"],
                                 "no_such_entity" if change in {"gone", "different_item"} else "ungrounded_target")
                self.assertEqual(api.actions, [])

    def test_arrival_without_item_gain_does_not_verify_pickup(self):
        api, world, executor = self.make_executor(DropAPI())
        api.collect = False
        api.items["birch_log"] = 1
        result = executor.execute(decision("move_to", entity_id=9), world)
        self.assertEqual(api.actions, ["move_to"])
        self.assertEqual(api.pos, api.drop["pos"])
        self.assertEqual(result["error"]["code"], "postcondition_failed")
        self.assertFalse(result["verification"]["verified"])

    def test_generic_planks_id_and_administrative_actions_are_refused(self):
        api, world, executor = self.make_executor()
        self.assertEqual(executor.execute(decision(item="planks"), world)["error"]["code"], "unsupported_recipe")
        for action in ("disconnect", "connect", "chat", "stop"):
            self.assertEqual(executor.execute(decision(action), world)["status"], "failed")
        self.assertEqual(api.actions, [])

    def test_malformed_item_and_equipment_slot_do_not_crash_or_send_action(self):
        api, world, executor = self.make_executor()
        api.items["wooden_pickaxe"] = 1
        self.assertEqual(executor.execute(decision(item=["crafting_table"]), world)["status"], "failed")
        self.assertEqual(executor.execute(decision("equip", item="wooden_pickaxe", slot=[]), world)["status"], "failed")
        self.assertEqual(api.actions, [])

    def test_unexpected_skill_arguments_are_refused_before_api_calls(self):
        api, world, executor = self.make_executor()
        api.items["oak_planks"] = 4
        result = executor.execute(decision(item="crafting_table", command="/give"), world)
        self.assertEqual(result["error"]["code"], "invalid_decision")
        self.assertEqual(api.actions, [])

    def test_xyz_placement_coordinates_cannot_bypass_support_evidence(self):
        api, world, executor = self.make_executor()
        api.items["crafting_table"] = 1
        result = executor.execute(decision("place", item="crafting_table", x=999, y=64, z=999), world)
        self.assertEqual(result["error"]["code"], "ungrounded_target")
        self.assertEqual(api.actions, [])

    def test_client_lock_is_shared_between_executors(self):
        api, world, executor = self.make_executor()
        other = Executor(api)
        with executor.context.lock:
            self.assertEqual(other.execute(decision(item="crafting_table"), world)["error"]["code"], "busy")
        self.assertEqual(api.actions, [])

    def test_read_only_queries_still_work_while_an_action_is_unknown(self):
        api, world, executor = self.make_executor()
        executor.context.pending = {"decision": decision(item="crafting_table")}
        self.assertEqual(executor.execute(decision("inventory"), world)["status"], "success")
        self.assertTrue(executor.has_pending)

    def test_zero_remaining_budget_prevents_action(self):
        api, world, executor = self.make_executor()
        result = executor.execute(decision(item="crafting_table"), world, deadline=0)
        self.assertEqual(result["error"]["code"], "time_budget")
        self.assertEqual(api.actions, [])

    def test_plank_batches_mixed_materials_and_tool_requirements(self):
        plan = prepare_craft({"item": "birch_planks", "count": 1}, {"counts": {"birch_log": 1}})
        self.assertEqual(plan["expected_output"], 4)
        prepare_craft({"item": "crafting_table"}, {"counts": {"birch_planks": 2, "oak_planks": 2}})
        with self.assertRaises(MinecraftError):
            prepare_craft({"item": "wooden_pickaxe"}, {"counts": {"birch_planks": 2, "stick": 4}})
        self.assertTrue(prepare_craft({"item": "stone_pickaxe"},
                                     {"counts": {"cobblestone": 3, "stick": 2}})["needs_table"])

    def test_eating_and_equipping_have_inventory_or_slot_verification(self):
        class ItemAPI(FakeAPI):
            held = None
            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["held"] = self.held
                return result
            def act(self, name, args):
                self.actions.append(name)
                if name == "use_item":
                    self.items[args["item"]] -= 1
                else:
                    self.held = {"name": args["item"], "count": 1}
                return {}
        api, world, executor = self.make_executor(ItemAPI())
        api.items.update(bread=1, wooden_pickaxe=1)
        self.assertEqual(executor.execute(decision("use_item", item="bread"), world)["status"], "success")
        api.items["chicken"] = 1
        food = food_decision(observe_world(api))
        self.assertEqual(food["args"], {"item": "chicken"})
        eaten = executor.execute(food, world)
        self.assertEqual(eaten["status"], "success")
        self.assertEqual(eaten["verification"]["after"].get("chicken", 0), 0)
        self.assertEqual(executor.execute(decision("equip", item="wooden_pickaxe", slot="hand"), world)["status"], "success")

    def test_placement_checks_block_and_inventory_not_just_acknowledgement(self):
        class PlaceAPI(FakeAPI):
            placed = False
            def observe(self, name, args=None):
                if name == "get_block":
                    return {"name": "crafting_table" if self.placed else "air", "pos": args["pos"]}
                return super().observe(name, args)
            def act(self, name, args):
                self.actions.append(name)
                self.items["crafting_table"] -= 1
                self.placed = True
                return {"placed": "crafting_table", "pos": [2, 65, 0]}
        api, world, executor = self.make_executor(PlaceAPI())
        api.items["crafting_table"] = 1
        result = executor.execute(decision("place", item="crafting_table", pos=[2, 65, 0]), world)
        self.assertEqual(result["status"], "success")
        self.assertTrue(any(entry["name"] == "crafting_table" for entry in world["blocks"]))
