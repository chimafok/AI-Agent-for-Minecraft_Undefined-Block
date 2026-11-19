"""运行时模型预算与连续技能调度，保持单步决策接口不变。"""
from __future__ import annotations

import time
from queue import Empty, Queue
from threading import Thread

from .api import _number
from .recovery import sanitize


class PlanningDeadline(TimeoutError):
    pass


def decide_before_deadline(decide, observation, *, deadline, clock):
    """Discard late model answers without polling game state during inference."""
    responses = Queue(maxsize=1)

    def infer():
        try:
            responses.put((True, decide(observation)))
        except BaseException as exc:
            responses.put((False, exc))

    remaining = deadline - clock()
    if remaining <= 0:
        raise PlanningDeadline()
    Thread(target=infer, name="mcagent-planning", daemon=True).start()
    try:
        ok, value = responses.get(timeout=remaining)
    except Empty:
        raise PlanningDeadline() from None
    if clock() >= deadline:
        raise PlanningDeadline()
    if ok:
        return value
    raise value


class RuntimePlanner:
    """优先使用确定性技能，技能无法决策时才请求模型。"""

    def __init__(self, planner, *, skill=None, model_timeout=None, clock=time.monotonic):
        if model_timeout is not None and (not _number(model_timeout) or model_timeout <= 0):
            raise ValueError("模型超时必须是有限正数")
        if not _number(getattr(planner, "timeout", None)) or planner.timeout <= 0:
            raise ValueError("模型客户端必须提供有效的 timeout 属性")
        self.planner, self.skill, self.model_timeout, self.clock = planner, skill, model_timeout, clock
        self.api_key = getattr(planner, "api_key", None)
        self.model_calls, self.deadline = 0, None
        self.last_info = {}

    @property
    def model(self):
        return self.planner.model

    def set_deadline(self, deadline):
        self.deadline = deadline

    def force_model(self, observation):
        """Skip the skill and ask the model directly.

        Used when the deterministic policy is looping: it means the skill's
        answer is wrong for this situation, so the model gets a turn even
        though it would normally only run as a fallback.
        """
        self.last_info = {"source": "forced_model", "elapsed_ms": 0,
                          "model_calls": self.model_calls}
        started = self.clock()
        try:
            remaining = self.deadline - self.clock() if self.deadline is not None else float("inf")
            if remaining <= 0:
                raise RuntimeError("模型调用前任务时间预算已耗尽")
            previous_timeout = self.planner.timeout
            self.planner.timeout = min(previous_timeout, self.model_timeout or float("inf"), remaining)
            self.last_info.update(source="forced_model", model_timeout_seconds=self.planner.timeout)
            self.model_calls += 1
            try:
                return self.planner.decide(observation)
            finally:
                self.planner.timeout = previous_timeout
        finally:
            self.last_info.update(elapsed_ms=round((self.clock() - started) * 1000, 3),
                                  model_calls=self.model_calls)

    def decide(self, observation):
        started = self.clock()
        self.last_info = {"source": "skill", "elapsed_ms": 0, "model_calls": self.model_calls}
        try:
            if self.skill is not None:
                # The deterministic skill answers first: it reads the current
                # observation directly, so its coordinates are always grounded
                # and it costs microseconds.  The model is consulted only when
                # the skill explicitly cannot answer.
                try:
                    return self.skill.decide(observation)
                except (RuntimeError, ValueError, KeyError):
                    pass
            remaining = self.deadline - self.clock() if self.deadline is not None else float("inf")
            if remaining <= 0:
                raise RuntimeError("模型调用前任务时间预算已耗尽")
            previous_timeout = self.planner.timeout
            self.planner.timeout = min(previous_timeout, self.model_timeout or float("inf"), remaining)
            self.last_info.update(source="model", model_timeout_seconds=self.planner.timeout)
            self.model_calls += 1
            try:
                return self.planner.decide(observation)
            finally:
                self.planner.timeout = previous_timeout
        except (RuntimeError, ValueError, KeyError, TimeoutError) as exc:
            if self.skill is None:
                raise
            self.last_info.update(source="skill_fallback", model_error=sanitize(
                {"code": type(exc).__name__, "message": str(exc)[:400]}, (self.api_key,)))
            return self.skill.decide(observation)
        finally:
            self.last_info.update(elapsed_ms=round((self.clock() - started) * 1000, 3),
                                  model_calls=self.model_calls)
