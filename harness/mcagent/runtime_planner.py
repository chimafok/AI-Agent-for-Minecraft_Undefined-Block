"""运行时模型预算与连续技能调度，保持单步决策接口不变。"""
from __future__ import annotations

import time
from queue import Empty, Queue
from threading import Event, Thread

from .api import MinecraftError, TransportError, _number
from .recovery import sanitize


class PlanningInterrupted(Exception):
    def __init__(self, reason, *, emergency=None, details=None, inflight=None):
        super().__init__(reason)
        self.reason, self.emergency, self.details = reason, emergency, details
        self.inflight = inflight


def decide_with_safety(planner, observation, *, deadline, clock, check_safety, poll_interval=0.5, force_model=False):
    """模型线程只产生决策；主线程等待期间检查安全，紧急时丢弃迟到结果。"""
    responses = Queue(maxsize=1)
    finished = Event()
    decide = planner.force_model if force_model else planner.decide

    def infer():
        try:
            responses.put((True, decide(observation)))
        except BaseException as exc:
            responses.put((False, exc))
        finally:
            finished.set()

    # 迟到的模型响应不持有游戏动作权限，也不会阻止命令行进程退出。
    Thread(target=infer, name="mcagent-planning", daemon=True).start()
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            raise PlanningInterrupted("time_budget", inflight=finished)
        try:
            ok, value = responses.get(timeout=min(poll_interval, remaining))
        except Empty:
            if deadline - clock() <= 0:
                raise PlanningInterrupted("time_budget", inflight=finished)
            try:
                emergency = check_safety()
            except (MinecraftError, TransportError, ValueError) as exc:
                raise PlanningInterrupted("safety_unavailable", inflight=finished, details={
                    "code": getattr(exc, "code", "transport_error"), "message": str(exc)[:400]}) from None
            if emergency:
                raise PlanningInterrupted(emergency["code"], emergency=emergency, inflight=finished)
            continue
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
            try:
                return self.skill.decide(observation)
            except (RuntimeError, ValueError, KeyError) as skill_exc:
                # Both the model and the deterministic layer declined this
                # step.  Try the model one more time before pausing: most of
                # these are truncated replies, not real outages.
                try:
                    remaining = (self.deadline - self.clock()
                                 if self.deadline is not None else float("inf"))
                    if remaining > 0:
                        previous_timeout = self.planner.timeout
                        self.planner.timeout = min(
                            previous_timeout, self.model_timeout or float("inf"),
                            remaining)
                        self.model_calls += 1
                        try:
                            attempt = self.planner.decide(observation)
                        finally:
                            self.planner.timeout = previous_timeout
                        if isinstance(attempt, dict) and attempt.get("action"):
                            self.last_info.update(source="model_retry")
                            return attempt
                except (RuntimeError, ValueError, KeyError, TimeoutError):
                    pass
                self.last_info.update(source="safe_fallback",
                                      skill_error=str(skill_exc)[:200])
                return {"reason": "planner unavailable; pause briefly",
                        "action": "wait", "args": {"seconds": 1}}
        finally:
            self.last_info.update(elapsed_ms=round((self.clock() - started) * 1000, 3),
                                  model_calls=self.model_calls)
