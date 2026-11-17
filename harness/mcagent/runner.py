"""Bounded observe-plan-act loop, with offline deterministic demo."""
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
from .perception import observe_world
from .exploration import rank_targets
from .executor import Executor
from .recovery import RecoveryPolicy, sanitize
from .state import RunnerLease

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

class Runner:
    def __init__(self, api, planner, *, goal=DEFAULT_GOAL,
                 goal_item="crafting_table", max_steps=60, max_seconds=900,
                 log_file=DEFAULT_LOG_FILE, sleep=time.sleep, live=False,
                 clock=time.monotonic, executor=None, max_failures=8,
                 recovery_max_attempts=3, recovery_max_seconds=30,
                 goal_count=1, block_types=None):
        if (not isinstance(max_steps, int) or isinstance(max_steps, bool) or max_steps < 1
                or not isinstance(max_seconds, (int, float)) or isinstance(max_seconds, bool)
                or not 0 < max_seconds < float("inf")
                or not isinstance(max_failures, int) or isinstance(max_failures, bool) or max_failures < 1
                or not isinstance(goal_count, int) or isinstance(goal_count, bool) or goal_count < 1):
            raise ValueError("步数、时间和连续失败上限必须为有效正数")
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

    def record(self, row):
        row = sanitize({"at": datetime.now(timezone.utc).isoformat(), "run_id": self.run_id, **row},
                       (getattr(self.api, "token", None), getattr(self.planner, "api_key", None),
                        os.environ.get("MC_AGENT_PASSWORD"), os.environ.get("LLM_API_KEY")))
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        if self.live:
            show_progress(row["type"], **{key: row[key] for key in
                          ("step", "why", "goal_item", "result", "error") if key in row})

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
                              include_events=step % 3 == 1,
                              include_advancements=step % 5 == 1)
        status = world["status"]
        if status.get("ready") is not True:
            raise MinecraftError("not_ready", "bot is not in the survival server")
        if status.get("alive") is not True:
            raise MinecraftError("dead", "agent died; inspect logs before restarting")
        self.events_seq = world["events"]["last_seq"]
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
            self.record({"type": "stop", "step": step, "why": plan["reason"]})
            return plan["reason"]
        if plan["delay"]:
            self.sleep(plan["delay"])
        return None

    def run(self):
        try:
            return self._run()
        except KeyboardInterrupt:
            self.record({"type": "stop", "why": "interrupted"})
            raise

    def _run(self):
        deadline = self.clock() + self.max_seconds
        for step in range(1, self.max_steps + 1):
            if self.clock() >= deadline:
                self.record({"type": "stop", "why": "time_budget", "step": step})
                return "time_budget"
            if self.consecutive_failures >= self.max_failures:
                self.record({"type": "stop", "why": "failure_guard", "step": step})
                return "failure_guard"
            try:
                snapshot = self.observe(step)
            except (MinecraftError, TransportError) as exc:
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
                self.record({"type": "reconciliation", "step": step, "observation": snapshot,
                             "decision": decision, "result": execution["result"],
                             "error": execution["error"], "execution": execution})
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
                decision = self.planner.decide(snapshot)
                decision = decode_decision(json.dumps(decision, ensure_ascii=False))
                name, args = decision["action"], decision["args"]
            except (RuntimeError, ValueError, KeyError) as exc:
                self.consecutive_failures += 1
                error = {"code": "planner_error", "message": str(exc)[:450]}
                self.recent.append({"error": error})
                self.record({"type": "decision_error", "step": step, "observation": snapshot,
                             "decision": None, "result": None, "error": error})
                self.recent = self.recent[-8:]
                stop = self._recover(error, None, step, deadline)
                if stop:
                    return stop
                continue
            if self.live:
                show_progress("decision", step=step, **decision)
            execution = self.executor.execute(decision, self.world, deadline=deadline)
            result, error = execution["result"], execution["error"]
            if execution["status"] == "success":
                self.consecutive_failures = 0
                self.recovery.resolved(decision)
            else:
                self.consecutive_failures += 1
            row = {"type": "trace", "step": step, "goal": self.goal,
                   "observation": snapshot, "decision": decision,
                   "result": result, "error": error, "execution": execution}
            self.record(row)
            self.recent.append({
                "action": name, "args": args,
                "result": condensed(result) if result is not None else None,
                "error": error
            })
            self.recent = self.recent[-8:]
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
    parser.add_argument("--goal-count", type=int, default=1,
                        help="Required target item count; use initial count + 1 to verify a new item")
    parser.add_argument("--max-seconds", type=int, default=900)
    parser.add_argument("--ready-timeout", type=int, default=45,
                        help="Seconds to wait for the bot to join the survival server")
    parser.add_argument("--live", action="store_true",
                        help="Print join status, decisions before actions, and action results")
    parser.add_argument("--log", default=str(DEFAULT_LOG_FILE))
    opts = parser.parse_args(argv)
    if opts.max_steps < 1 or opts.goal_count < 1 or not 1 <= opts.max_seconds <= 28800:
        parser.error("invalid step/time budget")
    if opts.ready_timeout < 1:
        parser.error("--ready-timeout must be positive")
    if opts.offline_demo:
        api, planner = FakeAPI(), ScriptedPlanner()
        lease = None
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
            api.ready(timeout_seconds=opts.ready_timeout,
                      on_status=(lambda state: show_progress("waiting_ready", **state)) if opts.live else None)
            planner = OpenAIPlanner.from_env()
        except BaseException:
            try:
                api.close()
            finally:
                lease.release()
            raise
    try:
        result = Runner(api, planner, goal=opts.goal, goal_item=opts.goal_item,
                        max_steps=opts.max_steps, max_seconds=opts.max_seconds,
                        log_file=opts.log, live=opts.live, goal_count=opts.goal_count).run()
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
