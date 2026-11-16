import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mcagent.api import MinecraftClient, MinecraftError, TransportError, validate_action
from mcagent.planner import decode_decision
from mcagent.runner import FakeAPI, Runner, ScriptedPlanner


class HarnessTest(unittest.TestCase):
    def test_offline_progression(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "trace.jsonl"
            api = FakeAPI()
            result = Runner(api, ScriptedPlanner(), max_steps=10, max_seconds=30,
                            log_file=log, sleep=lambda _: None).run()
            self.assertEqual(result, "complete")
            self.assertEqual(api.items["crafting_table"], 1)
            rows = [json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
            self.assertEqual(sum(x["type"] == "trace" for x in rows), 4)
            self.assertEqual(rows[-1]["type"], "complete")
            self.assertNotIn("token", log.read_text(encoding="utf-8").lower())

    def test_json_fence_and_explanatory_prefix(self):
        code = chr(96) * 3
        for raw in (
            '{"action":"wait","args":{"seconds":1}}',
            f"{code}json\n" + '{"action":"wait","args":{"seconds":1}}' + f"\n{code}",
            'decision: {"action":"wait","args":{"seconds":1}}'
        ):
            self.assertEqual(decode_decision(raw)["action"], "wait")

    def test_forbidden_commands_and_malformed_pos(self):
        for name, args in [
            ("chat", {"message": "   /tp 0 0 0"}),
            ("dig", {"pos": [1, 2]}),
            ("move_to", {"x": float("nan")}),
            ("wait", {"seconds": 999}),
            ("what_is_this", {}),
            ("window/act", {"target": {"pos": [1, 2, 3]}})
        ]:
            with self.subTest(name=name):
                with self.assertRaises(ValueError):
                    validate_action(name, args)
        with self.assertRaises(ValueError):
            decode_decision('{"action":"disconnect","args":{}}')

    def test_no_action_replay_after_transport_timeout(self):
        api = MinecraftClient("https://example.test/api/v1")
        calls = []
        def fake_urlopen(req, timeout):
            calls.append(req.full_url)
            raise TimeoutError("network timeout")
        with patch("mcagent.api.urlopen", side_effect=fake_urlopen):
            with self.assertRaises(TransportError):
                api.act("dig", {"pos": [0, 64, 0]})
        self.assertEqual(len(calls), 1)

    def test_observations_retry_and_business_error(self):
        api = MinecraftClient("https://example.test/api/v1")
        calls = []
        class Response:
            def __init__(self, payload): self.payload = payload
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self): return json.dumps(self.payload).encode()
        def fake(req, timeout):
            calls.append(req.full_url)
            if len(calls) < 3: raise TimeoutError("transient")
            return Response({"ok": True, "result": {"ready": True}})
        with patch("mcagent.api.urlopen", side_effect=fake), patch("mcagent.api.time.sleep"):
            self.assertTrue(api.observe("status")["ready"])
        self.assertEqual(len(calls), 3)
        with patch("mcagent.api.urlopen", return_value=Response(
                {"ok": False, "error": {"code": "missing_ingredients", "message": "need planks"}})):
            with self.assertRaises(MinecraftError) as ctx:
                api.act("craft", {"item": "furnace"})
            self.assertEqual(ctx.exception.code, "missing_ingredients")

    def test_grounded_coordinate_guard(self):
        with tempfile.TemporaryDirectory() as d:
            agent = Runner(FakeAPI(), ScriptedPlanner(), log_file=Path(d)/"log")
            with self.assertRaises(ValueError):
                agent._grounded("dig", {"pos": [999, 10, 3]})
            agent._remember({"blocks": [{"pos": [3, 65, 5]}]})
            agent._grounded("dig", {"pos": [3, 65, 5]})


if __name__ == "__main__":
    unittest.main()
