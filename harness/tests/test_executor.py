"""成员 C 执行器的游戏效果、来源证据和故障注入测试。"""
from copy import deepcopy
from unittest import TestCase

from mcagent.api import MinecraftError, TransportError
from mcagent.executor import Executor
from mcagent.perception import observe_world
from mcagent.runner import FakeAPI
from mcagent.skills.crafting import prepare_craft


def decision(action="craft", **args):
    return {"reason": "执行器测试", "action": action, "args": args}


class ExecutorTest(TestCase):
    def make_executor(self, api=None):
        api = api or FakeAPI()
        return api, observe_world(api), Executor(api, sleep=lambda _: None, verification_interval=0)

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

    def test_cancellation_checks_server_release_and_never_reissues_the_original_write(self):
        class BusyCraft(FakeAPI):
            busy = None

            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result["busy"] = self.busy
                return result

            def act(self, name, args):
                if name == "stop":
                    self.actions.append(name)
                    if self.released:
                        self.busy = None
                    return {"started": True, "released": self.released}
                super().act(name, args)
                self.busy = name
                raise TransportError("craft response lost")

        for released in (True, False):
            with self.subTest(released=released):
                api, world, executor = self.make_executor(BusyCraft())
                api.items["oak_planks"] = 4
                api.released = released
                request = decision(item="crafting_table")
                self.assertEqual(executor.execute(request, world)["status"], "unknown")
                self.assertEqual(executor.execute(request, world)["error"]["code"], "pending_action")
                outcome = executor.reconcile(world, cancel_busy=True)
                self.assertEqual(outcome["status"], "success" if released else "unknown")
                self.assertEqual(executor.has_pending, not released)
                self.assertEqual(api.actions, ["craft", "stop"])
                self.assertEqual(api.items["crafting_table"], 1)

    def test_interrupted_action_preserves_original_error_for_replanning(self):
        class InterruptedAPI(FakeAPI):
            def act(self, name, args):
                self.actions.append(name)
                raise MinecraftError("interrupted", "角色动作被打断", {"cause": "damage", "health": 18})
        api, world, executor = self.make_executor(InterruptedAPI())
        api.items["oak_planks"] = 4
        result = executor.execute(decision(item="crafting_table"), world)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["error"]["code"], "interrupted")
        self.assertEqual(result["error"]["details"]["cause"], "damage")
        self.assertFalse(executor.has_pending)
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

    def test_cross_dimension_and_forged_targets_are_refused(self):
        for case in ("cross_dimension", "forged", "summary_only"):
            with self.subTest(case=case):
                api, world, executor = self.make_executor()
                if case == "cross_dimension":
                    for entry in world["blocks"]:
                        entry["source"]["dimension"] = "nether"
                elif case == "forged":
                    world["blocks"][0]["pos"] = [999, 64, 0]
                    api.wood_pos = [999, 64, 0]
                else:
                    world.pop("observations")
                result = executor.execute(decision("dig", pos=api.wood_pos, collect=True), world)
                self.assertEqual(result["error"]["code"], "ungrounded_target")
                self.assertEqual(api.actions, [])

    def test_expired_dig_target_is_rechecked_before_writing(self):
        class RecheckAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "get_block":
                    return {"name": self.block, "pos": args["pos"]}
                return super().observe(name, args)

        for block in ("oak_log", "air"):
            with self.subTest(block=block):
                api, world, executor = self.make_executor(RecheckAPI())
                api.block = block
                old_stamp = "2000-01-01T00:00:00+00:00"
                world["blocks"][0]["source"]["observed_at"] = old_stamp
                for entry in world["observations"].values():
                    entry["observed_at"] = old_stamp
                outcome = executor.execute(decision("dig", pos=api.wood_pos), world)
                if block == "oak_log":
                    self.assertEqual(outcome["status"], "success")
                    self.assertEqual(api.actions, ["dig"])
                else:
                    self.assertEqual(outcome["error"]["code"], "invalid_target")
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
        failure = executor.execute(request, world)["error"]
        self.assertEqual(failure["code"], "postcondition_failed")
        self.assertTrue(failure["details"]["block_verified"])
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
                self.assertEqual(result["status"], "success" if collect else "failed")
                self.assertEqual(result["verification"]["after"]["dirt"], 3 if collect else 2)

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

    def test_local_walk_requires_standing_on_target_cell(self):
        class AdjacentAPI(FakeAPI):
            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"name": "air", "pos": [0, 64, 0]}]}
                response = super().observe(name, args)
                if name == "status":
                    response.update(pos=[-0.1, 64, 0], on_ground=True)
                return response

            def act(self, name, args):
                self.sent = args
                return {"pos": [0, 64, 0]}

        api, world, executor = self.make_executor(AdjacentAPI())
        result = executor.execute(decision("move_to", pos=[0, 64, 0], range=0.5,
                                           arrive_within=0.9, land_on_block=True), world)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["verification"]["actual_block"], [-1, 64, 0])
        self.assertEqual(api.sent, {"pos": [0, 64, 0], "range": 0.5})

    def test_dry_scout_does_not_accept_a_horizontal_arrival_in_water(self):
        class Flooded(FakeAPI):
            pos = [0.5, 64, 0.5]
            wet = False

            def observe(self, name, args=None):
                result = super().observe(name, args)
                if name == "status":
                    result.update(pos=self.pos, in_water=self.wet, on_ground=not self.wet)
                return result

            def act(self, name, args):
                self.pos = [24, 62, 8]
                self.wet = True
                return {"pos": self.pos}

        api, world, _ = self.make_executor(Flooded())
        executor = Executor(api, sleep=lambda _: None, defend_while_working=True)
        outcome = executor.execute(decision("move_to", x=24, z=8, range=2, scout=True, arrive_within=3), world)
        self.assertEqual(outcome["error"]["code"], "wet_route")
        self.assertTrue(outcome["verification"]["arrived_in_water"])

    def test_evasion_checks_clearance_and_steers_from_the_actual_position(self):
        class Ledge(FakeAPI):
            pos = [0.85, 64, 0.2]
            blocked = False

            def observe(self, name, args=None):
                if name == "get_block":
                    pos = args["pos"]
                    block = "stone" if pos[1] == 63 or self.blocked else "air"
                    return {"name": block, "pos": pos}
                reply = super().observe(name, args)
                if name == "status":
                    reply.update(pos=self.pos, on_ground=True, in_water=False)
                return reply

            def act(self, name, args):
                self.actions.append(args)
                self.pos = [1.5, 64, 0.5]
                return {"pos": self.pos}

        for blocked, probe in ((False, True), (True, True), (False, False), (True, False)):
            with self.subTest(blocked=blocked, probe=probe):
                api, world, executor = self.make_executor(Ledge())
                api.blocked = blocked
                move = decision("control", forward=True, jump=True, yaw=0, ms=400,
                                land_at=[1, 64, 0], check_landing=probe)
                result = executor.execute(move, world)
                if blocked:
                    self.assertEqual(result["error"]["code"], "path_not_found")
                    self.assertEqual(api.actions, [])
                else:
                    self.assertEqual(result["status"], "success")
                    self.assertFalse(api.actions[0]["jump"])
                    self.assertNotEqual(api.actions[0]["yaw"], 0)
                    self.assertLess(api.actions[0]["ms"], 400)

    def test_escape_continues_during_knockback_and_counts_distance_gained(self):
        class Corridor(FakeAPI):
            pos = [0.5, 64.3, 0.5]
            blocked = False

            def observe(self, name, args=None):
                if name == "get_block":
                    pos = args["pos"]
                    block = "stone" if pos[1] == 63 or (self.blocked and pos == [1, 64, 0]) else "air"
                    return {"name": block, "pos": pos}
                reply = super().observe(name, args)
                if name == "status":
                    reply.update(pos=self.pos, on_ground=False, in_water=False)
                return reply

            def act(self, name, args):
                self.actions.append(args)
                self.pos = [1.8, 64.2, 0.5]
                return {"pos": self.pos}

        for blocked in (False, True):
            with self.subTest(blocked=blocked):
                api = Corridor()
                api.has_wood = False
                api, world, executor = self.make_executor(api)
                api.blocked = blocked
                move = decision("control", forward=True, jump=False, yaw=0, ms=400, sprint=True,
                                land_at=[2, 64, 0], escape_from=[[-1, 64, 0.5]])
                result = executor.execute(move, world)
                if blocked:
                    self.assertEqual(result["error"]["code"], "path_not_found")
                    self.assertEqual(api.actions, [])
                else:
                    self.assertEqual(result["status"], "success")
                    self.assertGreater(result["verification"]["escape_gain"], 1)
                    self.assertTrue(api.actions[0]["sprint"])
                    self.assertNotIn("escape_from", api.actions[0])

    def test_escape_rebases_after_knockback_and_holds_sprint_across_four_blocks(self):
        class Corridor(FakeAPI):
            pos = [0.5, 64, 0.5]
            held = False

            def observe(self, name, args=None):
                if name == "find_blocks":
                    return {"blocks": [{"name": "stone" if y == 63 else "air", "pos": [x, y, 0]}
                                       for x in range(1, 5) for y in (63, 64, 65)]}
                result = super().observe(name, args)
                if name == "status":
                    if self.held:
                        self.pos = [self.pos[0] + 1, 64, 0.5]
                    result.update(pos=self.pos, food=20, on_ground=False,
                                  held_controls={"keys": ["forward", "sprint"]} if self.held else None)
                return result

            def act(self, name, args):
                self.actions.append(args)
                self.held = args.get("forward", False)
                return {"held": ["forward", "sprint"]} if self.held else {"released": True}

        api, world, executor = self.make_executor(Corridor())
        stale = decision("control", forward=True, land_at=[0, 64, 0], escape_from=[[-2, 64, 0.5]])
        result = executor.execute(stale, world)
        self.assertEqual(result["status"], "success")
        self.assertEqual(result["verification"]["target_pos"], [4, 64, 0])
        self.assertGreaterEqual(result["verification"]["escape_gain"], 4)
        self.assertEqual(len(api.actions), 2)
        self.assertFalse(api.actions[0]["wait"])
        self.assertTrue(api.actions[0]["sprint"])
        self.assertEqual(api.actions[0]["stop_on"], ["death"])
        self.assertEqual(api.actions[0]["ms"], 740)
        self.assertEqual(api.actions[1], {"wait": False})

    def test_escape_turns_and_steps_down_without_releasing_between_segments(self):
        class Turn(FakeAPI):
            pos = [0.5, 64, 0.5]
            held = False
            route = {(1, 63, 0): "stone", (1, 62, -1): "stone"}

            def observe(self, name, args=None):
                if name == "get_block":
                    pos = args["pos"]
                    return {"pos": pos, "name": self.route.get(tuple(pos), "air")}
                if name == "get_entities":
                    return {"entities": [{"id": 9, "name": "zombie", "type": "hostile", "pos": [-2, 64, 0.5]}]}
                result = super().observe(name, args)
                if name == "status":
                    result.update(pos=self.pos, food=20, on_ground=True,
                                  held_controls={"keys": ["forward"]} if self.held else None)
                return result

            def act(self, name, args):
                self.actions.append(args)
                self.held = args.get("forward", False)
                if not self.held:
                    return {"released": True}
                self.pos = [1.5, 64, 0.5] if len(self.actions) == 1 else [1.5, 63, -0.5]
                return {"held": ["forward"], "release_in_ms": args["ms"]}

        api, world, executor = self.make_executor(Turn())
        step = decision("control", forward=True, land_at=[1, 64, 0], escape_from=[[-2, 64, 0.5]],
                        escape_route=[[1, 63, -1]])
        result = executor.execute(step, world)
        self.assertEqual(result["status"], "success")
        self.assertEqual([hold["target"] for hold in result["result"]["holds"]], [[1, 64, 0], [1, 63, -1]])
        self.assertEqual(result["verification"]["actual_pos"], [1.5, 63, -0.5])
        self.assertEqual([args.get("forward", False) for args in api.actions], [True, True, False])

    def test_escape_skips_a_crossed_waypoint_and_checks_the_same_live_pursuer(self):
        class Pursuit(FakeAPI):
            pos = [0.5, 64, 0.5]
            held = False
            segments = 0
            route = ([2.4, 64, 0.5], [3.5, 64, 0.5], [3.5, 63, -0.5])

            def observe(self, name, args=None):
                if name == "get_block":
                    pos = args["pos"]
                    support = tuple(pos) in {(1, 63, 0), (2, 63, 0), (3, 63, 0), (3, 62, -1)}
                    return {"pos": pos, "name": "stone" if support else "air"}
                if name == "get_entities":
                    enemy = [3.5, 63, 0.5] if self.segments == 3 else [-2, 64, 0.5]
                    return {"entities": [{"id": 9, "name": "spider", "type": "hostile", "pos": enemy}]}
                result = super().observe(name, args)
                if name == "status":
                    result.update(pos=self.pos, on_ground=True, health=17 if self.segments == 3 else 19,
                                  held_controls={"keys": ["forward"]} if self.held else None)
                return result

            def act(self, name, args):
                self.actions.append(args)
                self.held = args.get("forward", False)
                if self.held:
                    self.pos = self.route[self.segments]
                    self.segments += 1
                    return {"held": ["forward"], "release_in_ms": args["ms"]}
                return {"released": True}

        api, world, executor = self.make_executor(Pursuit())
        action = decision("control", forward=True, land_at=[1, 64, 0], escape_from=[[-2, 64, 0.5]],
                          escape_route=[[2, 64, 0], [3, 64, 0], [3, 63, -1]])
        result = executor.execute(action, world)
        self.assertEqual(result["status"], "success")
        self.assertEqual([hold["target"] for hold in result["result"]["holds"]],
                         [[1, 64, 0], [3, 64, 0], [3, 63, -1]])
        self.assertEqual([args.get("forward", False) for args in api.actions], [True, True, True, False])
        self.assertLess(result["verification"]["pursuer_gain"], 0)
        self.assertTrue(result["verification"]["escape_took_damage"])
        self.assertFalse(result["verification"]["escape_clear"])

    def test_hot_floor_takes_priority_and_checks_the_dry_endpoint_before_moving(self):
        from mcagent.curriculum import CurriculumPlanner
        from mcagent.skills.navigation import waypoint_walk

        class Ledge(FakeAPI):
            pos = [0.5, 64, 0.5]

            def observe(self, name, args=None):
                if name == "get_block":
                    return {"pos": args["pos"], "name": "stone" if args["pos"] == [2, 63, 0] else "air"}
                result = super().observe(name, args)
                if name == "status":
                    result.update(pos=self.pos, on_ground=True, in_water=False)
                if name == "find_blocks":
                    result = {"blocks": [{"pos": [2, 63, 0], "name": "stone"}]}
                return result

            def act(self, name, args):
                self.actions.append(args)
                self.pos = [2.5, 64, 0.5]
                return {"pos": self.pos}

        api, world, executor = self.make_executor(Ledge())
        world["events"]["events"] = [{"seq": 1, "type": "hurt", "source": "hot_floor"}]
        action = CurriculumPlanner(goal_item="raw_iron").decide({"world": world})
        self.assertEqual(action, {"reason": "leave_hazard hot_floor", "action": "move_to",
                                  "args": waypoint_walk((2, 64, 0))})
        result = executor.execute(action, world)
        self.assertEqual(result["status"], "success")
        self.assertEqual(api.actions, [{"pos": [2, 64, 0], "range": 0.5, "timeout": 2000, "stop_on": ["death"]}])

    def test_entity_pickup_target_is_refreshed_by_id(self):
        class DropAPI(FakeAPI):
            entity_pos = [2, 64, 0]
            seen_args = None
            pos = [0, 64, 0]
            def observe(self, name, args=None):
                if name == "get_entities":
                    return {"entities": [{"id": 9, "name": "item", "type": "item", "pos": list(self.entity_pos)}]}
                result = super().observe(name, args)
                if name == "status":
                    result["pos"] = list(self.pos)
                return result
            def act(self, name, args):
                self.actions.append(name)
                self.seen_args = dict(args)
                self.pos = list(self.entity_pos)
                return {"pos": list(self.pos)}
        api, world, executor = self.make_executor(DropAPI())
        api.entity_pos = [3, 64, 0]
        result = executor.execute(decision("move_to", x=2, y=64, z=0, range=0.5), world)
        self.assertEqual(result["status"], "success")
        self.assertEqual(api.seen_args, {"x": 3, "y": 64, "z": 0, "range": 0.5})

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
