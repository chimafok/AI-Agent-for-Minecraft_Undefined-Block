"""错误恢复的边界、退避及敏感信息保护测试。"""
from unittest import TestCase

from mcagent.recovery import RecoveryPolicy, sanitize


class RecoveryTest(TestCase):
    def test_busy_wait_is_bounded_by_attempts(self):
        policy = RecoveryPolicy(max_attempts=3)
        first = policy.handle({"code": "busy"}, now=0)
        second = policy.handle({"code": "busy"}, now=1)
        final = policy.handle({"code": "busy"}, now=2)
        self.assertEqual((first["delay"], second["delay"]), (1, 1))
        self.assertEqual(final["reason"], "recovery_exhausted")

    def test_time_and_global_budget_bound_recovery(self):
        policy = RecoveryPolicy(max_seconds=2)
        policy.handle({"code": "not_loaded"}, now=0)
        self.assertEqual(policy.handle({"code": "not_loaded"}, now=3)["action"], "stop")
        self.assertEqual(RecoveryPolicy().handle({"code": "busy"}, remaining_seconds=0.5)["reason"], "time_budget")

    def test_dead_and_wrong_server_stop_without_reconnecting(self):
        for code in ("dead", "wrong_server", "invalid_token", "http_401", "http_403"):
            self.assertEqual(RecoveryPolicy().handle({"code": code})["action"], "stop")

    def test_rate_limit_backoff_and_material_replanning(self):
        policy = RecoveryPolicy(max_attempts=5)
        self.assertEqual([policy.handle({"code": "http_429"})["delay"] for _ in range(3)], [1, 2, 4])
        self.assertEqual(policy.handle({"code": "missing_ingredients"})["action"], "replan")

    def test_unrelated_success_does_not_erase_repeated_action_failure(self):
        policy = RecoveryPolicy(max_attempts=2)
        craft = {"action": "craft", "args": {"item": "crafting_table"}}
        error = {"code": "missing_ingredients"}
        policy.handle(error, decision=craft)
        policy.resolved({"action": "status", "args": {}})
        self.assertEqual(policy.handle(error, decision=craft)["action"], "stop")

    def test_success_of_same_action_clears_its_failure_history(self):
        policy = RecoveryPolicy(max_attempts=2)
        craft = {"action": "craft", "args": {"item": "crafting_table"}}
        error = {"code": "missing_ingredients"}
        policy.handle(error, decision=craft)
        policy.resolved(craft)
        self.assertNotEqual(policy.handle(error, decision=craft)["action"], "stop")

    def test_observation_recovery_resets_without_resetting_planner_failures(self):
        policy = RecoveryPolicy(max_attempts=2)
        policy.handle({"code": "transport_error"})
        policy.handle({"code": "safety_unavailable"})
        policy.handle({"code": "planner_error"})
        policy.observed(idle=True)
        self.assertNotEqual(policy.handle({"code": "transport_error"})["action"], "stop")
        self.assertNotEqual(policy.handle({"code": "safety_unavailable"})["action"], "stop")
        self.assertEqual(policy.handle({"code": "planner_error"})["action"], "stop")

    def test_nested_credentials_and_bearer_text_are_redacted(self):
        row = {"details": {"MC_AGENT_PASSWORD": "synthetic-password", "Authorization": "Bearer unknown-abc123"},
               "message": "synthetic-key / Bearer another-token", "result": ["synthetic-password"]}
        redacted = str(sanitize(row, ("synthetic-password", "synthetic-key")))
        for secret in ("synthetic-password", "synthetic-key", "unknown-abc123", "another-token"):
            self.assertNotIn(secret, redacted)

    def test_invalid_limits_are_refused(self):
        for kwargs in ({"max_attempts": 0}, {"max_attempts": True}, {"max_seconds": 0}, {"max_seconds": float("nan")}):
            with self.assertRaises(ValueError):
                RecoveryPolicy(**kwargs)
