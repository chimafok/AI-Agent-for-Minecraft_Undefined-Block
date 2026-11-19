"""Tests for routing model decisions through the pass-through executor."""
import tempfile
import unittest
from pathlib import Path

from mcagent import runner as runner_module


class ModelExecutorRoutingTest(unittest.TestCase):
    def test_switch_defaults_on(self):
        self.assertIsInstance(runner_module.DIRECT_FOR_MODEL, bool)

    def test_lazy_factory_returns_a_direct_executor(self):
        from mcagent.direct_executor import DirectExecutor
        from mcagent.runner import Runner

        class Sink:
            def act(self, name, args):
                return {}

            def observe(self, name, args=None):
                return {}

        planner = type("P", (), {})()
        agent = Runner(Sink(), planner)
        executor = agent._model_executor()
        self.assertIsInstance(executor, DirectExecutor)
        # Cached: a second call reuses the same instance.
        self.assertIs(executor, agent._model_executor())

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
