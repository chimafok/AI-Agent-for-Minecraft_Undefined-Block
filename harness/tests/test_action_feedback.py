"""Exercise server interruptions and respawn through the production task loop."""
import json
import tempfile
from pathlib import Path
from unittest import TestCase

from mcagent.api import MinecraftError
from mcagent.curriculum import CurriculumPlanner
from mcagent.runner import FakeAPI, Runner


class Game(FakeAPI):
    first = [1, 64, 0]
    second = [2, 64, 0]

    def __init__(self, interruption):
        super().__init__()
        self.interruption = interruption
        self.trees = [self.first[:], self.second[:]]
        self.digs = []
        self.hostile = False
        self.attacks = []
        self.dig_stops = []
        self.items["wooden_sword"] = 1

    def observe(self, name, args=None):
        if name == "find_blocks":
            return {"blocks": [{"name": "oak_log", "pos": pos} for pos in self.trees]}
        if name == "status":
            return {**super().observe(name, args), "food": 3}
        if name == "get_entities":
            return {"entities": [{"id": 42, "name": "zombie", "type": "hostile", "pos": [0, 64, 2.5]}]
                    if self.hostile else []}
        return super().observe(name, args)

    def act(self, name, args):
        if name == "attack":
            self.attacks.append(args)
            self.hostile = False
            return {"hits": 1, "killed": True}
        if name != "dig":
            return super().act(name, args)
        self.dig_stops.append(args.get("stop_on"))
        pos = args["pos"]
        self.digs.append(pos)
        self.trees.remove(pos)
        if len(self.digs) == 1 and self.interruption:
            self.hostile = True
            if self.interruption == "error":
                raise MinecraftError("interrupted", "Stopped by server", {"cause": "hurt"})
            gained = {}
            if self.interruption == "with_drop":
                self.items["oak_log"] += 1
                gained["oak_log"] = 1
            return {"dug": "oak_log", "gained": gained, "interrupted_by": "hurt"}
        self.items["oak_log"] += 1
        return {"dug": "oak_log", "gained": {"oak_log": 1}}


class ActionFeedbackTest(TestCase):
    def run_game(self, api):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "activity.jsonl"
            result = Runner(api, CurriculumPlanner(goal_item="crafting_table"), keep_connected=True,
                            max_steps=10, sleep=lambda _: None, log_file=path).run()
            rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
        return result, rows

    def test_hurt_during_work_verifies_material_and_defends_before_resuming(self):
        api = Game("with_drop")
        result, rows = self.run_game(api)
        self.assertEqual(result, "complete")
        trace, defense, *_ = [row for row in rows if row["type"] == "trace"]
        self.assertEqual(trace["result"]["interrupted_by"], "hurt")
        self.assertTrue(trace["execution"]["verification"]["verified"])
        self.assertEqual(defense["decision"]["reason"], "defend zombie")
        self.assertEqual(api.dig_stops, [["hurt", "death"]])
        self.assertEqual(api.digs, [api.first])

    def test_observed_hostile_is_attacked_before_any_work(self):
        api = Game(None)
        api.hostile = True
        result, rows = self.run_game(api)
        self.assertEqual(result, "complete")
        first = next(row for row in rows if row["type"] == "trace")
        self.assertEqual(first["decision"]["reason"], "defend zombie")
        self.assertEqual(first["execution"]["verification"]["kind"], "melee")
        self.assertTrue(first["execution"]["verification"]["verified"])
        self.assertEqual(api.attacks, [{"entity_id": 42, "max_hits": 1, "timeout": 1500}])

    def test_interruption_without_material_replans_without_pending_write(self):
        for interruption in ("no_drop", "error"):
            with self.subTest(interruption=interruption):
                api = Game(interruption)
                result, rows = self.run_game(api)
                self.assertEqual(result, "complete")
                trace = next(row for row in rows if row["type"] == "trace")
                self.assertEqual(trace["error"]["code"], "interrupted")
                self.assertEqual(trace["execution"]["status"], "failed")
                self.assertEqual(api.digs, [api.first, api.second])

    def test_server_death_waits_then_continues_from_fresh_inventory(self):
        class RespawningGame(Game):
            def act(self, name, args):
                if not self.digs and name == "dig":
                    self.digs.append(args["pos"])
                    self.trees = [self.second[:]]
                    raise MinecraftError("dead", "Server is respawning")
                return super().act(name, args)

            def observe(self, name, args=None):
                if name == "events" and self.digs:
                    return {"events": [{"seq": 1, "type": "death"}, {"seq": 2, "type": "respawn"}],
                            "last_seq": 2}
                return super().observe(name, args)

        api = RespawningGame(None)
        result, rows = self.run_game(api)
        self.assertEqual(result, "complete")
        self.assertIn("session_resumed", [row["type"] for row in rows])
        self.assertIn("life_changed", [row["type"] for row in rows])
        self.assertEqual(api.digs, [api.first, api.second])
