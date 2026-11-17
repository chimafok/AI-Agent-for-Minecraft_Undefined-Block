import json
from contextlib import redirect_stdout
from io import BytesIO, StringIO
import tempfile
import unittest
from pathlib import Path
from urllib.error import HTTPError
from unittest.mock import patch

from mcagent.api import MinecraftClient, MinecraftError, TransportError, validate_action
from mcagent.planner import OpenAIPlanner, decode_decision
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

    def test_observation_preserves_slots_counts_and_event_cursor(self):
        class DetailedAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self.event_queries = []

            def observe(self, name, args=None):
                if name == "inventory":
                    return {"items": [{"name": "oak_log", "count": 2, "slot": 9},
                                      {"name": "oak_log", "count": 3, "slot": 10}],
                            "empty_slots": 34, "offhand": None}
                if name == "events":
                    self.event_queries.append(dict(args))
                    return {"events": [{"seq": 7, "type": "spawn"}],
                            "last_seq": 7, "total": 1}
                if name == "advancements":
                    return {"advancements": [{"id": "minecraft:story/root"}]}
                return super().observe(name, args)

        api = DetailedAPI()
        agent = Runner(api, ScriptedPlanner())
        snapshot = agent.observe(1)
        world = snapshot["world"]
        self.assertTrue(world["status"]["ready"])
        self.assertEqual(world["inventory"]["counts"], {"oak_log": 5})
        self.assertEqual([item["slot"] for item in world["inventory"]["items"]], [9, 10])
        self.assertEqual(world["inventory"]["empty_slots"], 34)
        self.assertIn("offhand", world["inventory"])
        self.assertEqual(world["events"]["last_seq"], 7)
        self.assertEqual(world["advancements"], ["minecraft:story/root"])
        self.assertEqual(ScriptedPlanner().decide(snapshot)["action"], "craft")
        agent.observe(4)
        self.assertEqual([query["since"] for query in api.event_queries], [0, 7])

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

    def test_login_identifies_the_harness(self):
        api = MinecraftClient("https://example.test/api/v1")
        class Response:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self): return b'{"ok":true,"token":"test-token"}'
        with patch("mcagent.api.urlopen", return_value=Response()) as request:
            api.login("test-user", "test-password")
        self.assertEqual(api.token, "test-token")
        req = request.call_args.args[0]
        self.assertEqual(req.get_header("User-agent"), "mcagent-harness/1.0")
        self.assertEqual(json.loads(req.data),
                         {"username": "test-user", "password": "test-password"})
        self.assertEqual(request.call_count, 1)

    def test_gateway_problem_details_preserve_http_error(self):
        api = MinecraftClient("https://example.test/api/v1")
        payload = {"title": "Error 1010: Access denied", "status": 403,
                   "detail": "The site owner has blocked access based on your browser's signature.",
                   "cloudflare_error": True}
        response = HTTPError(api.base_url + "/auth/login", 403, "Forbidden", {},
                             BytesIO(json.dumps(payload).encode()))
        with patch("mcagent.api.urlopen", side_effect=response) as request:
            with self.assertRaises(MinecraftError) as ctx:
                api.login("test-user", "test-password")
        self.assertEqual(ctx.exception.code, "http_403")
        self.assertIn("Error 1010", str(ctx.exception))
        self.assertIn("browser's signature", str(ctx.exception))
        self.assertNotIn("test-password", str(ctx.exception))
        self.assertEqual(request.call_count, 1)

    def test_model_request_identifies_harness_and_decodes_action(self):
        planner = OpenAIPlanner("https://model.example.test/v1", "test-key", "test-model")
        decision = {"reason": "Look for wood", "action": "find_blocks",
                    "args": {"types": ["oak_log"], "radius": 16, "limit": 5}}
        class Response:
            def __enter__(self): return self
            def __exit__(self, *_): pass
            def read(self):
                return json.dumps({"choices": [{"message": {
                    "content": json.dumps(decision)}}]}).encode()
        observation = {"world": {"inventory": {"items": [], "counts": {}}}, "step": 1}
        with patch("mcagent.planner.urlopen", return_value=Response()) as request:
            result = planner.decide(observation)
        self.assertEqual(result, decision)
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, "https://model.example.test/v1/chat/completions")
        self.assertEqual(req.get_header("User-agent"), "mcagent-harness/1.0")
        self.assertEqual(req.get_header("Authorization"), "Bearer test-key")
        self.assertEqual(json.loads(req.data)["model"], "test-model")
        self.assertEqual(json.loads(json.loads(req.data)["messages"][1]["content"]), observation)
        self.assertEqual(request.call_count, 1)

    def test_grounded_coordinate_guard(self):
        with tempfile.TemporaryDirectory() as d:
            agent = Runner(FakeAPI(), ScriptedPlanner(), log_file=Path(d)/"log")
            with self.assertRaises(ValueError):
                agent._grounded("dig", {"pos": [999, 10, 3]})
            agent._remember({"blocks": [{"pos": [3, 65, 5]}]})
            agent._grounded("dig", {"pos": [3, 65, 5]})

    def test_ready_timeout_reports_last_state_without_unrelated_fields(self):
        api = MinecraftClient("https://example.test/api/v1")
        reports = []
        with patch.object(api, "observe", return_value={
                "ready": False, "alive": True, "health": 20, "token": "fake-token"}), \
                patch("mcagent.api.time.monotonic", side_effect=[0, 0, 2]), \
                patch("mcagent.api.time.sleep"):
            with self.assertRaises(TimeoutError) as error:
                api.ready(timeout_seconds=1, on_status=reports.append)
        self.assertIn('"ready": false', str(error.exception))
        self.assertIn('"alive": true', str(error.exception))
        self.assertNotIn("fake-token", str(error.exception))
        self.assertEqual(reports, [{"ready": False, "alive": True, "health": 20}])

    def test_ready_reports_join_progress_and_returns_full_ready_state(self):
        api = MinecraftClient("https://example.test/api/v1")
        reports = []
        ready_state = {"ready": True, "alive": True, "pos": [0, 64, 0]}
        with patch.object(api, "observe", side_effect=[
                MinecraftError("not_connected", "bot not connected"),
                {"ready": False, "alive": True}, ready_state]), \
                patch("mcagent.api.time.monotonic", return_value=0), \
                patch("mcagent.api.time.sleep"):
            self.assertIs(api.ready(on_status=reports.append), ready_state)
        self.assertEqual(reports[0]["error"], "not_connected")
        self.assertFalse(reports[1]["ready"])
        self.assertTrue(reports[2]["ready"])

    def test_ready_propagates_invalid_token_without_waiting(self):
        api = MinecraftClient("https://example.test/api/v1")
        with patch.object(api, "observe", side_effect=MinecraftError("invalid_token")) as observe, \
                patch("mcagent.api.time.monotonic", return_value=0):
            with self.assertRaises(MinecraftError) as error:
                api.ready()
        self.assertEqual(error.exception.code, "invalid_token")
        self.assertEqual(observe.call_count, 1)

    def test_live_decisions_are_visible_before_actions(self):
        output = StringIO()
        testcase = self

        class VisibleAPI(FakeAPI):
            def act(self, name, args):
                latest = json.loads(output.getvalue().splitlines()[-1])
                testcase.assertEqual(latest["type"], "decision")
                testcase.assertEqual(latest["action"], name)
                testcase.assertEqual(latest["args"], args)
                return super().act(name, args)

        with tempfile.TemporaryDirectory() as directory, redirect_stdout(output):
            result = Runner(VisibleAPI(), ScriptedPlanner(), live=True,
                            log_file=Path(directory) / "trace.jsonl").run()
        self.assertEqual(result, "complete")
        rows = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(sum(row["type"] == "decision" for row in rows), 4)
        self.assertEqual(sum(row["type"] == "trace" for row in rows), 4)
        self.assertTrue(all(row["reason"] for row in rows if row["type"] == "decision"))
        self.assertEqual(rows[-1]["type"], "complete")


if __name__ == "__main__":
    unittest.main()
