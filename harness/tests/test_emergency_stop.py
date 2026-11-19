"""Emergency stop: an admin saying "stop" in public chat halts the agent."""
import unittest

from mcagent import runner as runner_module


class FakeAPI:
    def __init__(self, signal=None, raises=False):
        self.signal = signal
        self.raises = raises

    def observe(self, path, args=None):
        if path != "stop_signal":
            raise AssertionError("unexpected observe " + path)
        if self.raises:
            raise RuntimeError("endpoint missing")
        if self.signal is None:
            return {"stop": False, "signal": None}
        return {"stop": True, "signal": self.signal}


class EmergencySignalTest(unittest.TestCase):
    def _runner(self, api):
        agent = runner_module.Runner.__new__(runner_module.Runner)
        agent.api = api
        return agent

    def test_no_signal_returns_none(self):
        agent = self._runner(FakeAPI(signal=None))
        self.assertIsNone(agent._emergency_signal())

    def test_signal_is_returned(self):
        payload = {"player": "AlysaC", "message": "stop",
                   "lastActivity": {"action": "dig", "args": {"pos": [1, 2, 3]}}}
        agent = self._runner(FakeAPI(signal=payload))
        self.assertEqual(agent._emergency_signal(), payload)

    def test_missing_endpoint_is_ignored(self):
        """A remote server without the endpoint must not break the loop."""
        agent = self._runner(FakeAPI(raises=True))
        self.assertIsNone(agent._emergency_signal())

    def test_report_records_what_was_interrupted(self):
        recorded = []
        agent = self._runner(FakeAPI())
        agent.record = recorded.append
        signal = {"player": "AlysaC", "message": "stop",
                  "pos": [10, 64, 10], "health": 20,
                  "lastActivity": {"action": "move_to", "args": {"x": 5}}}
        agent._report_emergency_stop(signal, step=42)
        self.assertEqual(len(recorded), 1)
        entry = recorded[0]
        self.assertEqual(entry["type"], "emergency_stop")
        self.assertEqual(entry["player"], "AlysaC")
        self.assertEqual(entry["step"], 42)
        self.assertEqual(entry["last_action"]["action"], "move_to")

    def test_stop_signal_is_a_legal_observation(self):
        from mcagent.api import validate_observation
        validate_observation("stop_signal", {})


if __name__ == "__main__":
    unittest.main()
