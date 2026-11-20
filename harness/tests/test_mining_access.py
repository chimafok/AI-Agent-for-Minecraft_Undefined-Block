"""Repeat the blocked ore route and the missing drop scenarios through the harness."""
import json
import tempfile
from math import cos, floor, sin
from pathlib import Path
from unittest import TestCase

from mcagent.api import MinecraftError
from mcagent.curriculum import CurriculumPlanner
from mcagent.runner import FakeAPI, Runner
from test_curriculum import snapshot


class BuriedOre(FakeAPI):
    ore = (2, 65, 0)

    def __init__(self, route_error="stalled", busy_reads=0):
        super().__init__()
        self.items["stone_pickaxe"] = 1
        self.pos = [0.5, 70, 0.5]
        self.terrain = {self.ore: "iron_ore", (1, 67, 0): "stone",
                        (1, 68, 0): "stone", (1, 69, 0): "stone", (2, 66, 0): "stone", (2, 64, 0): "stone"}
        self.writes = []
        self.route_error = route_error
        self.busy_after_error = busy_reads
        self.busy_reads = 0

    def observe(self, name, args=None):
        if name == "status":
            status = {**super().observe(name, args), "pos": self.pos, "on_ground": True}
            if self.busy_reads:
                status["busy"] = "move_to"
                self.busy_reads -= 1
            return status
        if name == "find_blocks":
            types = (args or {}).get("types", self.terrain.values())
            return {"blocks": [{"name": block, "pos": list(pos)} for pos, block in self.terrain.items()
                               if block in types]}
        if name == "get_block":
            return {"name": self.terrain.get(tuple(args["pos"]), "air"), "pos": args["pos"]}
        return super().observe(name, args)

    def act(self, name, args):
        self.writes.append((name, args))
        pos = tuple(args["pos"])
        if name == "move_to":
            if pos == self.ore:
                self.pos = [0.5, 69, 0.5]
                self.busy_reads = self.busy_after_error
                raise MinecraftError(self.route_error, "The direct ore route stopped above the vein",
                                     {"pos": self.pos, "http_status": 200})
            if (pos[0], pos[1] - 1, pos[2]) not in self.terrain or self.terrain.get(pos, "air") != "air":
                raise AssertionError(f"Unusable landing {pos}")
            self.pos = [pos[0] + 0.5, pos[1], pos[2] + 0.5]
            return {"pos": self.pos}
        block = self.terrain.pop(pos)
        if block == "iron_ore":
            self.items["raw_iron"] += 1
            return {"dug": block, "gained": {"raw_iron": 1}}
        if args.get("collect") is not False:
            raise AssertionError("Clearing a passage only requires breaking the block")
        return {"dug": block, "gained": {}}


class MiningAccessTest(TestCase):
    def run_mine(self, api):
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "mine.jsonl"
            runner = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron",
                            keep_connected=True, max_steps=20, log_file=log, sleep=lambda _: None)
            outcome = runner.run()
            rows = [json.loads(line) for line in log.read_text("utf-8").splitlines()]
        self.assertEqual(outcome, "complete", [(row.get("decision"), row.get("error")) for row in rows])
        self.assertEqual(api.writes, [(name, {**args, "stop_on": ["hurt", "death"]}) for name, args in [
            ("move_to", {"pos": list(api.ore), "range": 1, "timeout": 15000}),
            ("dig", {"pos": [1, 69, 0], "collect": False}),
            ("dig", {"pos": [1, 68, 0], "collect": False}),
            ("move_to", {"pos": [1, 68, 0], "range": 0.5, "timeout": 8000}),
            ("move_to", {"pos": [2, 67, 0], "range": 0.5, "timeout": 8000}),
            ("dig", {"pos": list(api.ore), "collect": True}),
        ]])
        verified = [row["execution"]["verification"] for row in rows if row["type"] == "trace"]
        self.assertEqual(sum(v.get("kind") == "block_cleared" and v["verified"] for v in verified), 2)
        self.assertEqual(api.items["raw_iron"], 1)
        self.assertFalse(runner.executor.has_pending)
        return rows

    def test_stalled_ore_route_clears_a_supported_step_then_mines(self):
        self.run_mine(BuriedOre())

    def test_server_timeout_with_idle_actor_replans_immediately(self):
        rows = self.run_mine(BuriedOre(route_error="timeout"))
        first = rows[0]["execution"]
        self.assertEqual(first["status"], "failed")
        self.assertEqual(first["error"]["code"], "timeout")
        self.assertGreater(first["error"]["details"]["distance"], 3)
        self.assertFalse(any(row["type"] == "reconciliation" for row in rows))

    def test_timeout_stays_pending_while_busy_then_replans_when_idle(self):
        rows = self.run_mine(BuriedOre(route_error="timeout", busy_reads=4))
        self.assertEqual(rows[0]["execution"]["status"], "unknown")
        result = next(row for row in rows if row["type"] == "reconciliation")
        self.assertEqual(result["execution"]["status"], "failed")
        self.assertEqual(result["error"]["code"], "timeout")
        self.assertEqual(result["decision"]["args"]["arrive_within"], 3)

    def test_adjacent_ores_share_a_failed_route_and_trigger_exploration(self):
        obs = snapshot([0.5, 70, 0.5], counts={"stone_pickaxe": 1},
                       blocks=[("iron_ore", [0, 47, 0]), ("iron_ore", [1, 47, 1])])
        obs["failed_ore_routes"] = {"raw_iron": [[0, 47, 0]]}
        ore_types = ["iron_ore", "deepslate_iron_ore"]
        obs["recent"] = [{"action": "find_blocks", "args": {"types": ore_types, "radius": radius},
                          "survey_chunk": [0, 0]} for radius in (24, 48, 64)]
        action = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(action["reason"], "scout raw_iron")
        self.assertTrue(action["args"]["scout"])

    def test_failed_route_does_not_skip_the_search_in_the_next_chunk(self):
        obs = snapshot([16.5, 70, 0.5], counts={"stone_pickaxe": 1}, blocks=[])
        obs["failed_ore_routes"] = {"raw_iron": [[0, 47, 0]]}
        ore_types = ["iron_ore", "deepslate_iron_ore"]
        obs["recent"] = [{"action": "find_blocks", "args": {"types": ore_types, "radius": radius},
                          "survey_chunk": [0, 0]} for radius in (24, 48, 64)]
        action = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(action["action"], "find_blocks")
        self.assertEqual(action["args"]["radius"], 24)

    def test_fourteen_block_descent_starts_by_inspecting_the_first_landing(self):
        obs = snapshot([0.5, 72, 0.5], counts={"stone_pickaxe": 1},
                       blocks=[("iron_ore", [0, 58, 0])])
        obs["failed_ore_routes"] = {"raw_iron": [[0, 58, 0]]}
        action = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(action, {"reason": "open_ore_access raw_iron", "action": "get_block",
                                  "args": {"pos": [1, 70, 0]}})

    def test_deep_observed_ore_uses_one_checked_step(self):
        obs = snapshot([0.5, 64, 0.5], counts={"stone_pickaxe": 1},
                       blocks=[("iron_ore", [2, 44, 0])])
        decision = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(decision, {"reason": "open_ore_access raw_iron", "action": "get_block",
                                    "args": {"pos": [1, 62, 0]}})

    def test_opens_a_short_drop_then_collects_the_same_ore(self):
        class CaveLedge(BuriedOre):
            ore = (2, 48, 0)

            def __init__(self):
                super().__init__()
                self.pos = [0.5, 52, 0.5]
                self.terrain = {self.ore: "iron_ore", (0, 51, 0): "stone", (1, 49, 0): "stone",
                                (2, 47, 0): "stone", (2, 49, 0): "air", (2, 50, 0): "air",
                                **{(1, y, 0): "air" for y in range(50, 54)}}

        api = CaveLedge()
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron", max_steps=10,
                            sleep=lambda _: None, log_file=Path(directory) / "cave.jsonl")
            self.assertEqual(runner.run(), "complete")
        self.assertEqual([(name, args["pos"]) for name, args in api.writes],
                         [("move_to", [1, 50, 0]), ("dig", list(api.ore))])
        self.assertEqual(api.items["raw_iron"], 1)

    def test_stages_towards_the_same_ore_before_opening_the_descent(self):
        class SurfaceRoute(BuriedOre):
            ore = (10, 57, 1)

            def __init__(self):
                super().__init__()
                self.pos = [0.5, 67, 0.5]
                self.terrain = {self.ore: "iron_ore", (10, 56, 1): "stone",
                                (10, 58, 1): "air", (10, 59, 1): "air", (10, 60, 1): "air"}
                for x in range(13):
                    y = 67 - max(0, x - 2)
                    self.terrain[x, y - 1, 0] = "stone"
                    for height in range(y, y + 4):
                        self.terrain[x, height, 0] = "air"

            def act(self, name, args):
                if name == "move_to" and tuple(args["pos"]) == self.ore:
                    raise MinecraftError("path_not_found", "The route must lead to a standing point")
                if name == "control":
                    x, y, z = map(floor, self.pos)
                    landing = [x - round(sin(args["yaw"])), y, z - round(cos(args["yaw"]))]
                    return super().act("move_to", {"pos": landing})
                return super().act(name, args)

        api = SurfaceRoute()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "surface.jsonl"
            runner = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron", max_steps=32,
                            sleep=lambda _: None, log_file=path)
            result = runner.run()
            traces = [row for line in path.read_text("utf-8").splitlines() if (row := json.loads(line))["type"] == "trace"]
        self.assertEqual(result, "complete", [(row["decision"], row["error"]) for row in traces])
        self.assertEqual(traces[0]["decision"]["reason"], "seek_ore raw_iron")
        self.assertEqual(traces[0]["planning"]["ore"], list(api.ore))
        self.assertTrue(any(row["decision"]["reason"] == "open_ore_access raw_iron" for row in traces))
        self.assertEqual(api.items["raw_iron"], 1)

    def test_resumes_tracking_the_mined_drop_and_walks_around_a_same_level_wall(self):
        class DroppedOre(BuriedOre):
            ore = (0, 64, -1)
            drop = {"id": 9, "name": "item", "type": "item", "pos": [2.5, 64, 0.5], "item": "raw_ironx1"}

            def __init__(self):
                super().__init__()
                self.pos = [0.5, 64, 0.5]
                self.hostile = False
                self.items["stone_sword"] = 1
                self.terrain = {(x, 63, z): "stone" for x in range(3) for z in (-1, 0, 1)}
                self.terrain.update({self.ore: "iron_ore", (1, 64, 0): "diorite", (1, 65, 0): "diorite",
                                     (1, 64, -1): "diorite", (1, 65, -1): "diorite"})
                self.terrain.update({(x, y, z): "air" for x in range(3) for z in (-1, 0, 1) for y in (64, 65)
                                     if (x, y, z) not in self.terrain})

            def observe(self, name, args=None):
                if name == "get_entities":
                    dropped = self.terrain[self.ore] == "air" and not self.items["raw_iron"]
                    entities = [self.drop] if dropped else []
                    if self.hostile:
                        entities.append({"id": 42, "name": "zombie", "type": "hostile", "pos": [0.5, 64, 2.5]})
                    return {"entities": entities}
                return super().observe(name, args)

            def act(self, name, args):
                self.writes.append((name, args))
                if name == "dig":
                    if tuple(args["pos"]) != self.ore:
                        raise AssertionError("Saw a dry walk-around and still mined a wall")
                    self.terrain[self.ore] = "air"
                    self.hostile = True
                    return {"gained": {}, "interrupted_by": "hurt"}
                if name == "attack":
                    self.hostile = False
                    return {"hits": 1, "killed": True}
                if name == "move_to":
                    return {"pos": self.pos}
                x, y, z = map(floor, self.pos)
                landing = (x - round(sin(args["yaw"])), y, z - round(cos(args["yaw"])))
                if self.terrain[landing] != "air":
                    raise AssertionError(f"Walked into {landing}")
                self.pos = [landing[0] + 0.5, y, landing[2] + 0.5]
                if self.pos == self.drop["pos"]:
                    self.items["raw_iron"] += 1
                return {"pos": self.pos}

        api = DroppedOre()
        with tempfile.TemporaryDirectory() as directory:
            log = Path(directory) / "pickup.jsonl"
            runner = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron",
                            max_steps=20, sleep=lambda _: None, log_file=log)
            self.assertEqual(runner.run(), "complete")
            traces = [row for line in log.read_text("utf-8").splitlines() if (row := json.loads(line))["type"] == "trace"]
        self.assertEqual([name for name, _ in api.writes], ["dig", "attack", "move_to", *["control"] * 4])
        self.assertTrue(traces[0]["execution"]["verification"]["block_verified"])
        self.assertEqual(traces[2]["error"]["details"]["displacement"], 0)
        self.assertEqual({row["observation"]["gathering"]["id"] for row in traces[1:]}, {9})
        self.assertEqual(api.items["raw_iron"], 1)

    def test_pickup_has_priority_after_a_dig_without_inventory_gain(self):
        obs = snapshot([0.5, 64, 0.5], counts={"stone_pickaxe": 1},
                       blocks=[("stone", [1, 64, 0])],
                       entities=[{"id": 7, "name": "item", "type": "other", "pos": [2.2, 63.5, 0.5],
                                  "item": "cobblestonex1"}])
        action = CurriculumPlanner(goal_item="cobblestone").decide(obs)
        self.assertEqual(action["reason"], "open_item_access cobblestone")
        self.assertEqual(action["action"], "get_block")
        self.assertEqual(action["args"], {"pos": [1, 62, 0]})

    def test_builds_a_catch_floor_before_mining_an_ore_over_a_drop(self):
        class Ledge(BuriedOre):
            ore = (1, 63, 0)

            def __init__(self):
                super().__init__()
                self.pos = [0.5, 64, 0.5]
                self.items["dirt"] = 1
                self.terrain = {self.ore: "iron_ore", (0, 63, 0): "stone"}

            def act(self, name, args):
                if name == "place":
                    self.writes.append((name, args))
                    self.items["dirt"] -= 1
                    self.terrain[tuple(args["pos"])] = "dirt"
                    return {"placed": "dirt", "pos": args["pos"]}
                if self.terrain.get((1, 62, 0)) != "dirt":
                    raise AssertionError("Ore should be collected over verified support")
                return super().act(name, args)

        api = Ledge()
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner(api, CurriculumPlanner(goal_item="raw_iron"), goal_item="raw_iron",
                            max_steps=6, sleep=lambda _: None, log_file=Path(directory) / "ledge.jsonl")
            self.assertEqual(runner.run(), "complete")
        self.assertEqual([(name, args["pos"]) for name, args in api.writes],
                         [("place", [1, 62, 0]), ("dig", [1, 63, 0])])

    def test_ore_above_observed_water_is_skipped_for_a_dry_target(self):
        obs = snapshot([0.5, 64, 0.5], counts={"stone_pickaxe": 1},
                       blocks=[("iron_ore", [1, 64, 0]), ("water", [1, 63, 0]),
                               ("iron_ore", [-2, 64, 0])])
        decision = CurriculumPlanner(goal_item="raw_iron").decide(obs)
        self.assertEqual(decision["args"]["pos"], [-2, 64, 0])
