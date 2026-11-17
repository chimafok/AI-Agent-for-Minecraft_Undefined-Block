"""成员 C 的演示入口默认完全离线，并验证新增工作台。"""
import json
import tempfile
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from mcagent.member_c_demo import WorkbenchModelPlanner, main
from mcagent.runner import FakeAPI


class MemberCDemoTest(TestCase):
    def test_default_demo_does_not_load_credentials_or_make_http_requests(self):
        output = StringIO()
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(output), \
                patch("mcagent.member_c_demo.load_env_file") as load, \
                patch("mcagent.api.urlopen") as network:
            self.assertEqual(main(["--log", str(Path(directory) / "trace.jsonl")]), 0)
        load.assert_not_called()
        network.assert_not_called()
        report = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(report["initial_workbenches"], 0)
        self.assertEqual(report["final_workbenches"], 1)

    def test_existing_workbench_does_not_bypass_new_crafting_demo(self):
        api, output = FakeAPI(), StringIO()
        api.items["crafting_table"] = 1
        with tempfile.TemporaryDirectory() as directory, redirect_stdout(output), \
                patch("mcagent.member_c_demo.FakeAPI", return_value=api):
            self.assertEqual(main(["--log", str(Path(directory) / "trace.jsonl")]), 0)
        report = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(report["goal_count"], 2)
        self.assertEqual(report["final_workbenches"], 2)
        self.assertEqual(api.actions, ["dig", "craft", "craft"])

    def test_live_missing_settings_fails_without_network_or_secret_output(self):
        output = StringIO()
        with patch.dict("os.environ", {}, clear=True), \
                patch("mcagent.member_c_demo.load_env_file"), \
                patch("mcagent.api.urlopen") as network, redirect_stdout(output):
            self.assertEqual(main(["--live"]), 2)
        network.assert_not_called()
        self.assertEqual(json.loads(output.getvalue())["code"], "ValueError")

    def test_model_acceptance_payload_excludes_names_chat_and_raw_evidence(self):
        class CapturingPlanner:
            received = None
            def decide(self, observation):
                self.received = observation
                return {"action": "wait", "args": {"seconds": 1}}
        inner = CapturingPlanner()
        wrapper = WorkbenchModelPlanner(inner)
        snapshot = {"goal": "新增一个工作台", "step": 1,
                    "world": {"status": {"ready": True, "username": "private-name"},
                              "inventory": {"counts": {}, "items": []},
                              "events": {"events": [{"type": "chat", "message": "private-chat"}]},
                              "observations": {"private-evidence": {}},
                              "advancements": ["private-advancement"],
                              "candidates": [{"kind": "block", "name": "birch_log", "pos": [1, 64, 0], "risk": 0.9}]},
                    "recent": [{"action": "status", "result": "private-result"}]}
        wrapper.decide(snapshot)
        payload = json.dumps(inner.received)
        for secret in ("private-name", "private-chat", "private-evidence", "private-result", "private-advancement"):
            self.assertNotIn(secret, payload)
        self.assertNotIn("risk", payload)

    def test_model_acceptance_refuses_unrelated_game_actions(self):
        class UnexpectedPlanner:
            def decide(self, observation):
                return {"action": "place", "args": {"item": "crafting_table"}}
        snapshot = {"goal": "工作台验收", "step": 1, "world": {
            "status": {}, "inventory": {"counts": {}, "items": []}, "candidates": []}}
        with self.assertRaises(ValueError):
            WorkbenchModelPlanner(UnexpectedPlanner()).decide(snapshot)
