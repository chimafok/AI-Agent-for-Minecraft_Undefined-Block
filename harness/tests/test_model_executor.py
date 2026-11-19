"""Tests for grounding model decisions in the integrated runner."""
import json
import tempfile
import unittest
from pathlib import Path

from mcagent.runner import FakeAPI, Runner
from mcagent.runtime_planner import RuntimePlanner


class ModelExecutorRoutingTest(unittest.TestCase):
    def test_model_dig_requires_observed_coordinates(self):
        class Model:
            timeout = 90
            model = "synthetic"

            def __init__(self, pos):
                self.pos = pos

            def decide(self, observation):
                return {"reason": "Gather wood", "action": "dig",
                        "args": {"pos": self.pos, "collect": True},
                        "observations": [{"endpoint": "get_block",
                                          "args": {"pos": self.pos},
                                          "result": {"pos": self.pos, "name": "oak_log"}}]}

        for observed in (True, False):
            with self.subTest(observed=observed), tempfile.TemporaryDirectory() as directory:
                api = FakeAPI()
                pos = api.wood_pos if observed else [4, 64, 0]
                path = Path(directory) / "trace.jsonl"
                Runner(api, RuntimePlanner(Model(pos)), max_steps=1, log_file=path).run()
                rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
                row = next(row for row in rows if row["type"] == "trace")

                self.assertEqual(row["planning"]["source"], "model")
                if observed:
                    self.assertEqual(api.actions, ["dig"])
                    self.assertEqual(row["execution"]["verification"]["kind"], "dig")
                else:
                    self.assertEqual(api.actions, [])
                    self.assertEqual(row["error"]["code"], "ungrounded_target")

    def test_direct_executor_passes_actions_straight_through(self):
        from mcagent.direct_executor import DirectExecutor

        class Sink:
            def __init__(self):
                self.calls = []

            def act(self, name, args):
                self.calls.append((name, dict(args)))
                return {"ok": True}

            def observe(self, name, args=None):
                self.calls.append((name, dict(args or {})))
                return {"ok": True}

        api = Sink()
        executor = DirectExecutor(api)
        world = {"status": {"ready": True, "alive": True, "pos": [0, 64, 0]},
                 "inventory": {"counts": {}}}
        outcome = executor.execute({"action": "dig",
                                    "args": {"pos": [40, 30, 40]}}, world)
        self.assertEqual(outcome["status"], "success")
        self.assertEqual(api.calls, [("dig", {"pos": [40, 30, 40]})])


if __name__ == "__main__":
    unittest.main()
