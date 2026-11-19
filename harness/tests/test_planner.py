"""Tests for member B's planner: JSON decoding, prompt building, hybrid policy.

All offline: the model endpoint is patched, so nothing consumes AIA quota.
"""
import io
import json
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError

from mcagent import planner as pl


def world(counts=None, candidates=None, advancements=None, status=None):
    return {
        "status": status or {"ready": True, "alive": True, "health": 20, "food": 20, "busy": None},
        "inventory": {"counts": counts or {}, "items": [], "empty_slots": 30},
        "candidates": candidates or [],
        "advancements": advancements or [],
    }


def observation(**kwargs):
    return {"goal": "测试目标", "step": 1, "world": world(**kwargs),
            "recent": [], "known_positions": []}


class FakeModelPlanner:
    def __init__(self):
        self.calls = 0

    def decide(self, observation):
        self.calls += 1
        return {"reason": "model chose", "action": "posture", "args": {"sneak": True}}


class DecodeDecisionTest(unittest.TestCase):
    def test_plain_json(self):
        d = pl.decode_decision('{"reason":"r","action":"wait","args":{"seconds":1}}')
        self.assertEqual(d["action"], "wait")
        self.assertEqual(d["args"], {"seconds": 1})

    def test_markdown_fence_is_stripped(self):
        raw = "```json\n{\"reason\":\"r\",\"action\":\"wait\",\"args\":{}}\n```"
        self.assertEqual(pl.decode_decision(raw)["action"], "wait")

    def test_explanatory_prefix_is_tolerated(self):
        raw = '好的，我的决定是 {"reason":"r","action":"wait","args":{}} 以上。'
        self.assertEqual(pl.decode_decision(raw)["action"], "wait")

    def test_missing_action_rejected(self):
        with self.assertRaises(ValueError):
            pl.decode_decision('{"reason":"r","args":{}}')

    def test_unknown_action_rejected(self):
        with self.assertRaises(ValueError):
            pl.decode_decision('{"reason":"r","action":"sudo","args":{}}')

    def test_admin_commands_rejected(self):
        for action in ("connect", "disconnect", "chat", "stop"):
            with self.subTest(action=action):
                with self.assertRaises(ValueError):
                    pl.decode_decision(json.dumps({"reason": "r", "action": action, "args": {}}))

    def test_server_command_through_chat_rejected(self):
        with self.assertRaises(ValueError):
            pl.decode_decision('{"reason":"r","action":"chat","args":{"message":"/op"}}')


class StrategyPlannerTest(unittest.TestCase):
    def test_returns_deterministic_craft_decision(self):
        planner = pl.StrategyPlanner()
        d = planner.decide(observation(counts={"oak_planks": 4}))
        self.assertEqual(d["action"], "craft")
        self.assertEqual(d["args"]["item"], "crafting_table")
        self.assertTrue(d["reason"].startswith("[strategy]"))

    def test_abstains_when_route_complete(self):
        from mcagent import task_graph as tg
        counts = {item: 1 for item in tg.TASK_ROUTE}
        counts.update({"bed": 1, "wheat": 2, "bucket": 1})
        planner = pl.StrategyPlanner()
        with self.assertRaises(RuntimeError):
            planner.decide(observation(counts=counts,
                                       advancements=list(tg.ADVANCEMENT_PLANS)))


class HybridPlannerTest(unittest.TestCase):
    def test_policy_short_circuits_model_call(self):
        model = FakeModelPlanner()
        hybrid = pl.HybridPlanner(model)
        d = hybrid.decide(observation(counts={"oak_planks": 4}))
        self.assertEqual(d["action"], "craft")
        self.assertEqual(model.calls, 0)

    def test_model_used_when_policy_abstains(self):
        from mcagent import task_graph as tg
        model = FakeModelPlanner()
        hybrid = pl.HybridPlanner(model)
        # Every planned achievement is earned, so the policy has nothing to say
        # and the model must be consulted.
        counts = {item: 1 for item in tg.TASK_ROUTE}
        counts.update({"bed": 1, "wheat": 2, "bucket": 1})
        d = hybrid.decide(observation(counts=counts,
                                      advancements=list(tg.ADVANCEMENT_PLANS)))
        self.assertEqual(d["action"], "posture")
        self.assertEqual(model.calls, 1)


class PromptTest(unittest.TestCase):
    def test_hint_mentions_candidates_and_plan(self):
        obs = observation(candidates=[{"kind": "block", "name": "oak_log", "distance": 2.0,
                                       "score": 2.0, "risk": 0}])
        hint = pl.strategy_hint(obs)
        self.assertIn("oak_log", hint)
        self.assertIn("材料计划", hint)
        self.assertIn("计分规则", hint)

    def test_messages_include_system_hint_and_observation(self):
        planner = pl.OpenAIPlanner("https://example.invalid/v1", "k", "m")
        obs = observation(counts={"oak_log": 1})
        messages = planner.build_messages(obs)
        self.assertEqual(messages[0]["role"], "system")
        self.assertIn("world.candidates", messages[0]["content"])
        self.assertIn("策略提示", messages[0]["content"])
        # messages[1] must stay raw observation JSON (existing harness contract).
        self.assertEqual(json.loads(messages[1]["content"]), obs)

    def test_qwen_request_uses_explicit_thinking_setting_and_token_limit(self):
        response = {"choices": [{"message": {"content": '{"action":"wait","args":{"seconds":1}}'}}]}
        for thinking, limit in ((False, 8192), (True, 16384)):
            with self.subTest(thinking=thinking):
                planner = pl.OpenAIPlanner("https://example.invalid/v1", "k", "qwen3.6-35b-a3b",
                                           enable_thinking=thinking)
                with patch("mcagent.planner.urlopen", return_value=io.BytesIO(json.dumps(response).encode())) as send:
                    planner.decide(observation())
                payload = json.loads(send.call_args.args[0].data)
                self.assertEqual(payload["max_tokens"], limit)
                self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": thinking})


class ModelErrorTest(unittest.TestCase):
    def _planner(self):
        return pl.OpenAIPlanner("https://example.invalid/v1", "k", "m", timeout=5)

    def test_429_is_reported_as_rate_limit(self):
        err = HTTPError("https://example.invalid", 429, "Too Many Requests", {}, io.BytesIO(b"slow"))
        with patch("mcagent.planner.urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                self._planner().decide(observation())
        self.assertIn("rate limited", str(ctx.exception))

    def test_500_is_reported_as_server_error(self):
        err = HTTPError("https://example.invalid", 503, "Unavailable", {}, io.BytesIO(b"down"))
        with patch("mcagent.planner.urlopen", side_effect=err):
            with self.assertRaises(RuntimeError) as ctx:
                self._planner().decide(observation())
        self.assertIn("server error", str(ctx.exception))

    def test_network_failure_is_reported(self):
        with patch("mcagent.planner.urlopen", side_effect=URLError("no route")):
            with self.assertRaises(RuntimeError) as ctx:
                self._planner().decide(observation())
        self.assertIn("unavailable", str(ctx.exception))

    def test_empty_completion_is_reported(self):
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps({"choices": [{"message": {"content": ""}}]}).encode()

        with patch("mcagent.planner.urlopen", return_value=Resp()):
            with self.assertRaises(RuntimeError):
                self._planner().decide(observation())


if __name__ == "__main__":
    unittest.main()
