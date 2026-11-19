"""执行动作并恢复会话，线上恢复沿用任务总预算。"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections import Counter
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from .api import (MinecraftClient, MinecraftError, TransportError, OBSERVE,
                  QUERY_POST, valid_position)
from .planner import OpenAIPlanner, StrategyPlanner, decode_decision
from .config import DEFAULT_ENV_FILE, load_env_file
from .perception import normalize_inventory, observe_world, parse_time, record_observation
from .exploration import rank_targets
from .executor import Executor
from .recovery import RecoveryPolicy, sanitize
from .state import RunnerLease
from .runtime_planner import PlanningInterrupted, RuntimePlanner, decide_with_safety
from .skills.crafting import LOGS, WorkbenchSkill
from .skills.survival import SurvivalRecovery
from .strategy import RECENT_ACTION_LIMIT

# Stations are placed by us, so they must be watched too: without them in the
# observation the strategy re-crafts and re-places a table forever, because it
# can never see the one it just put down.
STATIONS = ["crafting_table", "furnace"]
# Blocks the strategy is allowed to dig must be *observed*, otherwise the
# executor cannot ground the coordinates and rejects every dig.
DIGGABLE = ["stone", "cobblestone", "dirt", "grass_block", "deepslate",
            "andesite", "diorite", "granite", "gravel", "sand",
            "coal_ore", "iron_ore", "deepslate_iron_ore"]

DEFAULT_GOAL = "从空背包开始，通过采集木头，合成并获得 crafting_table；保持存活。"
ADVANCEMENT_ID = re.compile(r"[a-z0-9_.-]+:[a-z0-9_./-]+")
COMPLETED_ADVANCEMENTS = {"status": "completed", "include_recipes": False}
DEFAULT_LOG_FILE = Path(__file__).resolve().parents[2] / "test" / "trajectory.jsonl"
OBSERVE_RADIUS = 48
OBSERVE_BLOCK_LIMIT = 80
# Craft/window requests on the live server routinely take several seconds and
# occasionally tens of seconds; the old 30s client cut them off even though the
# server had already applied the craft, so the run retried finished work.
API_TIMEOUT_SECONDS = 150
LOG_TYPES = {"trace": 1}
TARGET_FAILURES = {"postcondition_failed", "path_not_found", "stalled", "out_of_reach",
                   "out_of_range", "no_such_entity", "nothing_to_dig", "undiggable", "dig_unconfirmed",
                   "protected_region"}
REPLANNABLE_ACTION_ERRORS = TARGET_FAILURES | {
    "ungrounded_target", "invalid_target", "missing_tool", "missing_ingredients", "missing_item",
    "need_crafting_table", "need_furnace", "inventory_full", "unsupported_skill", "unsupported_recipe",
    "no_recipe", "no_window", "no_support", "occupied", "place_failed", "blocked_by_self",
    "not_loaded", "not_hungry", "cannot_use", "need_block_target", "bad_args", "invalid_decision",
    "survival_risk", "target_attempt_exhausted", "interrupted", "window_rejected",
}
BLOCK_SEARCH_MAX_AGE_SECONDS = 30
SESSION_END_OUTCOMES = {"complete", "time_budget", "step_budget", "emergency_stop"}
AUTH_ERRORS = {"invalid_token", "unauthorized", "http_401"}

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


def _planner_world(world):
    """Copy of the world for the planner, with the evidence ledger renamed."""
    snapshot = deepcopy({key: value for key, value in world.items()
                         if key != "observations"})
    ledger = world.get("observations") or {}
    if ledger:
        snapshot["ledger"] = deepcopy(ledger)
    return snapshot


def show_progress(kind, **fields):
    row = {"type": kind, **fields}
    try:
        print(json.dumps(row, ensure_ascii=False), flush=True)
    except UnicodeEncodeError:
        # 库调用者可能提供旧编码的输出流，转义 JSON 仍可被完整解析。
        print(json.dumps(row, ensure_ascii=True), flush=True)


class SessionTimeBudget(TimeoutError):
    """线上会话尚未就绪时，任务总时间已用完。"""


class SessionAccess:
    """在同一 Client 上恢复认证或进服，遵守服务端重试间隔。"""

    def __init__(self, api, login=None):
        self.api, self.login = api, login
        self.next_retry = float("-inf")

    def recover(self, cause, clock):
        now = clock()
        authenticate = self.login is not None and (cause == "login" or cause in AUTH_ERRORS)
        if now < self.next_retry or (not authenticate and cause not in {"not_connected", "wrong_server", "not_ready"}):
            return None
        self.next_retry = now + 30
        row = {"why": cause, "result": "login" if authenticate else "connect"}
        try:
            if authenticate:
                self.login()
            else:
                self.api.act("connect", {})
        except (TimeoutError, MinecraftError, TransportError) as exc:
            row["error"] = {"code": getattr(exc, "code", type(exc).__name__)}
            details = getattr(exc, "details", {}) or {}
            received_at = clock()
            for key in ("cooldown_remaining_seconds", "retry_after_s"):
                seconds = details.get(key)
                if isinstance(seconds, (int, float)) and seconds > 0:
                    self.next_retry = max(self.next_retry, received_at + seconds)
        return row

    def close(self):
        if self.api.token:
            try:
                self.api.close()
            except (TimeoutError, MinecraftError, TransportError) as exc:
                show_progress("session_close_error", error={"code": getattr(exc, "code", type(exc).__name__)})


def wait_for_session_ready(access, *, deadline, timeout_seconds, on_status=None,
                           read_inventory=False, sleep=time.sleep, clock=time.monotonic):
    """反复检查线上就绪与初始背包，始终使用同一个任务截止时间。"""
    api = access.api
    cause, attempt = "login", 0
    while clock() < deadline:
        status_cause = None

        def report(state):
            nonlocal status_cause
            status_cause = state.get("error")
            if state.get("ready") is False and state.get("alive") is not False:
                status_cause = "wrong_server"
            if on_status is not None:
                on_status(state)

        access_result = access.recover(cause, clock)
        if access_result is not None:
            show_progress("session_access", **access_result)
        remaining = deadline - clock()
        if api.token and remaining > 0:
            try:
                api.ready(timeout_seconds=min(timeout_seconds, remaining), on_status=report)
                if clock() >= deadline:
                    break
                inventory = None
                if read_inventory:
                    issues = []
                    inventory = normalize_inventory(api.observe("inventory"), issues)
                    if issues:
                        raise TransportError("inventory: 启动背包数据无效")
                if clock() < deadline:
                    return inventory
                break
            except (TimeoutError, MinecraftError, TransportError) as exc:
                cause = getattr(exc, "code", None) or status_cause or type(exc).__name__
        attempt += 1
        if clock() < deadline:
            show_progress("session_wait", why="startup_unavailable", error={"code": cause}, attempt=attempt,
                          remaining_seconds=max(0, deadline - clock()))
            sleep(min(5, max(0, deadline - clock())))
    raise SessionTimeBudget(cause)

class Runner:
    def __init__(self, api, planner, *, pretty=False, goal=DEFAULT_GOAL,
                 goal_item="crafting_table", max_steps=60, max_seconds=900,
                 log_file=DEFAULT_LOG_FILE, sleep=time.sleep, live=False,
                 clock=time.monotonic, executor=None, max_failures=8,
                 recovery_max_attempts=3, recovery_max_seconds=30,
                 goal_count=1, goal_advancement=None, block_types=None, survival_recovery=True, initial_events_seq=0,
                 keep_connected=False, session_poll_seconds=5, session_wait_seconds=30, session_access=None):
        if (not isinstance(max_steps, int) or isinstance(max_steps, bool) or max_steps < 1
                or not isinstance(max_seconds, (int, float)) or isinstance(max_seconds, bool)
                or not 0 < max_seconds < float("inf")
                or not isinstance(max_failures, int) or isinstance(max_failures, bool) or max_failures < 1
                or not isinstance(goal_count, int) or isinstance(goal_count, bool) or goal_count < 1):
            raise ValueError("步数、时间和连续失败上限必须为有效正数")
        if any(not isinstance(value, (int, float)) or isinstance(value, bool)
               or not 0 < value < float("inf") for value in (session_poll_seconds, session_wait_seconds)):
            raise ValueError("会话恢复间隔和时间上限必须为有限正数")
        if goal_advancement is not None and (not isinstance(goal_advancement, str)
                                             or not ADVANCEMENT_ID.fullmatch(goal_advancement)):
            raise ValueError("目标进度需要完整 ID，例如 minecraft:story/upgrade_tools")
        self.api, self.planner = api, planner
        self.goal_advancement = goal_advancement
        self.goal_item = None if goal_advancement else goal_item
        self.goal = goal
        if goal_advancement:
            objective = f"保持存活并完成指定 Minecraft 进度 {goal_advancement}。"
            self.goal = objective if goal == DEFAULT_GOAL else objective + goal
        self.max_steps, self.max_seconds = max_steps, max_seconds
        self.sleep, self.log_file = sleep, Path(log_file)
        self.recent, self.known_positions = [], set()
        self.errors, self.advancements = Counter(), []
        self.consecutive_failures = 0
        self.live = live
        self.watch = None
        if pretty:
            from .watch import WatchPrinter
            self.watch = WatchPrinter()
        self.world = None
        self.clock, self.max_failures = clock, max_failures
        self.executor = executor or Executor(api, sleep=sleep, clock=clock)
        self.recovery = RecoveryPolicy(max_attempts=recovery_max_attempts,
                                       max_seconds=recovery_max_seconds)
        self.goal_count, self.block_types = goal_count, block_types
        # The caller may supply an already consumed cursor for this session.
        self.events_seq = int(initial_events_seq or 0)
        self.run_id = uuid4().hex
        self._running = False
        self.survival_recovery = survival_recovery
        self._survival_actions = 0
        self._uncertain_retreat_moves = set()
        self._planning_inflight = None
        self.keep_connected, self.session_poll_seconds = keep_connected, session_poll_seconds
        self.session_wait_seconds = session_wait_seconds
        self.session_access = session_access or SessionAccess(api)
        self._next_step = 1
        self._last_stop_error = None
        self._exhausted_targets = {}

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
                          ("step", "why", "scope", "cause", "attempt", "remaining_seconds", "max_attempts",
                           "max_seconds", "goal_item", "goal_advancement", "result", "error", "planning", "recovery",
                           "player", "message", "last_action", "pos", "health") if key in row})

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

    def _carry_block_searches(self, previous, world):
        """保留仍有效的方块观察与放置证据，优先使用本轮在该格的观察。"""
        dimension = world["status"].get("dimension")
        if not previous or not dimension or previous.get("status", {}).get("dimension") != dimension:
            return
        observed_cells = {tuple(block["pos"]) for block in world["blocks"]
                          if valid_position(block.get("pos"), block=True)}
        now = datetime.now(timezone.utc)
        for block in previous.get("blocks", []):
            source = block.get("source", {})
            if (source.get("endpoint") not in {"find_blocks", "get_block", "place"}
                    or source.get("dimension") != dimension
                    or block.get("invalidated") or not valid_position(block.get("pos"), block=True)):
                continue
            cell = tuple(block["pos"])
            identity = source.get("observation_id")
            proof = previous.get("observations", {}).get(identity)
            if cell in observed_cells or proof is None:
                continue
            age = (now - parse_time(source["observed_at"])).total_seconds()
            if not 0 <= age <= BLOCK_SEARCH_MAX_AGE_SECONDS:
                continue
            # 原始坐标、维度、时间戳和来源保持不变，由 A 的 rank_targets 再次核验。
            if identity not in world["observations"]:
                world["observations"][identity] = deepcopy(proof)
            world["blocks"].append(deepcopy(block))
            observed_cells.add(cell)

    def observe(self, step):
        previous = self.world
        if self.live:
            show_progress("observe_begin", step=step)
        _t_obs = self.clock()
        read_advancements = bool(self.goal_advancement) or step % 5 == 1
        world = observe_world(self.api, since=self.events_seq,
                              # The very first observation pays for every query
                              # at once; keep it small so the run starts moving,
                              # then widen once the loop is warm.
                              radius=32 if step <= 1 else OBSERVE_RADIUS,
                              limit=60 if step <= 1 else OBSERVE_BLOCK_LIMIT,
                              block_types=self.block_types,
                              include_events=self._running or step % 3 == 1,
                              include_advancements=read_advancements)
        if self.live:
            show_progress("observe_done", step=step,
                          seconds=round(self.clock() - _t_obs, 1))
        status = world["status"]
        # 即使 ready/alive 检查失败，也保留本轮事实供紧急分支处理。
        self.world = world
        self.events_seq = world["events"]["last_seq"]
        if status.get("ready") is not True:
            raise MinecraftError("not_ready", "bot is not in the survival server")
        if status.get("alive") is not True:
            raise MinecraftError("dead", "agent died; inspect logs before restarting")
        if self.goal_advancement:
            completed = self._completed_advancements(self._observed_advancement_result(world))
            if completed is not None:
                self.advancements = completed
        elif read_advancements and "advancements" not in world["errors"]:
            self.advancements = world["advancements"]
        world["advancements"] = self.advancements[-60:]
        self._carry_block_searches(previous, world)
        # A single find_blocks query shares one limit across every type, so
        # common stone crowds rare wood out of the window entirely -- the
        # strategy then never sees the trees standing 30 blocks away.  Ask for
        # the sparse families separately.
        self._top_up_sparse_blocks(world)
        world["candidates"] = rank_targets(world)
        # 原始观察账本留给执行器验证，模型继续接收约定的精简结构。
        self.world = world
        self._remember(status)
        self._remember({"blocks": [t for t in world["candidates"] if t["kind"] == "block"],
                        "entities": [t for t in world["candidates"] if t["kind"] == "entity"]})
        snapshot = {
            "goal": self.goal, "step": step,
            # The strategy needs the raw ledger to ground its own candidates,
            # but member A's contract says the planner snapshot has no
            # "observations" key -- so carry it under another name inside world.
            "world": _planner_world(world),
            "recent": deepcopy(self.recent), "known_positions": [list(p) for p in sorted(self.known_positions)[-30:]],
        }
        if self.goal_advancement:
            snapshot["goal_advancement"] = self.goal_advancement
        return snapshot

    @staticmethod
    def _observed_advancement_result(world):
        if "advancements" in world.get("errors", {}):
            return None
        return next((proof.get("result") for proof in reversed(world.get("observations", {}).values())
                     if proof.get("endpoint") == "advancements" and proof.get("args", {}).get("status") == "completed"
                     and proof.get("dimension") == world["status"].get("dimension")), None)

    @staticmethod
    def _completed_advancements(result):
        if not isinstance(result, dict) or result.get("ready") is False:
            return None
        entries = result.get("advancements")
        if not isinstance(entries, list):
            return None
        return [entry["id"] for entry in entries if isinstance(entry, dict) and isinstance(entry.get("id"), str)
                and entry.get("status", "completed") == "completed"]

    def _goal_complete(self, world, step, deadline, *, phase=None, refresh=False):
        if self.goal_advancement:
            if self.clock() >= deadline:
                return False
            if refresh:
                try:
                    result = self.api.observe("advancements", COMPLETED_ADVANCEMENTS)
                except (TimeoutError, MinecraftError, TransportError) as exc:
                    self.record({"type": "advancement_check_error", "step": step, "goal_advancement": self.goal_advancement,
                                 "error": {"code": getattr(exc, "code", "transport_error"), "message": str(exc)[:400]}})
                    return False
            else:
                result = self._observed_advancement_result(world)
            completed = self._completed_advancements(result)
            if completed is None or self.goal_advancement not in completed or self.clock() >= deadline:
                return False
            target = {"goal_advancement": self.goal_advancement}
        else:
            if not self.goal_item or world["inventory"]["counts"].get(self.goal_item, 0) < self.goal_count:
                return False
            target = {"goal_item": self.goal_item}
        row = {"type": "complete", "step": step, **target}
        if phase:
            row["phase"] = phase
        self.record(row)
        return True

    # Blocks that are common enough to fill a shared result limit must not be
    # allowed to hide the ones the plan actually needs.
    SPARSE_FAMILIES = {
        "log": tuple(LOGS),
        "ore": ("coal_ore", "deepslate_coal_ore", "iron_ore",
                "deepslate_iron_ore", "copper_ore", "deepslate_copper_ore",
                "gold_ore", "deepslate_gold_ore", "redstone_ore",
                "deepslate_redstone_ore", "diamond_ore",
                "deepslate_diamond_ore", "lapis_ore", "deepslate_lapis_ore"),
    }

    def _top_up_sparse_blocks(self, world):
        if not self.block_types:
            return
        missing = {block.get("name") for block in world.get("blocks") or []}
        for types in self.SPARSE_FAMILIES.values():
            if any(name in missing for name in types):
                continue
            args = {"types": list(types), "radius": OBSERVE_RADIUS, "limit": 8}
            try:
                found = self._call("find_blocks", args)
                record_observation(world, "find_blocks", found, args=args)
            except (MinecraftError, TransportError, ValueError):
                continue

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

    def _target_attempt(self, decision):
        if not decision or decision["action"] not in {"move_to", "dig"}:
            return None
        name, args = decision["action"], decision["args"]
        status = self.world["status"]
        if name == "move_to" and "entity_id" in args:
            destination = (args["entity_id"],)
            reach = max(2, args.get("range", 1))
        else:
            destination = tuple(args.get("pos", [args.get(axis) for axis in ("x", "y", "z")]))
            reach = args.get("range", 1) if name == "move_to" else None
        return status.get("dimension"), name, destination, reach

    def _recover(self, error, decision, step, deadline, *, known_failure=False, retry_until_deadline=False):
        now = self.clock()
        plan = self.recovery.handle(error, decision=decision, now=now, remaining_seconds=deadline - now,
                                    retry_until_deadline=retry_until_deadline)
        if known_failure and plan["reason"] == "recovery_exhausted" and now < deadline:
            code = error["code"]
            target = self._target_attempt(decision) if code in TARGET_FAILURES else None
            if target is not None:
                self._exhausted_targets[target] = code
                plan = {"action": "replan", "reason": "target_attempt_exhausted", "delay": 0}
            elif self.keep_connected and code in REPLANNABLE_ACTION_ERRORS:
                plan = {"action": "replan", "reason": "action_attempt_exhausted", "delay": 0}
            if plan["action"] == "replan":
                self.recent[-1]["recovery"] = plan
        self.errors[error["code"]] += 1
        self.record({"type": "recovery", "step": step, "error": error, "recovery": plan})
        if plan["action"] == "stop":
            self._last_stop_error = error["code"]
            self.record({"type": "stop", "step": step, "why": plan["reason"]})
            return plan["reason"]
        if plan["delay"]:
            self.sleep(plan["delay"])
        return None

    def run(self, *, deadline=None):
        self._running = True
        if deadline is None:
            deadline = self.clock() + self.max_seconds
        try:
            # 每次续跑都从下一步开始，沿用同一个总任务截止时间。
            while True:
                result = self._run(deadline=deadline)
                if result in {"complete", "emergency_stop"} or not self.keep_connected:
                    return result
                recovery_result = self._wait_connected(result, deadline)
                if recovery_result != "resume":
                    return recovery_result
        except KeyboardInterrupt:
            self.record({"type": "stop", "why": "interrupted"})
            raise
        finally:
            self._running = False

    def _end_session(self, why, cause):
        self.record({"type": "stop", "scope": "session", "why": why, "cause": cause,
                     "pending_action": self.executor.has_pending})
        return why

    def _wait_connected(self, reason, deadline):
        """等待安全状态或可核验结果，恢复反复失败时仍沿用任务总预算。"""
        if self.clock() >= deadline:
            return self._end_session("time_budget", reason)
        if self._next_step + self._survival_actions > self.max_steps:
            return self._end_session("step_budget", reason)
        quiet_since = self.clock()
        life_cleared = (self.executor.emergency or {}).get("life_changed", False)
        cause = (self._last_stop_error or reason) if reason == "recovery_exhausted" else reason
        self.record({"type": "session_paused", "why": reason, "cause": cause, "connected_policy": "task_budget",
                     "pending_action": self.executor.has_pending,
                     "remaining_seconds": deadline - quiet_since})
        attempt = 0
        while (remaining := deadline - self.clock()) > 0:
            retreating = (self.executor.emergency or {}).get("code") == "hurt_emergency"
            poll_seconds = min(1, self.session_poll_seconds) if retreating else self.session_poll_seconds
            self.sleep(min(poll_seconds, remaining))
            if self.clock() >= deadline:
                break
            attempt += 1
            try:
                world = observe_world(self.api, since=self.events_seq, include_blocks=False,
                                      include_events=True, include_advancements=True)
                self.world = world
                self.events_seq = world["events"]["last_seq"]
                if self.clock() >= deadline:
                    break
                emergency = self.executor.inspect_safety(world)
                if (emergency or {}).get("life_changed") and not life_cleared:
                    self._stop_for_safety(emergency, self._next_step - 1, deadline)
                    life_cleared = True
                    continue
                status = world["status"]
                if status.get("ready") is False and status.get("alive") is True:
                    access = self.session_access.recover("wrong_server", self.clock)
                    if access is not None:
                        self.record({"type": "session_access", **access})
                ready = (status.get("ready") is True and status.get("alive") is True and not status.get("busy")
                         and not world["events"].get("has_more")
                         and not world["issues"]
                         and not any(key in world["errors"] for key in ("events", "get_entities", "advancements")))
                if ready and not emergency and self.executor.has_pending:
                    decision = self.executor.pending_decision
                    execution = self.executor.reconcile(world, deadline=deadline)
                    self.events_seq = max(self.events_seq, world["events"]["last_seq"])
                    self.record({"type": "reconciliation", "step": self._next_step - 1,
                                 "decision": decision, "result": execution["result"],
                                 "error": execution["error"], "execution": execution})
                    if execution["status"] != "unknown":
                        self._remember_action_result(self._next_step - 1, decision, execution)
                    if execution["status"] in {"success", "partial"}:
                        self.recovery.resolved(decision)
                    if execution.get("emergency") or self.clock() >= deadline:
                        continue
                    status = world["status"]
                if ready and emergency and not self.executor.has_pending:
                    try:
                        emergency = self.executor.complete_survival_recovery(
                            world, quiet_since=quiet_since, deadline=deadline, life_sync=emergency["life_changed"])
                        if not emergency:
                            self._uncertain_retreat_moves.clear()
                    except MinecraftError:
                        pass
                inflight = self._planning_inflight is not None and not self._planning_inflight.is_set()
                self.record({"type": "session_wait", "why": reason, "attempt": attempt,
                             "remaining_seconds": max(0, deadline - self.clock()), "result": {
                    "ready": status.get("ready"), "alive": status.get("alive"),
                    "health": status.get("health"), "food": status.get("food"),
                    "pending_action": self.executor.has_pending, "model_inflight": inflight,
                    "emergency": (emergency or {}).get("code")}})
                if (ready and self.survival_recovery and (emergency or {}).get("code") == "hurt_emergency"
                        and (not self.executor.has_pending or self.executor.context.survival.retreat_hazards(world))):
                    stop = self._handle_safety(emergency, self._next_step - 1, deadline)
                    life_cleared = life_cleared or (self.executor.emergency or {}).get("life_changed", False)
                    if stop is None:
                        self.record({"type": "session_resumed", "why": reason, "step": self._next_step})
                        return "resume"
                    if self._next_step + self._survival_actions > self.max_steps:
                        return self._end_session("step_budget", reason)
                    continue
                if not ready or emergency or self.executor.has_pending:
                    continue
                self.advancements = world["advancements"]
                if self._goal_complete(world, self._next_step - 1, deadline, phase="session_wait"):
                    return "complete"
                self.consecutive_failures = 0
                self.recovery.observed(idle=True)
                self.record({"type": "session_resumed", "why": reason, "step": self._next_step})
                return "resume"
            except (TimeoutError, MinecraftError, TransportError, ValueError) as exc:
                code = getattr(exc, "code", "transport_error")
                self.record({"type": "session_wait", "why": reason, "attempt": attempt,
                             "remaining_seconds": max(0, deadline - self.clock()),
                             "error": {"code": code, "message": str(exc)[:400]}})
                if self.clock() < deadline:
                    access = self.session_access.recover(code, self.clock)
                    if access is not None:
                        self.record({"type": "session_access", **access})
        return self._end_session("time_budget", cause)

    def _poll_planning_safety(self):
        emergency = self.executor.poll_safety(self.world)
        self.events_seq = max(self.events_seq, self.world.get("events", {}).get("last_seq", 0))
        return emergency

    def _wait_for_prior_planning(self, step, deadline):
        """等待已作废的请求退出，继续检查安全，并沿用任务截止时间。"""
        inflight = self._planning_inflight
        if not inflight.is_set():
            self.record({"type": "planning_wait", "step": step, "why": "discarded_model_inflight",
                         "remaining_seconds": max(0, deadline - self.clock())})
        while not inflight.is_set():
            remaining = deadline - self.clock()
            if remaining <= 0:
                return None
            self.sleep(min(0.5, remaining))
            if self.clock() < deadline and not inflight.is_set():
                emergency = self._poll_planning_safety()
                if emergency:
                    return emergency
        self._planning_inflight = None
        return None

    def _handle_safety(self, emergency, step, deadline, *, snapshot=None, execution=None):
        if not self.survival_recovery or emergency["life_changed"] or emergency["code"] != "hurt_emergency":
            return self._stop_for_safety(emergency, step, deadline, snapshot=snapshot, execution=execution)
        self.record({"type": "emergency", "step": step, "error": emergency, "strategy": "survival_recovery",
                     "observation": snapshot, "execution": execution})
        recovery_window = min(30, self.session_wait_seconds) if self.keep_connected else 30
        recovery = SurvivalRecovery(self.executor, clock=self.clock, sleep=self.sleep, max_seconds=recovery_window)
        result = recovery.run(self.world, deadline=deadline,
                              max_actions=max(0, min(6, self.max_steps - step - self._survival_actions)),
                              uncertain_moves=self._uncertain_retreat_moves,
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
        if self.executor.has_pending:
            reason = "survival_recovered_pending"
            self.record({"type": "stop", "step": step, "why": reason})
            return reason
        try:
            self.executor.complete_survival_recovery(self.world, quiet_since=result["quiet_since"], deadline=deadline)
        except MinecraftError as exc:
            return self._stop_for_safety(current, step, deadline, record_emergency=False,
                                         survival_reason=exc.code)
        self._uncertain_retreat_moves.clear()
        self.consecutive_failures = 0
        self.recent.append({"step": step, "action": "survival_recovery", "result": result, "error": None})
        self.recent = self.recent[-RECENT_ACTION_LIMIT:]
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
            self._uncertain_retreat_moves.clear()
            self.known_positions.clear()
            self.recent.clear()
            self._exhausted_targets.clear()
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

    def _remember_action_result(self, step, decision, execution):
        name, args = decision["action"], decision["args"]
        result = execution["result"]
        window_action = name in {"window/view", "window/act"}
        row = {"step": step, "action": name, "args": execution.get("executed_args", args) if window_action else args,
               "result": result if window_action or result is None else condensed(result), "error": execution["error"]}
        verification = execution.get("verification", {})
        if verification.get("kind") == "dig" and "collected" in verification:
            row["verified_dig"] = {key: verification[key]
                                   for key in ("dug", "block_verified", "collected", "expected_item")}
        self.recent.append(row)
        self.recent = self.recent[-RECENT_ACTION_LIMIT:]

    def _record_strategy_probes(self, probes, snapshot):
        source = getattr(self.planner, "last_info", {}).get("source")
        if not isinstance(self.planner, StrategyPlanner) and source not in {"skill", "skill_fallback"}:
            return
        dimension = snapshot["world"]["status"].get("dimension")
        if not dimension or self.world["status"].get("dimension") != dimension:
            return
        for probe in probes:
            if not isinstance(probe, dict) or probe.get("endpoint") != "get_block":
                continue
            if probe.get("dimension") != dimension:
                continue
            args, result = probe.get("args"), probe.get("result")
            if not isinstance(args, dict) or not isinstance(result, dict):
                continue
            pos = args.get("pos")
            if (not valid_position(pos, block=True) or result.get("pos") != pos
                    or not isinstance(result.get("name"), str) or not result["name"]):
                continue
            try:
                observed_at = parse_time(probe.get("observed_at"))
            except (TypeError, ValueError):
                continue
            if 0 <= (datetime.now(timezone.utc) - observed_at).total_seconds() <= BLOCK_SEARCH_MAX_AGE_SECONDS:
                record_observation(self.world, "get_block", result, args=args, observed_at=observed_at)

    def _emergency_signal(self):
        """The bridge's emergency-stop latch, if this API exposes one.

        Remote game servers do not have the endpoint; a missing or failing
        query simply means "no stop requested" so the loop keeps working
        against them.
        """
        try:
            result = self.api.observe("stop_signal")
        except Exception:
            return None
        if isinstance(result, dict) and result.get("stop"):
            return result.get("signal") or {}
        return None

    def _report_emergency_stop(self, signal, step):
        last = (signal or {}).get("lastActivity") or {}
        player = (signal or {}).get("player")
        message = (signal or {}).get("message")
        row = {"why": "admin_stop", "step": step, "player": player, "message": message,
               "last_action": last, "pos": (signal or {}).get("pos"), "health": (signal or {}).get("health")}
        if not self.live:
            show_progress("emergency_stop", **row)
        self.record({"type": "emergency_stop", **row})

    def _run(self, *, deadline):
        for step in range(self._next_step, self.max_steps + 1):
            if step + self._survival_actions > self.max_steps:
                self.record({"type": "stop", "why": "step_budget", "step": step})
                return "step_budget"
            if self.clock() >= deadline:
                self.record({"type": "stop", "why": "time_budget", "step": step})
                return "time_budget"
            if self.consecutive_failures >= self.max_failures:
                self.record({"type": "stop", "why": "failure_guard", "step": step})
                return "failure_guard"
            signal = self._emergency_signal()
            if signal:
                self._report_emergency_stop(signal, step)
                return "emergency_stop"
            self._next_step = step + 1
            try:
                emergency = None
                if self._planning_inflight is not None:
                    emergency = self._wait_for_prior_planning(step, deadline)
                    if self.clock() >= deadline:
                        self.record({"type": "stop", "why": "time_budget", "step": step})
                        return "time_budget"
                snapshot = None
                if emergency is None:
                    snapshot = self.observe(step)
                    emergency = self.executor.inspect_safety(self.world)
                if emergency:
                    stop = self._handle_safety(emergency, step, deadline, snapshot=snapshot)
                    if stop:
                        return stop
                    continue
                if "events" in self.world.get("errors", {}):
                    raise MinecraftError("safety_unavailable", "无法取得安全事件，暂停任务并重新观察")
            except (TimeoutError, MinecraftError, TransportError) as exc:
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
                self.recent = self.recent[-RECENT_ACTION_LIMIT:]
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
                if execution["status"] != "unknown":
                    self._remember_action_result(step, decision, execution)
                if execution.get("emergency"):
                    stop = self._handle_safety(execution["emergency"], step, deadline,
                                               snapshot=snapshot, execution=execution)
                    if stop:
                        return stop
                    continue
                if execution["status"] in {"success", "partial"}:
                    self.consecutive_failures = 0
                    self.recovery.resolved(decision)
                    if self._goal_complete(self.world, step, deadline, refresh=True):
                        return "complete"
                else:
                    self.consecutive_failures += 1
                    stop = self._recover(execution["error"], decision, step, deadline,
                                         known_failure=execution["status"] == "failed")
                    if stop:
                        return stop
                continue
            if self._goal_complete(self.world, step, deadline):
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
                decision = decide_with_safety(self.planner, snapshot, deadline=deadline,
                                              clock=self.clock, check_safety=self._poll_planning_safety)
                decision = decode_decision(json.dumps(decision, ensure_ascii=False))
                self._record_strategy_probes(decision.pop("observations", []), snapshot)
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
            except (RuntimeError, ValueError, KeyError, TimeoutError, TypeError) as exc:
                if not self.keep_connected:
                    self.consecutive_failures += 1
                error = {"code": "planner_error", "message": str(exc)[:450]}
                self.recent.append({"error": error})
                self.record({"type": "decision_error", "step": step, "observation": snapshot,
                             "decision": None, "result": None, "error": error,
                             "planning": deepcopy(getattr(self.planner, "last_info", {}))})
                self.recent = self.recent[-RECENT_ACTION_LIMIT:]
                stop = self._recover(error, None, step, deadline, retry_until_deadline=self.keep_connected)
                if stop:
                    return stop
                continue
            if self.watch is not None:
                self.watch.planning(step)
                self.watch.decision(
                    step, decision,
                    source=(getattr(self.planner, "last_info", {}) or {}).get("source"))
            if self.live:
                # Enrich the decision line so an idle-looking step can be told
                # apart from a missing-information step at a glance.
                _world = self.world or {}
                _status = _world.get("status") or {}
                _inv = (_world.get("inventory") or {}).get("counts") or {}
                show_progress("decision", step=step,
                              see_pos=[round(v) for v in (_status.get("pos") or [])],
                              see_hp=round(_status.get("health") or 0, 1),
                              see_food=_status.get("food"),
                              see_bags={k: v for k, v in sorted(_inv.items(),
                                                                key=lambda kv: -kv[1])[:6]},
                              see_blocks=len(_world.get("blocks") or []),
                              see_candidates=len(_world.get("candidates") or []),
                              see_entities=len(_world.get("entities") or []),
                              **decision)
            exhausted = self._exhausted_targets.get(self._target_attempt(decision))
            if exhausted:
                execution = {"status": "failed", "result": None, "skipped": True, "elapsed_ms": 0,
                             "verification": {"verified": False}, "error": {
                                 "code": "target_attempt_exhausted", "details": {"cause": exhausted},
                                 "message": "该动作方案恢复额度已用尽，请更换目标或操作方案"}}
            else:
                execution = self.executor.execute(decision, self.world, deadline=deadline)
            self.events_seq = max(self.events_seq, self.world.get("events", {}).get("last_seq", 0))
            result, error = execution["result"], execution["error"]
            if execution["status"] in {"success", "partial"}:
                self.consecutive_failures = 0
                self.recovery.resolved(decision)
            elif not (self.keep_connected and execution["status"] == "failed" and error
                      and error["code"] in REPLANNABLE_ACTION_ERRORS):
                self.consecutive_failures += 1
            if self.watch is not None:
                self.watch.action(step, execution, result=result, error=error)
            row = {"type": "trace", "step": step, "goal": self.goal,
                   "observation": snapshot, "decision": decision,
                   "result": result, "error": error, "execution": execution}
            if hasattr(self.planner, "last_info"):
                row["planning"] = deepcopy(self.planner.last_info)
            self.record(row)
            self._remember_action_result(step, decision, execution)
            if execution.get("emergency"):
                stop = self._handle_safety(execution["emergency"], step, deadline,
                                           snapshot=snapshot, execution=execution)
                if stop:
                    return stop
                continue
            if exhausted:
                self.errors[error["code"]] += 1
                continue
            if execution["status"] in {"success", "partial"} and self._goal_complete(
                    self.world, step, deadline, refresh=True):
                return "complete"
            if execution["status"] == "partial":
                self.errors[error["code"]] += 1
                continue
            if error:
                stop = self._recover(error, decision, step, deadline, known_failure=execution["status"] == "failed")
                if stop:
                    return stop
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
    completion = parser.add_mutually_exclusive_group()
    completion.add_argument("--goal-item", default="crafting_table",
                            help="Inventory item that determines success; empty disables completion check")
    completion.add_argument("--goal-advancement", help="指定进度完整 ID，例如 minecraft:story/upgrade_tools")
    parser.add_argument("--max-steps", type=int, default=60)
    parser.add_argument("--planning-mode", choices=("hybrid", "llm"), default="hybrid",
                        help="默认 hybrid，规则策略优先、模型补充；llm 为逐轮模型规划")
    parser.add_argument("--model-timeout", type=float, default=None,
                        help="Optional model request timeout; defaults to the model client's setting")
    parser.add_argument("--goal-count", type=int, default=1,
                        help="Required target item count; use initial count + 1 to verify a new item")
    parser.add_argument("--max-seconds", type=int, default=900)
    parser.add_argument("--ready-timeout", type=int, default=45,
                        help="每轮进服就绪检查的时间上限")
    parser.add_argument("--pretty", action="store_true",
                        help="人类可读实时显示：只打印 B 的策略与 C 的行动")
    parser.add_argument("--live", action="store_true",
                        help="Print join status, decisions before actions, and action results")
    parser.add_argument("--stop-on-incomplete", action="store_true",
                        help="兼容旧命令，线上忽略；短测请设置较小的任务预算")
    parser.add_argument("--session-wait-seconds", type=float, default=30,
                        help="单轮生存恢复时间上限，默认 30 秒")
    parser.add_argument("--log", default=str(DEFAULT_LOG_FILE))
    opts = parser.parse_args(argv)
    if opts.goal_advancement is not None and not ADVANCEMENT_ID.fullmatch(opts.goal_advancement):
        parser.error("--goal-advancement 需要完整进度 ID，例如 minecraft:story/upgrade_tools")
    keep_connected = not opts.offline_demo
    if (opts.max_steps < 1 or opts.goal_count < 1 or not 1 <= opts.max_seconds <= 28800
            or (opts.model_timeout is not None and not 0 < opts.model_timeout < float("inf"))):
        parser.error("invalid step/time budget")
    if opts.ready_timeout < 1:
        parser.error("--ready-timeout must be positive")
    if not 0 < opts.session_wait_seconds < float("inf"):
        parser.error("--session-wait-seconds 必须为有限正数")
    if opts.offline_demo:
        api, planner = FakeAPI(), ScriptedPlanner()
        lease = None
        skill = None
        access = deadline = None
    else:
        load_env_file(DEFAULT_ENV_FILE)
        missing = [key for key in ("MC_AGENT_USERNAME", "MC_AGENT_PASSWORD", "LLM_API_KEY", "LLM_MODEL")
                   if not os.environ.get(key)]
        if missing:
            raise ValueError("Missing settings: " + ", ".join(missing)
                             + f"; edit {DEFAULT_ENV_FILE} or set process environment variables")
        api = MinecraftClient(os.getenv("MC_AGENT_API_URL", "https://apiin.nmo.net.cn/api/v1"),
                              timeout=API_TIMEOUT_SECONDS)
        if opts.planning_mode == "hybrid":
            if not opts.goal_advancement and opts.goal_item == "crafting_table" and opts.goal_count == 1:
                skill = WorkbenchSkill()
            else:
                skill = StrategyPlanner(api=api, goal_item=opts.goal_item, goal_count=opts.goal_count)
        else:
            skill = None
        planner = RuntimePlanner(OpenAIPlanner.from_env(), skill=skill, model_timeout=opts.model_timeout)
        access = SessionAccess(api, login=lambda: api.login(os.environ["MC_AGENT_USERNAME"], os.environ["MC_AGENT_PASSWORD"]))
        lease = RunnerLease(os.environ["MC_AGENT_USERNAME"])
        lease.acquire()
        deadline = time.monotonic() + opts.max_seconds
    should_close = False
    try:
        if access is not None:
            if opts.live:
                show_progress("logging_in", api_url=api.base_url)
            wait_for_session_ready(access, deadline=deadline, timeout_seconds=opts.ready_timeout,
                                   on_status=(lambda state: show_progress("waiting_ready", **state)) if opts.live else None)
        result = Runner(api, planner, pretty=opts.pretty, goal=opts.goal, goal_item=opts.goal_item,
                        goal_advancement=opts.goal_advancement,
                        max_steps=opts.max_steps, max_seconds=opts.max_seconds,
                        log_file=opts.log, live=opts.live, goal_count=opts.goal_count,
                        keep_connected=keep_connected, session_access=access,
                        session_wait_seconds=opts.session_wait_seconds,
                        block_types=(LOGS + STATIONS + DIGGABLE + ["fire", "soul_fire", "lava", "water"])
                        if skill is not None else None).run(deadline=deadline)
        should_close = result in SESSION_END_OUTCOMES
        print(json.dumps({"outcome": result, "trace": opts.log}, ensure_ascii=False))
        return 0 if result == "complete" else 2
    except SessionTimeBudget as exc:
        should_close = True
        show_progress("stop", scope="session", why="time_budget", cause=str(exc))
        return 2
    except KeyboardInterrupt:
        should_close = True
        raise
    finally:
        if lease is not None:
            try:
                if should_close:
                    access.close()
            finally:
                lease.release()

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Interrupted; see trajectory logs for recovery state", file=sys.stderr)
        sys.exit(130)
