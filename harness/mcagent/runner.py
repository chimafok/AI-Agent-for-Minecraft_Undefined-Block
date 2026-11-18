"""有界动作循环与持续在线监看；离线演示默认仍在未完成时返回。"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .api import (MinecraftClient, MinecraftError, TransportError, OBSERVE,
                  QUERY_POST, valid_position)
from .planner import OpenAIPlanner, decode_decision
from .config import DEFAULT_ENV_FILE, load_env_file
from .perception import normalize_inventory, observe_world, record_observation
from .exploration import rank_targets
from .executor import Executor
from .recovery import RecoveryPolicy, sanitize
from .state import RunnerLease
from .runtime_planner import PlanningInterrupted, RuntimePlanner, decide_with_safety
from .skills.crafting import LOGS, WorkbenchSkill
from .skills.survival import FOODS, SurvivalRecovery

DEFAULT_GOAL = "从空背包开始，通过采集木头，合成并获得 crafting_table；保持存活。"
DEFAULT_LOG_FILE = Path(__file__).resolve().parents[2] / "test" / "trajectory.jsonl"
LOG_TYPES = {"trace": 1}

def counts(inv):
    out = Counter()
    for item in inv.get("items", []):
        if isinstance(item, dict) and item.get("name"):
            out[item["name"]] += int(item.get("count", 0))
    return dict(out)

def condensed(value, max_chars=3000):
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return raw if len(raw) <= max_chars else raw[:max_chars] + "…(truncated)"


def configure_output():
    """Windows 管道默认可能是 cp950；命令行统一输出 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def show_progress(kind, **fields):
    row = {"type": kind, **fields}
    try:
        print(json.dumps(row, ensure_ascii=False), flush=True)
    except UnicodeEncodeError:
        # 库调用者可能提供旧编码的输出流，转义 JSON 仍可被完整解析。
        print(json.dumps(row, ensure_ascii=True), flush=True)


def wait_for_session_ready(api, *, timeout_seconds, keep_connected=False, on_status=None,
                           read_inventory=False, sleep=time.sleep):
    """同一已登录 Client 等待就绪与有效背包；等待期间不重新登录或连接。"""
    while True:
        try:
            api.ready(timeout_seconds=timeout_seconds, on_status=on_status)
            if not read_inventory:
                return None
            issues = []
            inventory = normalize_inventory(api.observe("inventory"), issues)
            if issues:
                raise TransportError("inventory: 启动背包数据无效")
            return inventory
        except (TimeoutError, MinecraftError, TransportError) as exc:
            if not keep_connected:
                raise
            show_progress("session_wait", why="startup_unavailable",
                          error={"code": getattr(exc, "code", type(exc).__name__)})
            sleep(5)

class Runner:
    def __init__(self, api, planner, *, goal=DEFAULT_GOAL,
                 goal_item="crafting_table", max_steps=60, max_seconds=900,
                 log_file=DEFAULT_LOG_FILE, sleep=time.sleep, live=False,
                 clock=time.monotonic, executor=None, max_failures=8,
                 recovery_max_attempts=3, recovery_max_seconds=30,
                 goal_count=1, block_types=None, survival_recovery=True,
                 keep_connected=False, session_poll_seconds=5):
        if (not isinstance(max_steps, int) or isinstance(max_steps, bool) or max_steps < 1
                or not isinstance(max_seconds, (int, float)) or isinstance(max_seconds, bool)
                or not 0 < max_seconds < float("inf")
                or not isinstance(max_failures, int) or isinstance(max_failures, bool) or max_failures < 1
                or not isinstance(goal_count, int) or isinstance(goal_count, bool) or goal_count < 1):
            raise ValueError("步数、时间和连续失败上限必须为有效正数")
        if (not isinstance(session_poll_seconds, (int, float)) or isinstance(session_poll_seconds, bool)
                or not 0 < session_poll_seconds < float("inf")):
            raise ValueError("会话监看间隔必须为有限正数")
        self.api, self.planner = api, planner
        self.goal, self.goal_item = goal, goal_item
        self.max_steps, self.max_seconds = max_steps, max_seconds
        self.sleep, self.log_file = sleep, Path(log_file)
        self.recent, self.known_positions = [], set()
        self.events_seq = 0
        self.errors, self.advancements = Counter(), []
        self.consecutive_failures = 0
        self.live = live
        self.world = None
        self.clock, self.max_failures = clock, max_failures
        self.executor = executor or Executor(api, sleep=sleep, clock=clock)
        self.recovery = RecoveryPolicy(max_attempts=recovery_max_attempts,
                                       max_seconds=recovery_max_seconds)
        self.goal_count, self.block_types = goal_count, block_types
        self.run_id = uuid4().hex
        self._running = False
        self.survival_recovery = survival_recovery
        self._survival_actions = 0
        self._planning_inflight = None
        self.keep_connected, self.session_poll_seconds = keep_connected, session_poll_seconds
        self._next_step = 1
        self._last_stop_error = None

    def record(self, row):
        if row.get("type") == "stop":
            row = {"scope": "actions" if self.keep_connected and row.get("why") != "interrupted" else "session", **row}
        row = sanitize({"at": datetime.now(timezone.utc).isoformat(), "run_id": self.run_id, **row},
                       (getattr(self.api, "token", None), getattr(self.planner, "api_key", None),
                        os.environ.get("MC_AGENT_PASSWORD"), os.environ.get("LLM_API_KEY")))
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        if self.live:
            show_progress(row["type"], **{key: row[key] for key in
                          ("step", "why", "goal_item", "result", "error", "planning") if key in row})

    def _remember(self, result):
        if not isinstance(result, dict): return
        # 角色自身位置不是目标方块证据，实体浮点坐标也不能取整成方块坐标。
        if result.get("placed") and valid_position(result.get("pos"), block=True):
            self.known_positions.add(tuple(result["pos"]))
        blocks = result.get("blocks")
        if isinstance(blocks, list):
            for b in blocks:
                if isinstance(b, dict) and valid_position(b.get("pos"), block=True):
                    self.known_positions.add(tuple(b["pos"]))
        if isinstance(blocks, dict):
            for b in blocks.values():
                if isinstance(b, dict) and valid_position(b.get("nearest"), block=True):
                    self.known_positions.add(tuple(b["nearest"]))
        for ent in result.get("entities", []):
            if isinstance(ent, dict) and valid_position(ent.get("pos")):
                self.known_positions.add(tuple(ent["pos"]))

    def observe(self, step):
        world = observe_world(self.api, since=self.events_seq,
                              block_types=self.block_types,
                              include_events=self._running or step % 3 == 1,
                              include_advancements=step % 5 == 1)
        status = world["status"]
        # 即使 ready/alive 检查失败，也保留本轮事实供紧急分支处理。
        self.world = world
        self.events_seq = world["events"]["last_seq"]
        if status.get("ready") is not True:
            raise MinecraftError("not_ready", "bot is not in the survival server")
        if status.get("alive") is not True:
            raise MinecraftError("dead", "agent died; inspect logs before restarting")
        if step % 5 == 1 and "advancements" not in world["errors"]:
            self.advancements = world["advancements"]
        world["advancements"] = self.advancements[-60:]
        world["candidates"] = rank_targets(world)
        # 原始观察账本留给执行器验证，模型继续接收约定的精简结构。
        self.world = world
        self._remember(status)
        self._remember({"blocks": [t for t in world["candidates"] if t["kind"] == "block"],
                        "entities": [t for t in world["candidates"] if t["kind"] == "entity"]})
        return {
            "goal": self.goal, "step": step,
            "world": deepcopy({key: value for key, value in world.items() if key != "observations"}),
            "recent": self.recent[-6:], "known_positions": [list(p) for p in sorted(self.known_positions)[-30:]],
        }

    def _call(self, name, args):
        if name == "wait":
            seconds = float(args.get("seconds", 1))
            self.sleep(seconds)
            return {"waited": seconds}
        if name in OBSERVE | QUERY_POST:
            return self.api.observe(name, args)
        return self.api.act(name, args)

    def _grounded(self, name, args):
        if name not in {"dig", "get_block", "interact", "window/view", "window/act"}:
            return
        target = args.get("target", args)
        if not isinstance(target, dict): return
        pos = target.get("pos")
        if pos is None and all(x in target for x in ("x", "y", "z")):
            pos = [target[x] for x in ("x", "y", "z")]
        if pos is None: return
        # All coordinates must come from observations or successful placements.
        if not valid_position(pos) or tuple(pos) not in self.known_positions:
            raise ValueError("coordinate is not grounded in observed blocks/entities")

    def _recover(self, error, decision, step, deadline):
        plan = self.recovery.handle(error, decision=decision, now=self.clock(),
                                    remaining_seconds=deadline - self.clock())
        self.errors[error["code"]] += 1
        self.record({"type": "recovery", "step": step, "error": error, "recovery": plan})
        if plan["action"] == "stop":
            self._last_stop_error = error["code"]
            self.record({"type": "stop", "step": step, "why": plan["reason"]})
            return plan["reason"]
        if plan["delay"]:
            self.sleep(plan["delay"])
        return None

    def run(self):
        self._running = True
        deadline = self.clock() + self.max_seconds
        try:
            while True:
                result = self._run(deadline=deadline)
                if result == "complete" or not self.keep_connected:
                    return result
                if self._wait_connected(result, deadline) == "complete":
                    return "complete"
        except KeyboardInterrupt:
            self.record({"type": "stop", "why": "interrupted"})
            raise
        finally:
            self._running = False

    def _wait_connected(self, reason, deadline):
        """暂停写入并保持只读监看；恢复真实条件后续跑，不重置总预算或未知动作。"""
        self.record({"type": "session_paused", "why": reason, "connected_policy": "keep",
                     "pending_action": self.executor.has_pending})
        quiet_since = self.clock()
        life_cleared = (self.executor.emergency or {}).get("life_changed", False)
        food_counts = {item: (self.world or {}).get("inventory", {}).get("counts", {}).get(item, 0) for item in FOODS}
        food_retries = 0
        resumable = reason in {"hurt_emergency", "low_health", "nearby_hostile", "safety_history_incomplete",
                               "dead", "death_detected", "respawn_detected", "survival_recovered_waiting_model"}
        resumable |= reason == "recovery_exhausted" and self._last_stop_error in {
            "busy", "not_ready", "not_connected", "not_loaded", "safety_unavailable", "transport_error"}
        while True:
            self.sleep(self.session_poll_seconds)
            try:
                world = observe_world(self.api, since=self.events_seq, include_blocks=False,
                                      include_events=True, include_advancements=True)
                self.world = world
                self.events_seq = world["events"]["last_seq"]
                emergency = self.executor.inspect_safety(world)
                if (emergency or {}).get("life_changed") and not life_cleared:
                    self._stop_for_safety(emergency, self._next_step - 1, deadline)
                    life_cleared, resumable = True, True
                    continue
                status = world["status"]
                ready = (status.get("ready") is True and status.get("alive") is True and not status.get("busy")
                         and not world["events"].get("has_more")
                         and not any(key in world["errors"] for key in ("events", "get_entities", "advancements")))
                inflight = self._planning_inflight is not None and not self._planning_inflight.is_set()
                budget = self.clock() < deadline and self._next_step + self._survival_actions <= self.max_steps
                new_food = any(world["inventory"]["counts"].get(item, 0) > count for item, count in food_counts.items())
                food_counts = {item: world["inventory"]["counts"].get(item, 0) for item in FOODS}
                # 只在观察到新增可用食物时有限次重试已有补血技能，不接管寻找食物的策略。
                if (ready and budget and new_food and food_retries < 3 and not self.executor.has_pending
                        and (emergency or {}).get("code") in {"hurt_emergency", "low_health", "nearby_hostile"}):
                    food_retries += 1
                    self._handle_safety(emergency, self._next_step - 1, deadline)
                    continue
                if ready and emergency and not self.executor.has_pending:
                    try:
                        self.executor.complete_survival_recovery(world, quiet_since=quiet_since,
                                                                  life_sync=emergency["life_changed"])
                        emergency = None
                    except MinecraftError:
                        pass
                self.record({"type": "session_wait", "why": reason, "result": {
                    "ready": status.get("ready"), "alive": status.get("alive"),
                    "health": status.get("health"), "food": status.get("food"),
                    "pending_action": self.executor.has_pending, "model_inflight": inflight,
                    "action_budget_available": budget, "emergency": (emergency or {}).get("code")}})
                if not ready or emergency or self.executor.has_pending or inflight:
                    continue
                self.advancements = world["advancements"]
                if self.goal_item and world["inventory"]["counts"].get(self.goal_item, 0) >= self.goal_count:
                    self.record({"type": "complete", "step": self._next_step - 1,
                                 "goal_item": self.goal_item, "phase": "session_wait"})
                    return "complete"
                if budget and resumable:
                    self._planning_inflight = None
                    self.consecutive_failures = 0
                    self.recovery.observed(idle=True)
                    self.record({"type": "session_resumed", "why": reason, "step": self._next_step})
                    return "resume"
            except (MinecraftError, TransportError, ValueError) as exc:
                self.record({"type": "session_wait", "why": reason,
                             "error": {"code": getattr(exc, "code", "transport_error"), "message": str(exc)[:400]}})

    def _handle_safety(self, emergency, step, deadline, *, snapshot=None, execution=None):
        if (not self.survival_recovery or emergency["life_changed"] or emergency["code"] not in
                {"hurt_emergency", "low_health", "nearby_hostile"}):
            return self._stop_for_safety(emergency, step, deadline, snapshot=snapshot, execution=execution)
        self.record({"type": "emergency", "step": step, "error": emergency, "strategy": "survival_recovery",
                     "observation": snapshot, "execution": execution})
        recovery = SurvivalRecovery(self.executor, clock=self.clock, sleep=self.sleep)
        result = recovery.run(self.world, deadline=deadline,
                              max_actions=max(0, min(6, self.max_steps - step - self._survival_actions)),
                              record=lambda row: self.record({"step": step, **row}))
        self._survival_actions += result["actions"]
        self.events_seq = max(self.events_seq, (self.world or {}).get("events", {}).get("last_seq", 0))
        self.record({"type": "survival_recovery", "step": step, "result": result})
        current = self.executor.emergency or emergency
        if result["status"] == "life_changed" or current["life_changed"]:
            return self._stop_for_safety(current, step, deadline, snapshot=snapshot, execution=execution)
        if result["status"] != "recovered":
            return self._stop_for_safety(current, step, deadline, snapshot=snapshot, execution=execution,
                                         record_emergency=False, survival_reason=result["reason"])
        reason = None
        if self.executor.has_pending:
            reason = "survival_recovered_pending"
        elif self._planning_inflight is not None and not self._planning_inflight.is_set():
            reason = "survival_recovered_waiting_model"
        if reason:
            self.record({"type": "stop", "step": step, "why": reason})
            return reason
        try:
            self.executor.complete_survival_recovery(self.world, quiet_since=result["quiet_since"])
        except MinecraftError as exc:
            return self._stop_for_safety(current, step, deadline, record_emergency=False,
                                         survival_reason=exc.code)
        self._planning_inflight = None
        self.consecutive_failures = 0
        self.recent.append({"step": step, "action": "survival_recovery", "result": result, "error": None})
        self.recent = self.recent[-8:]
        self.record({"type": "survival_resumed", "step": step, "result": {"health": self.world["status"]["health"]}})
        return None

    def _stop_for_safety(self, emergency, step, deadline, *, snapshot=None, execution=None,
                         record_emergency=True, survival_reason=None):
        """紧急分支优先于目标完成和未知动作核验，不直接重启普通动作。"""
        pending = self.executor.pending_decision
        self.errors[emergency["code"]] += 1
        if record_emergency:
            self.record({"type": "emergency", "step": step, "error": emergency,
                         "observation": snapshot, "execution": execution,
                         "pending_decision": pending})
        if emergency["life_changed"]:
            self.known_positions.clear()
            self.recent.clear()
            self.advancements.clear()
            self.consecutive_failures = 0
            self.executor.invalidate_life_context()
            self.world = self.world or {}
            self.world.update(blocks=[], entities=[], candidates=[], observations={})
            self.world["inventory"] = {"items": [], "counts": {}, "empty_slots": None}
            self.world["advancements"] = []
            self.world.setdefault("errors", {}).update({endpoint: {"code": "needs_resync"}
                                                        for endpoint in ("status", "inventory", "advancements")})
            sync = {"errors": {}}
            for endpoint, args in (("status", None), ("inventory", None),
                                   ("advancements", {"status": "completed", "include_recipes": False})):
                if self.clock() >= deadline:
                    sync["errors"][endpoint] = {"code": "time_budget"}
                    self.world["errors"][endpoint] = {"code": "time_budget"}
                    continue
                try:
                    result = self.api.observe(endpoint, args)
                    if not isinstance(result, dict):
                        raise TransportError(f"{endpoint}: 同步响应必须是对象")
                    record_observation(self.world, endpoint, result, args=args)
                    if endpoint == "inventory":
                        issues = []
                        self.world[endpoint] = normalize_inventory(result, issues)
                        if issues:
                            raise TransportError("inventory: 生命阶段切换后的背包数据无效")
                    elif endpoint == "advancements":
                        entries = result.get("advancements")
                        if not isinstance(entries, list):
                            raise TransportError("advancements: 生命阶段切换后的进度数据无效")
                        self.advancements = [entry["id"] for entry in entries
                                             if isinstance(entry, dict) and isinstance(entry.get("id"), str)]
                        self.world[endpoint] = list(self.advancements)
                    else:
                        self.world[endpoint] = deepcopy(result)
                    sync[endpoint] = deepcopy(self.world[endpoint])
                    self.world["errors"].pop(endpoint, None)
                except (MinecraftError, TransportError, ValueError) as exc:
                    sync["errors"][endpoint] = {"code": getattr(exc, "code", "transport_error"),
                                               "message": str(exc)[:400]}
                    self.world["errors"][endpoint] = deepcopy(sync["errors"][endpoint])
            self.record({"type": "lifecycle", "step": step, "reason": emergency["code"],
                         "context_invalidated": True, "goal_count": self.goal_count,
                         "events_seq": self.events_seq, "synchronized": sync})
        self.record({"type": "stop", "step": step, "why": emergency["code"],
                     "life_changed": emergency["life_changed"], "pending_action": self.executor.has_pending,
                     "survival_reason": survival_reason})
        return emergency["code"]

    def _run(self, *, deadline):
        for step in range(self._next_step, self.max_steps + 1):
            self._next_step = step + 1
            if step + self._survival_actions > self.max_steps:
                self.record({"type": "stop", "why": "step_budget", "step": step})
                return "step_budget"
            if self.clock() >= deadline:
                self.record({"type": "stop", "why": "time_budget", "step": step})
                return "time_budget"
            if self.consecutive_failures >= self.max_failures:
                self.record({"type": "stop", "why": "failure_guard", "step": step})
                return "failure_guard"
            try:
                snapshot = self.observe(step)
                emergency = self.executor.inspect_safety(self.world)
                if emergency:
                    stop = self._handle_safety(emergency, step, deadline, snapshot=snapshot)
                    if stop:
                        return stop
                    continue
                if "events" in self.world.get("errors", {}):
                    raise MinecraftError("safety_unavailable", "无法取得安全事件，暂停任务并重新观察")
            except (MinecraftError, TransportError) as exc:
                if self.world is not None or getattr(exc, "code", None) == "dead":
                    hint = {"code": "dead"} if getattr(exc, "code", None) == "dead" else None
                    emergency = self.executor.inspect_safety(self.world or {}, interruption=hint)
                    if emergency:
                        stop = self._handle_safety(emergency, step, deadline)
                        if stop:
                            return stop
                        continue
                self.consecutive_failures += 1
                error = {"code": getattr(exc, "code", "transport_error"),
                         "message": str(exc)[:500], "details": getattr(exc, "details", {})}
                self.recent.append({"error": error})
                self.recent = self.recent[-8:]
                self.record({"type": "observation_error", "step": step,
                             "observation": None, "decision": None, "result": None, "error": error})
                stop = self._recover(error, None, step, deadline)
                if stop:
                    return stop
                continue
            world = snapshot["world"]
            self.recovery.observed(idle=not world["status"].get("busy"))
            # 未知动作先核验，避免已有目标物品掩盖仍在执行的操作。
            if self.executor.has_pending:
                decision = self.executor.pending_decision
                execution = self.executor.reconcile(self.world, deadline=deadline)
                self.events_seq = max(self.events_seq, self.world.get("events", {}).get("last_seq", 0))
                self.record({"type": "reconciliation", "step": step, "observation": snapshot,
                             "decision": decision, "result": execution["result"],
                             "error": execution["error"], "execution": execution})
                if execution.get("emergency"):
                    stop = self._handle_safety(execution["emergency"], step, deadline,
                                               snapshot=snapshot, execution=execution)
                    if stop:
                        return stop
                    continue
                if execution["status"] == "success":
                    self.consecutive_failures = 0
                    self.recovery.resolved(decision)
                    if self.goal_item and self.world["inventory"]["counts"].get(self.goal_item, 0) >= self.goal_count:
                        self.record({"type": "complete", "step": step, "goal_item": self.goal_item})
                        return "complete"
                else:
                    self.consecutive_failures += 1
                    stop = self._recover(execution["error"], decision, step, deadline)
                    if stop:
                        return stop
                continue
            if self.goal_item and world["inventory"]["counts"].get(self.goal_item, 0) >= self.goal_count:
                self.record({"type": "complete", "step": step, "goal_item": self.goal_item})
                return "complete"
            if world["status"].get("busy"):
                self.record({"type": "busy", "step": step, "action": world["status"]["busy"]})
                stop = self._recover({"code": "busy", "message": "等待角色空闲"}, None, step, deadline)
                if stop:
                    return stop
                continue
            try:
                if self.live:
                    show_progress("planning", step=step)
                if hasattr(self.planner, "set_deadline"):
                    self.planner.set_deadline(deadline)
                def check_planning_safety():
                    emergency = self.executor.poll_safety(self.world)
                    self.events_seq = max(self.events_seq, self.world.get("events", {}).get("last_seq", 0))
                    return emergency
                decision = decide_with_safety(self.planner, snapshot, deadline=deadline,
                                              clock=self.clock, check_safety=check_planning_safety)
                decision = decode_decision(json.dumps(decision, ensure_ascii=False))
                name, args = decision["action"], decision["args"]
            except PlanningInterrupted as exc:
                self._planning_inflight = exc.inflight
                self.record({"type": "planning_interrupted", "step": step, "why": exc.reason,
                             "error": exc.details, "observation": snapshot, "decision_discarded": True})
                if exc.emergency:
                    stop = self._handle_safety(exc.emergency, step, deadline, snapshot=snapshot)
                    if stop:
                        return stop
                    continue
                self.record({"type": "stop", "step": step, "why": exc.reason})
                return exc.reason
            except (RuntimeError, ValueError, KeyError) as exc:
                self.consecutive_failures += 1
                error = {"code": "planner_error", "message": str(exc)[:450]}
                self.recent.append({"error": error})
                self.record({"type": "decision_error", "step": step, "observation": snapshot,
                             "decision": None, "result": None, "error": error,
                             "planning": deepcopy(getattr(self.planner, "last_info", {}))})
                self.recent = self.recent[-8:]
                stop = self._recover(error, None, step, deadline)
                if stop:
                    return stop
                continue
            if self.live:
                show_progress("decision", step=step, **decision)
            execution = self.executor.execute(decision, self.world, deadline=deadline)
            self.events_seq = max(self.events_seq, self.world.get("events", {}).get("last_seq", 0))
            result, error = execution["result"], execution["error"]
            if execution["status"] == "success":
                self.consecutive_failures = 0
                self.recovery.resolved(decision)
            else:
                self.consecutive_failures += 1
            row = {"type": "trace", "step": step, "goal": self.goal,
                   "observation": snapshot, "decision": decision,
                   "result": result, "error": error, "execution": execution}
            if hasattr(self.planner, "last_info"):
                row["planning"] = deepcopy(self.planner.last_info)
            self.record(row)
            self.recent.append({
                "step": step, "action": name, "args": args,
                "result": condensed(result) if result is not None else None,
                "error": error
            })
            self.recent = self.recent[-8:]
            if execution.get("emergency"):
                stop = self._handle_safety(execution["emergency"], step, deadline,
                                           snapshot=snapshot, execution=execution)
                if stop:
                    return stop
                continue
            if error:
                stop = self._recover(error, decision, step, deadline)
                if stop:
                    return stop
            elif self.goal_item and self.world["inventory"]["counts"].get(self.goal_item, 0) >= self.goal_count:
                self.record({"type": "complete", "step": step, "goal_item": self.goal_item})
                return "complete"
        self.record({"type": "stop", "why": "step_budget", "step": self.max_steps})
        return "step_budget"


class FakeAPI:
    """Small state simulator for wiring tests, not a Minecraft physics simulator."""
    def __init__(self):
        self.items = Counter()
        self.wood_pos = [2, 64, 0]
        self.has_wood = True
        self.actions = []

    def observe(self, name, args=None):
        if name == "status":
            return {"pos": [0, 64, 0], "health": 20, "food": 20, "alive": True,
                    "ready": True, "busy": None, "dimension": "overworld"}
        if name == "inventory":
            return {"items": [{"name": k, "count": v} for k, v in self.items.items() if v],
                    "empty_slots": 35}
        if name == "events": return {"events": [], "last_seq": 0}
        if name == "advancements": return {"advancements": []}
        if name == "get_entities": return {"entities": []}
        if name == "find_blocks":
            return {"blocks": [{"name": "oak_log", "pos": self.wood_pos, "dist": 2.0}]
                    if self.has_wood else []}
        raise MinecraftError("mock_not_implemented", name)

    def act(self, name, args):
        self.actions.append(name)
        if name == "dig" and args.get("pos") == self.wood_pos and self.has_wood:
            self.items["oak_log"] += 1
            self.has_wood = False
            return {"dug": "oak_log", "gained": {"oak_log": 1}}
        if name == "craft" and args.get("item") == "oak_planks" and self.items["oak_log"] >= 1:
            self.items["oak_log"] -= 1
            self.items["oak_planks"] += 4
            return {"crafted": "oak_planks", "gained": 4}
        if name == "craft" and args.get("item") == "crafting_table" and self.items["oak_planks"] >= 4:
            self.items["oak_planks"] -= 4
            self.items["crafting_table"] += 1
            return {"crafted": "crafting_table", "gained": 1}
        raise MinecraftError("missing_ingredients", "mock cannot perform requested action")


class ScriptedPlanner:
    """Deterministic minimal progression for offline smoke tests."""
    def decide(self, obs):
        inv = obs["world"]["inventory"]["counts"]
        if inv.get("oak_planks", 0) >= 4:
            return {"reason": "Use four planks", "action": "craft",
                    "args": {"item": "crafting_table", "count": 1}}
        if inv.get("oak_log", 0):
            return {"reason": "Convert the log", "action": "craft",
                    "args": {"item": "oak_planks", "count": 4}}
        if [2, 64, 0] in obs["known_positions"]:
            return {"reason": "Harvest observed log", "action": "dig",
                    "args": {"pos": [2, 64, 0], "collect": True}}
        return {"reason": "Locate nearby exposed logs", "action": "find_blocks",
                "args": {"types": ["oak_log"], "radius": 16, "limit": 5}}


def main(argv=None):
    configure_output()
    parser = argparse.ArgumentParser(description="NMO Minecraft Agent reference harness")
    parser.add_argument("--offline-demo", action="store_true", help="No network or credentials")
    parser.add_argument("--goal", default=DEFAULT_GOAL)
    parser.add_argument("--goal-item", default="crafting_table",
                        help="Inventory item that determines success; empty disables completion check")
    parser.add_argument("--max-steps", type=int, default=60)
    parser.add_argument("--planning-mode", choices=("hybrid", "llm"), default="hybrid",
                        help="Use continuous workbench skills after the first model decision")
    parser.add_argument("--model-timeout", type=float, default=None,
                        help="Optional model request timeout; defaults to the model client's setting")
    parser.add_argument("--goal-count", type=int, default=1,
                        help="Required target item count; use initial count + 1 to verify a new item")
    parser.add_argument("--max-seconds", type=int, default=900)
    parser.add_argument("--ready-timeout", type=int, default=45,
                        help="Seconds to wait for the bot to join the survival server")
    parser.add_argument("--live", action="store_true",
                        help="Print join status, decisions before actions, and action results")
    parser.add_argument("--stop-on-incomplete", action="store_true",
                        help="短测模式：任务未完成时也结束会话并下线；线上默认保持连接监看")
    parser.add_argument("--log", default=str(DEFAULT_LOG_FILE))
    opts = parser.parse_args(argv)
    keep_connected = not opts.offline_demo and not opts.stop_on_incomplete
    if (opts.max_steps < 1 or opts.goal_count < 1 or not 1 <= opts.max_seconds <= 28800
            or (opts.model_timeout is not None and not 0 < opts.model_timeout < float("inf"))):
        parser.error("invalid step/time budget")
    if opts.ready_timeout < 1:
        parser.error("--ready-timeout must be positive")
    if opts.offline_demo:
        api, planner = FakeAPI(), ScriptedPlanner()
        lease = None
        skill = None
    else:
        load_env_file(DEFAULT_ENV_FILE)
        missing = [key for key in ("MC_AGENT_USERNAME", "MC_AGENT_PASSWORD", "LLM_API_KEY", "LLM_MODEL")
                   if not os.environ.get(key)]
        if missing:
            raise ValueError("Missing settings: " + ", ".join(missing)
                             + f"; edit {DEFAULT_ENV_FILE} or set process environment variables")
        api = MinecraftClient(os.getenv("MC_AGENT_API_URL", "https://apiin.nmo.net.cn/api/v1"))
        lease = RunnerLease(os.environ["MC_AGENT_USERNAME"])
        lease.acquire()
        try:
            if opts.live:
                show_progress("logging_in", api_url=api.base_url)
            api.login(os.environ["MC_AGENT_USERNAME"], os.environ["MC_AGENT_PASSWORD"])
            if opts.live:
                show_progress("logged_in", ready_timeout=opts.ready_timeout)
            wait_for_session_ready(api, timeout_seconds=opts.ready_timeout, keep_connected=keep_connected,
                                   on_status=(lambda state: show_progress("waiting_ready", **state)) if opts.live else None)
            skill = WorkbenchSkill() if opts.planning_mode == "hybrid" and opts.goal_item == "crafting_table" else None
            planner = RuntimePlanner(OpenAIPlanner.from_env(), skill=skill, model_timeout=opts.model_timeout)
        except BaseException:
            try:
                api.close()
            finally:
                lease.release()
            raise
    try:
        result = Runner(api, planner, goal=opts.goal, goal_item=opts.goal_item,
                        max_steps=opts.max_steps, max_seconds=opts.max_seconds,
                        log_file=opts.log, live=opts.live, goal_count=opts.goal_count,
                        keep_connected=keep_connected,
                        block_types=(LOGS + ["fire", "soul_fire", "lava", "water"])
                        if not opts.offline_demo and skill is not None else None).run()
        print(json.dumps({"outcome": result, "trace": opts.log}, ensure_ascii=False))
        return 0 if result == "complete" else 2
    finally:
        if not opts.offline_demo:
            try:
                api.close()
            finally:
                lease.release()

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Interrupted; see trajectory logs for recovery state", file=sys.stderr)
        sys.exit(130)
