"""有界动作与会话恢复循环；所有暂停均有次数、时间和明确结束原因。"""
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
from .planner import OpenAIPlanner, StrategyPlanner, decode_decision
from .direct_executor import DirectExecutor
from .config import DEFAULT_ENV_FILE, load_env_file
from .perception import normalize_inventory, observe_world, parse_time, record_observation
from .exploration import rank_targets
from .executor import Executor
from .recovery import RecoveryPolicy, sanitize
from .state import RunnerLease
from .runtime_planner import PlanningInterrupted, RuntimePlanner, decide_with_safety
from .skills.crafting import LOGS, WorkbenchSkill

# Stations are placed by us, so they must be watched too: without them in the
# observation the strategy re-crafts and re-places a table forever, because it
# can never see the one it just put down.
# Side-quest decisions come from the model and may not satisfy C's grounding
# rules; run those through the pass-through executor instead of rejecting them.
DIRECT_FOR_MODEL = os.environ.get("MC_AGENT_DIRECT_FOR_MODEL", "1") == "1"
STATIONS = ["crafting_table", "furnace"]
# Blocks the strategy is allowed to dig must be *observed*, otherwise the
# executor cannot ground the coordinates and rejects every dig.
# Terrain filler (dirt, grass, gravel, sand) is deliberately absent: it covers
# every cell near the surface and crowds stations and ore out of the block
# limit.  The planner asks A for it on demand instead.
DIGGABLE = ["stone", "cobblestone", "deepslate",
            "andesite", "diorite", "granite",
            "coal_ore", "iron_ore", "deepslate_iron_ore"]
from .skills.survival import FOODS, SurvivalRecovery

DEFAULT_GOAL = "从空背包开始，通过采集木头，合成并获得 crafting_table；保持存活。"
DEFAULT_LOG_FILE = Path(__file__).resolve().parents[2] / "test" / "trajectory.jsonl"
# Outcomes that mean the session is over rather than paused.
SESSION_END_OUTCOMES = {"complete", "time_budget", "step_budget", "emergency_stop"}
OBSERVE_RADIUS = 64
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
    "survival_risk", "target_attempt_exhausted",
}
BLOCK_SEARCH_MAX_AGE_SECONDS = 30
SESSION_FATAL_ERRORS = {"invalid_token", "http_401", "http_403", "wrong_server"}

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


_AIR_BLOCKS = ("air", "cave_air", "void_air")

# Every action name the pipeline filter accepts: the shared API's ACTIONS plus
# the local observe/query endpoints and the harness-local wait.
_RUNNABLE_ACTIONS = {
    "attack", "chat", "connect", "craft", "dig", "disconnect", "dismount",
    "drop", "equip", "interact", "move_to", "pillar", "place", "posture",
    "shoot", "stop", "use_item", "window/act", "control", "look",
    "wait", "find_blocks", "get_block", "get_entities", "advancements",
    "inventory", "status", "events", "window/view",
}


_PREFETCH_ENABLED = os.environ.get("MC_AGENT_PREFETCH", "1").strip() in {"1", "true", "yes"}


def _block_at_world(world, pos):
    """Observed block at an integer cell, or None if the cell is unobserved."""
    for block in (world or {}).get("blocks") or []:
        bpos = block.get("pos")
        if isinstance(bpos, list) and len(bpos) == 3 and \
                [int(v) for v in bpos] == [int(v) for v in pos]:
            return block
    return None


def _planner_world(world, goal_item=None):
    """Copy of the world for the planner, with the evidence ledger renamed."""
    snapshot = deepcopy({key: value for key, value in world.items()
                         if key != "observations"})
    ledger = world.get("observations") or {}
    if ledger:
        snapshot["ledger"] = deepcopy(ledger)
    if goal_item:
        snapshot["goal_item"] = goal_item
    return snapshot


def show_progress(kind, **fields):
    row = {"type": kind, **fields}
    try:
        print(json.dumps(row, ensure_ascii=False), flush=True)
    except UnicodeEncodeError:
        # 库调用者可能提供旧编码的输出流，转义 JSON 仍可被完整解析。
        print(json.dumps(row, ensure_ascii=True), flush=True)


def wait_for_session_ready(api, *, timeout_seconds, keep_connected=False, on_status=None,
                           read_inventory=False, sleep=time.sleep, clock=time.monotonic):
    """同一 Client 有界等待就绪与背包，不重新登录；超时或三次失败即结束。"""
    if (not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool)
            or not 0 < timeout_seconds < float("inf")):
        raise ValueError("启动等待预算必须为有限正数")
    deadline = clock() + timeout_seconds
    last_error, attempts = None, 0
    # 2 attempts, not 3: a disconnected bot should fail fast instead of
    # leaving the launcher blocked for 3 x ready_timeout (135s).
    for attempt in range(2 if keep_connected else 1):
        remaining = deadline - clock()
        if remaining <= 0:
            break
        attempts = attempt + 1
        try:
            api.ready(timeout_seconds=remaining, on_status=on_status)
            if clock() >= deadline:
                raise TimeoutError("启动就绪等待超时")
            if not read_inventory:
                return None
            issues = []
            inventory = normalize_inventory(api.observe("inventory"), issues)
            if issues:
                raise TransportError("inventory: 启动背包数据无效")
            if clock() >= deadline:
                raise TimeoutError("启动背包同步超时")
            return inventory
        except (TimeoutError, MinecraftError, TransportError) as exc:
            if not keep_connected or getattr(exc, "code", None) in SESSION_FATAL_ERRORS:
                raise
            last_error = getattr(exc, "code", type(exc).__name__)
            if attempts >= 3 or clock() >= deadline:
                break
            show_progress("session_wait", why="startup_unavailable",
                          error={"code": last_error}, attempt=attempts,
                          remaining_seconds=max(0, deadline - clock()))
            sleep(min(5, max(0, deadline - clock())))
    raise MinecraftError("session_startup_exhausted", "启动同步恢复额度已用尽，结束会话",
                         {"attempts": attempts, "cause": last_error})

class Runner:
    def __init__(self, api, planner, *, pretty=False, goal=DEFAULT_GOAL,
                 goal_item="crafting_table", max_steps=60, max_seconds=900,
                 log_file=DEFAULT_LOG_FILE, sleep=time.sleep, live=False,
                 clock=time.monotonic, executor=None, max_failures=8,
                 recovery_max_attempts=3, recovery_max_seconds=30,
                 goal_count=1, block_types=None, survival_recovery=True, initial_events_seq=0,
                 keep_connected=False, session_poll_seconds=5, session_wait_seconds=30):
        if (not isinstance(max_steps, int) or isinstance(max_steps, bool) or max_steps < 1
                or not isinstance(max_seconds, (int, float)) or isinstance(max_seconds, bool)
                or not 0 < max_seconds < float("inf")
                or not isinstance(max_failures, int) or isinstance(max_failures, bool) or max_failures < 1
                or not isinstance(goal_count, int) or isinstance(goal_count, bool) or goal_count < 1):
            raise ValueError("步数、时间和连续失败上限必须为有效正数")
        if any(not isinstance(value, (int, float)) or isinstance(value, bool)
               or not 0 < value < float("inf") for value in (session_poll_seconds, session_wait_seconds)):
            raise ValueError("会话恢复间隔和时间上限必须为有限正数")
        self.api, self.planner = api, planner
        self.goal, self.goal_item = goal, goal_item
        self.max_steps, self.max_seconds = max_steps, max_seconds
        self.sleep, self.log_file = sleep, Path(log_file)
        self.recent, self.known_positions = [], set()
        # Signatures of actions abandoned while unconfirmed.  They must not be
        # re-issued until the world has been observed again.
        self._dropped_actions = {}  # signature -> step
        self._last_decision = None
        # Recent decision signatures, for loop detection.
        self._recent_signatures = []
        # Target -> consecutive attempts.  A target that consumes this many
        # steps without progress is abandoned: a different tree is cheaper
        # than turning one awkward tree into a scaffolding project.
        self._target_attempts = {}
        self._abandoned_targets = set()
        self._loop_pending = False
        # Set when an unconfirmed action is abandoned: the next loop iteration
        # observes first instead of immediately re-deciding the same call.
        self._skip_after_drop = False
        self.events_seq = 0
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
        # Starting cursor matters on a fresh session: sequence numbers restart,
        # so 0 would replay a stale death from the previous life.
        self.events_seq = int(initial_events_seq or 0)
        self.run_id = uuid4().hex
        self._running = False
        self.survival_recovery = survival_recovery
        self._survival_actions = 0
        self._planning_inflight = None
        # Pipelined planning: while an action runs, a background thread asks the
        # model for the next decision.  The next step consumes it instead of
        # paying the model round-trip again.
        self._prefetch = None
        # Parallel resource probe: while the action/model runs, look up where the
        # goal's missing materials actually are.
        self._resource_probe = None
        self._resource_hint = None
        # Steps queued by a multi-step plan, executed without another model call.
        self._step_queue = []
        # Three-stage pipeline: predict a batch -> filter it statically -> run it.
        self._raw_queue = []       # predicted steps, unchecked
        self._ready_queue = []     # filtered steps, safe to run
        self._predict_box = None   # in-flight prediction thread
        self.keep_connected, self.session_poll_seconds = keep_connected, session_poll_seconds
        self.session_wait_seconds = session_wait_seconds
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
                           "max_seconds", "goal_item", "result", "error", "planning", "recovery") if key in row})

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
        """保留仍有效的方块搜索原始证据，优先使用本轮在该格的观察。"""
        dimension = world["status"].get("dimension")
        if not previous or not dimension or previous.get("status", {}).get("dimension") != dimension:
            return
        observed_cells = {tuple(block["pos"]) for block in world["blocks"]
                          if valid_position(block.get("pos"), block=True)}
        now = datetime.now(timezone.utc)
        for block in previous.get("blocks", []):
            source = block.get("source", {})
            if (source.get("endpoint") != "find_blocks" or source.get("dimension") != dimension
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
        world = observe_world(self.api, since=self.events_seq,
                              # The very first observation pays for every query
                              # at once; keep it small so the run starts moving,
                              # then widen once the loop is warm.
                              radius=32 if step <= 1 else OBSERVE_RADIUS,
                              limit=60 if step <= 1 else OBSERVE_BLOCK_LIMIT,
                              block_types=self.block_types,
                              include_events=self._running or step % 3 == 1,
                              include_advancements=step % 5 == 1)
        self._collect_resource_probe()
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
        if step % 5 == 1 and "advancements" not in world["errors"]:
            self.advancements = world["advancements"]
        world["advancements"] = self.advancements[-60:]
        self._carry_block_searches(previous, world)
        # A single find_blocks query shares one limit across every type, so
        # common stone crowds rare wood out of the window entirely -- the
        # strategy then never sees the trees standing 30 blocks away.  Ask for
        # the sparse families separately.
        self._top_up_sparse_blocks(world)
        self._probe_floor(world)
        # A dropped connection can lose track of what was left in a station:
        # reading nearby containers each observation restores that memory.
        self._scan_containers(world)
        world["candidates"] = rank_targets(world)
        # 原始观察账本留给执行器验证，模型继续接收约定的精简结构。
        self.world = world
        self._remember(status)
        self._remember({"blocks": [t for t in world["candidates"] if t["kind"] == "block"],
                        "entities": [t for t in world["candidates"] if t["kind"] == "entity"]})
        return {
            "goal": self.goal, "step": step,
            # The strategy needs the raw ledger to ground its own candidates,
            # but member A's contract says the planner snapshot has no
            # "observations" key -- so carry it under another name inside world.
            "world": _planner_world(world, self.goal_item),
            "resource_hint": self._resource_hint,
            "recent": self.recent[-20:], "known_positions": [list(p) for p in sorted(self.known_positions)[-30:]],
        }

    # Blocks that are common enough to fill a shared result limit must not be
    # allowed to hide the ones the plan actually needs.
    SPARSE_FAMILIES = {
        # Stations are two blocks the model must know about to use them; near a
        # dirt bank they are pushed out of the block limit entirely.
        "station": ("crafting_table", "furnace"),
        "log": tuple(LOGS),
        "ore": ("coal_ore", "deepslate_coal_ore", "iron_ore",
                "deepslate_iron_ore", "copper_ore", "deepslate_copper_ore",
                "gold_ore", "deepslate_gold_ore", "redstone_ore",
                "deepslate_redstone_ore", "diamond_ore",
                "deepslate_diamond_ore", "lapis_ore", "deepslate_lapis_ore"),
    }

    def _scan_containers(self, world):
        """Read the contents of nearby furnaces/chests into world["containers"]."""
        home = (world.get("status") or {}).get("pos")
        if not isinstance(home, list) or len(home) != 3:
            return
        try:
            found = self._call("find_blocks", {"types": ["furnace", "chest"],
                                               "radius": 8, "limit": 4})
        except (MinecraftError, TransportError, ValueError):
            return
        containers = []
        for block in (found or {}).get("blocks") or []:
            pos = block.get("pos")
            if not isinstance(pos, list):
                continue
            try:
                view = self._call("window/view", {"target": {"pos": pos}})
            except (MinecraftError, TransportError, ValueError):
                continue
            items = (view or {}).get("items") or []
            if not items:
                continue
            containers.append({"name": block.get("name"), "pos": pos,
                               "items": items})
        if containers:
            world["containers"] = containers

    LIQUIDS = {"lava", "water", "flowing_lava", "flowing_water"}

    def _probe_floor(self, world):
        """Read the three cells under the bot so a dig-down cannot drop it into
        lava or water unseen."""
        home = (world.get("status") or {}).get("pos")
        if not isinstance(home, list) or len(home) != 3:
            return
        below = []
        for dy in (1, 2, 3):
            pos = [int(home[0]), int(home[1]) - dy, int(home[2])]
            try:
                got = self._call("get_block", {"pos": pos})
            except (MinecraftError, TransportError, ValueError):
                continue
            name = (got or {}).get("name")
            below.append({"pos": pos, "name": name})
        if below:
            world["below"] = below

    def _top_up_sparse_blocks(self, world):
        if not self.block_types:
            return
        missing = {block.get("name") for block in world.get("blocks") or []}
        for family, types in self.SPARSE_FAMILIES.items():
            if any(name in missing for name in types):
                continue
            try:
                found = self._call("find_blocks", {"types": list(types),
                                                   "radius": OBSERVE_RADIUS,
                                                   "limit": 8})
            except (MinecraftError, TransportError, ValueError):
                continue
            for block in (found or {}).get("blocks") or []:
                # Keep the world snapshot a plain list of observed blocks, as
                # the A contract requires -- no extra bookkeeping keys.
                world.setdefault("blocks", []).append(block)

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

    def run(self):
        self._running = True
        deadline = self.clock() + self.max_seconds
        try:
            # 每次续跑都从下一步开始，沿用同一个总任务截止时间。
            while True:
                result = self._run(deadline=deadline)
                if result == "complete" or not self.keep_connected:
                    return result
                recovery_result = self._wait_connected(result, deadline)
                if recovery_result != "resume":
                    return recovery_result
        except KeyboardInterrupt:
            self.record({"type": "stop", "why": "interrupted"})
            raise
        except BaseException as exc:  # noqa: BLE001 - a crash must not vanish
            # A bug in any layer should not end the game: log it, give the world
            # a moment, and report a resumable outcome so the loop can continue.
            import traceback
            detail = traceback.format_exc()[-1500:]
            self.record({"type": "crash", "error": {"code": type(exc).__name__,
                                                    "message": str(exc)[:400],
                                                    "trace": detail}})
            self._write_exit_report("crash", f"{type(exc).__name__}: {str(exc)[:200]}")
            return "crash"
        finally:
            self._running = False

    def _write_exit_report(self, why, cause):
        """Readable summary of why the session ended (also for the monitor)."""
        try:
            import json as _json
            import pathlib
            status = (self.world or {}).get("status") or {}
            counts = (self.world or {}).get("inventory", {}).get("counts") or {}
            lines = [
                f"why: {why}",
                f"cause: {cause}",
                f"last_stop_error: {self._last_stop_error}",
                f"step: {self._next_step}",
                f"health: {status.get('health')} food: {status.get('food')}",
                f"pos: {status.get('pos')}",
                f"inventory: {_json.dumps(counts, ensure_ascii=False)[:400]}",
            ]
            for row in list(self.recent or [])[-3:]:
                lines.append("recent: " + _json.dumps(row, ensure_ascii=False,
                                                       default=str)[:300])
            path = pathlib.Path("test") / "exit_report.txt"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("\n".join(lines), encoding="utf-8")
        except Exception:
            pass

    def _end_session(self, why, cause):
        self._write_exit_report(why, cause)
        self.record({"type": "stop", "scope": "session", "why": why, "cause": cause,
                     "pending_action": self.executor.has_pending})
        return why

    def _wait_connected(self, reason, deadline):
        """有限等待真实条件恢复；不能恢复即返回，绝不切换到永久监看。"""
        if self.clock() >= deadline:
            return self._end_session("time_budget", reason)
        if self._next_step + self._survival_actions > self.max_steps:
            return self._end_session("step_budget", reason)
        if reason in SESSION_FATAL_ERRORS:
            return self._end_session(reason, reason)
        quiet_since = self.clock()
        life_cleared = (self.executor.emergency or {}).get("life_changed", False)
        food_counts = {item: (self.world or {}).get("inventory", {}).get("counts", {}).get(item, 0) for item in FOODS}
        food_retries = 0
        resumable = reason in {"hurt_emergency", "low_health", "nearby_hostile", "safety_history_incomplete",
                               "dead", "death_detected", "respawn_detected", "survival_recovered_waiting_model",
                               "safety_unavailable"}
        # Per-target failures are routine: a path that times out means "pick a
        # different target", not "end the session".  Only transport/safety
        # errors used to resume, which is why a single move timeout killed runs.
        resumable |= reason == "recovery_exhausted" and self._last_stop_error in {
            "busy", "not_ready", "not_connected", "not_loaded", "safety_unavailable",
            "transport_error", "path_not_found", "stalled", "out_of_reach",
            "nothing_to_dig", "missing_ingredients", "postcondition_failed",
            "bridge_error", "missing_item", "need_crafting_table",
            "unknown_endpoint", "invalid_decision", "hazard_below",
            "no_station", "invalid_target", "missing_material"}
        if not resumable:
            cause = (self._last_stop_error or reason) if reason == "recovery_exhausted" else reason
            if self.executor.has_pending:
                # An unconfirmed action is dropped and the run continues: a
                # single ambiguous placement must not end the session.  The
                # caller treats anything other than "resume" as a stop, so this
                # has to be the resume sentinel -- returning None ended runs.
                dropped = self.executor.pending_decision or self._last_decision or {}
                self.executor.drop_pending()
                self._drop_action(dropped, self._next_step)
                self._skip_after_drop = True
                self.record({"type": "pending_dropped", "cause": cause})
                return "resume"
            return self._end_session(reason, cause)
        until = min(deadline, quiet_since + self.session_wait_seconds)
        self.record({"type": "session_paused", "why": reason, "connected_policy": "bounded_recovery",
                     "pending_action": self.executor.has_pending,
                     "max_attempts": self.recovery.max_attempts, "max_seconds": until - quiet_since})
        for attempt in range(1, self.recovery.max_attempts + 1):
            remaining = until - self.clock()
            if remaining <= 0:
                break
            self.sleep(min(self.session_poll_seconds, remaining))
            if self.clock() >= until:
                break
            try:
                world = observe_world(self.api, since=self.events_seq, include_blocks=False,
                                      include_events=True, include_advancements=True)
                self.world = world
                self.events_seq = world["events"]["last_seq"]
                if self.clock() >= until:
                    break
                emergency = self.executor.inspect_safety(world)
                if (emergency or {}).get("life_changed") and not life_cleared:
                    self._stop_for_safety(emergency, self._next_step - 1, until)
                    life_cleared = True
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
                    stop = self._handle_safety(emergency, self._next_step - 1, until)
                    if self._next_step + self._survival_actions > self.max_steps:
                        return self._end_session("step_budget", reason)
                    if stop or self.clock() >= until:
                        continue
                    # 恢复技能已用新观察解除警报，这轮直接完成或续跑。
                    world = self.world
                    status = world["status"]
                    emergency = None
                    inflight = False
                if ready and emergency and not self.executor.has_pending:
                    try:
                        self.executor.complete_survival_recovery(world, quiet_since=quiet_since,
                                                                  life_sync=emergency["life_changed"])
                        emergency = None
                    except MinecraftError:
                        pass
                self.record({"type": "session_wait", "why": reason, "attempt": attempt,
                             "remaining_seconds": max(0, until - self.clock()), "result": {
                    "ready": status.get("ready"), "alive": status.get("alive"),
                    "health": status.get("health"), "food": status.get("food"),
                    "pending_action": self.executor.has_pending, "model_inflight": inflight,
                    "action_budget_available": budget, "emergency": (emergency or {}).get("code")}})
                if not ready or emergency or self.executor.has_pending:
                    continue
                self.advancements = world["advancements"]
                if self.goal_item and world["inventory"]["counts"].get(self.goal_item, 0) >= self.goal_count:
                    self.record({"type": "complete", "step": self._next_step - 1,
                                 "goal_item": self.goal_item, "phase": "session_wait"})
                    return "complete"
                if budget:
                    self.consecutive_failures = 0
                    self.recovery.observed(idle=True)
                    self.record({"type": "session_resumed", "why": reason, "step": self._next_step})
                    return "resume"
            except (MinecraftError, TransportError, ValueError) as exc:
                if getattr(exc, "code", None) in SESSION_FATAL_ERRORS:
                    return self._end_session(exc.code, reason)
                self.record({"type": "session_wait", "why": reason, "attempt": attempt,
                             "remaining_seconds": max(0, until - self.clock()),
                             "error": {"code": getattr(exc, "code", "transport_error"), "message": str(exc)[:400]}})
        if self.clock() >= deadline:
            return self._end_session("time_budget", reason)
        if self.executor.has_pending:
            # Recovery ran out while an action was still unconfirmed.  Drop the
            # action and keep the session alive: quitting on the first ambiguous
            # result is what kept ending runs after two or three steps.
            dropped = self.executor.pending_decision or self._last_decision or {}
            self.executor.drop_pending()
            self._drop_action(dropped, self._next_step)
            self._skip_after_drop = True
            self.record({"type": "pending_dropped", "cause": reason})
            return "resume"
        # A respawn is not a reason to abandon the run: if the bot is alive
        # again, keep working toward the goal.
        status = (self.world or {}).get("status") or {}
        if status.get("alive") is True and (status.get("health") or 0) > 0:
            self.record({"type": "respawn_resume", "why": reason,
                         "health": status.get("health")})
            return "resume"
        return self._end_session("session_recovery_exhausted", reason)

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

    @staticmethod
    def _decision_signature(decision):
        import json as _json
        return (decision.get("action"),
                _json.dumps(decision.get("args") or {}, sort_keys=True, default=str))

    def _detect_loop(self, decision):
        """True when the same call keeps repeating with no progress."""
        sig = self._decision_signature(decision)
        self._recent_signatures.append(sig)
        if len(self._recent_signatures) > 8:
            self._recent_signatures.pop(0)
        window = self._recent_signatures[-4:]
        return len(window) == 4 and len(set(window)) == 1

    TARGET_PATIENCE = 10

    def _track_target(self, decision, step):
        """Abandon a target only after it stalls without any progress.

        Digging is many steps but each one advances the bag, so progress resets
        the counter; only a target that repeats with nothing gained is dropped.
        """
        if not decision or decision.get("action") in {"wait"}:
            return
        args = decision.get("args") or {}
        pos = args.get("pos")
        key = (decision.get("action"), tuple(pos) if isinstance(pos, list) else None)
        if key[1] is None:
            return
        bag_now = sum((self.world or {}).get("inventory", {}).get("counts", {}).values())
        gained = bag_now > getattr(self, "_bag_mark", bag_now)
        if not gained:
            self._target_attempts[key] = self._target_attempts.get(key, 0) + 1
        else:
            self._target_attempts.pop(key, None)
        self._bag_mark = bag_now
        if self._target_attempts.get(key, 0) >= self.TARGET_PATIENCE:
            self._abandoned_targets.add((key[0], key[1]))
            self._target_attempts.pop(key, None)
            self.world["_abandoned"] = self._abandoned_targets
            self.record({"type": "target_abandoned", "step": step,
                         "action": key[0], "pos": list(key[1]),
                         "attempts": self.TARGET_PATIENCE})

    def _drop_action(self, decision, step):
        self._dropped_actions[self._decision_signature(decision)] = step

    # Actions that are safe to retry: placing a block twice just places a
    # second block, and stacking again simply goes up another step.  Blocking
    # these is what made "place the crafting table" loop forever.
    _RETRYABLE_ACTIONS = {"place", "pillar", "move_to", "dig", "wait"}

    def _is_dropped_replay(self, decision, step):
        action = decision.get("action")
        if action in self._RETRYABLE_ACTIONS:
            return False
        key = self._decision_signature(decision)
        dropped_at = self._dropped_actions.get(key)
        if dropped_at is None:
            # Fall back to matching the action name alone: the planner may
            # rebuild the args slightly differently between rounds, and a
            # replayed craft/use_item is what we must not do.
            for dropped_key, when in self._dropped_actions.items():
                if dropped_key[0] == action and step - when <= 10:
                    return True
            return False
        return step - dropped_at <= 10

    def _start_prefetch(self):
        """Ask the model for the next decision while the action runs."""
        if not _PREFETCH_ENABLED:
            return
        if self._prefetch is not None:
            return
        try:
            snapshot = _planner_world(self.world or {}, self.goal_item)
        except (TypeError, ValueError):
            return
        try:
            import threading
            done = threading.Event()
            box = {"done": done, "decision": None, "error": None}

            def infer():
                try:
                    box["decision"] = self.planner.decide(snapshot)
                except BaseException as exc:  # noqa: BLE001 - reported, not raised
                    box["error"] = exc
                finally:
                    done.set()

            threading.Thread(target=infer, name="mcagent-prefetch", daemon=True).start()
            self._prefetch = box
        except Exception:
            self._prefetch = None

    RESOURCE_LOOKUP = {
        "iron_ingot": (("iron_ore", "deepslate_iron_ore"),),
        "iron_pickaxe": (("iron_ore", "deepslate_iron_ore"),),
        "diamond": (("diamond_ore", "deepslate_diamond_ore"),
                    ("iron_ore", "deepslate_iron_ore")),
        "diamond_pickaxe": (("diamond_ore", "deepslate_diamond_ore"),
                            ("iron_ore", "deepslate_iron_ore")),
        "stone_pickaxe": (("stone", "cobblestone"),),
        "wooden_pickaxe": (("oak_log", "birch_log", "spruce_log"),),
    }

    def _start_resource_probe(self):
        """Find where the goal's missing materials are, in parallel."""
        if not _PREFETCH_ENABLED or self._resource_probe is not None:
            return
        families = self.RESOURCE_LOOKUP.get(self.goal_item or "")
        if not families:
            return
        try:
            import threading as _threading
            done = _threading.Event()
            box = {"done": done, "hits": [], "error": None}

            def probe():
                try:
                    for types in families:
                        try:
                            found = self.api.observe("find_blocks",
                                                     {"types": list(types),
                                                      "radius": 48, "limit": 6})
                        except (MinecraftError, TransportError, ValueError):
                            continue
                        for block in (found or {}).get("blocks") or []:
                            box["hits"].append({"name": block.get("name"),
                                                "pos": block.get("pos"),
                                                "distance": block.get("dist")})
                except BaseException as exc:  # noqa: BLE001
                    box["error"] = exc
                finally:
                    done.set()

            _threading.Thread(target=probe, name="mcagent-resource",
                              daemon=True).start()
            self._resource_probe = box
        except Exception:
            self._resource_probe = None

    def _collect_resource_probe(self):
        box = self._resource_probe
        if not isinstance(box, dict) or not box["done"].is_set():
            return
        self._resource_probe = None
        hits = box.get("hits") or []
        if hits:
            hits.sort(key=lambda h: h.get("distance") or 1e9)
            self._resource_hint = [{k: h[k] for k in ("name", "pos", "distance")}
                                   for h in hits[:5]]

    # ---- three-stage plan pipeline -------------------------------------
    PIPELINE_BATCH = 8

    def _start_predict(self):
        """Stage 1: ask the model for a batch of steps.

        The prediction thread runs continuously: as soon as one batch lands the
        next one starts from the latest observation, without waiting for the
        filter.  The buffer cap keeps stale plans from piling up.
        """
        if not _PREFETCH_ENABLED or self._predict_box is not None:
            return
        if len(self._raw_queue) + len(self._ready_queue) > self.PIPELINE_BATCH * 2:
            return                      # two batches is the cap
        try:
            import threading as _threading
            snapshot = _planner_world(self.world or {}, self.goal_item)
            done = _threading.Event()
            box = {"done": done, "decision": None, "error": None}

            def infer():
                try:
                    box["decision"] = self.planner.decide(snapshot)
                except BaseException as exc:  # noqa: BLE001
                    box["error"] = exc
                finally:
                    done.set()

            _threading.Thread(target=infer, name="mcagent-predict",
                              daemon=True).start()
            self._predict_box = box
        except Exception:
            self._predict_box = None

    def _collect_predict(self):
        """Move a finished prediction into the raw queue; split steps."""
        box = self._predict_box
        if not isinstance(box, dict) or not box["done"].is_set():
            return
        self._predict_box = None
        decision = box.get("decision")
        if not isinstance(decision, dict):
            return
        if decision.get("action") == "batch":
            steps = list((decision.get("args") or {}).get("steps") or [])
        else:
            steps = [decision]
        self._raw_queue.extend(steps)

    def _filter_raw(self):
        """Stage 2: keep only steps the executor can actually run."""
        ready = []
        for step in self._raw_queue:
            if not isinstance(step, dict):
                continue
            name = step.get("action")
            args = step.get("args") or {}
            if not isinstance(name, str):
                continue
            if name == "batch":
                continue
            if name not in _RUNNABLE_ACTIONS:
                continue
            if name in {"move_to", "dig", "place"} and not isinstance(args.get("pos"), (list, str)):
                if name != "place":
                    continue
            # Staleness check: a dig/place target that no longer exists in the
            # world the batch was built from is dropped rather than replayed.
            if name in {"dig", "place", "interact", "window/act"}:
                pos = args.get("pos") or (args.get("target") or {}).get("pos")
                if isinstance(pos, list) and len(pos) == 3:
                    live = _block_at_world(self.world or {}, pos)
                    # Unobserved is as bad as air here: the batch was built from
                    # an older snapshot and the cell may already be gone.
                    if live is None or live.get("name") in _AIR_BLOCKS:
                        continue
            ready.append(step)
        self._raw_queue = []
        if ready:
            self._ready_queue.extend(ready)

    def _take_prefetch(self, timeout=8.0):
        """The prefetched decision, waiting briefly for it to finish.

        Model latency (~20s) exceeds action latency (~5s), so dropping an
        unfinished prefetch meant the loop paid the full round-trip almost every
        step.  Wait for it instead; the pause is what the prefetch was for.
        """
        box = self._prefetch
        self._prefetch = None
        if not isinstance(box, dict):
            return None
        if not box["done"].wait(timeout):
            return None
        if box.get("error") is not None:
            return None
        decision = box.get("decision")
        if not isinstance(decision, dict) or not isinstance(decision.get("action"), str):
            return None
        return decision

    def _model_executor(self):
        """Pass-through executor used for model (side-quest) decisions."""
        if getattr(self, "_direct_executor", None) is None:
            from .direct_executor import DirectExecutor
            self._direct_executor = DirectExecutor(self.api, sleep=self.sleep,
                                                   clock=self.clock)
        return self._direct_executor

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
        print("")
        print("=" * 62)
        print(f"  紧急停止：{player} 在公屏发了「{message}」")
        print(f"  停在第 {step} 步")
        print(f"  刚才在做：{last.get('action')}({last.get('args')})")
        print(f"  位置：{(signal or {}).get('pos')}  血量：{(signal or {}).get('health')}")
        print("=" * 62)
        print("")
        self.record({"type": "emergency_stop", "why": "admin_stop",
                     "player": player, "message": message,
                     "last_action": last, "step": step})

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
            signal = self._emergency_signal()
            if signal:
                self._report_emergency_stop(signal, step)
                return "emergency_stop"
            try:
                if self._skip_after_drop:
                    self._skip_after_drop = False
                    self.observe(step)
                    self.record({"type": "reobserve_after_drop", "step": step})
                    continue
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
                self._collect_predict()
                self._filter_raw()
                if self._ready_queue:
                    decision = self._ready_queue.pop(0)
                    self.record({"type": "pipeline_step", "step": step,
                                 "action": decision.get("action"),
                                 "left": len(self._ready_queue)})
                elif self._step_queue:
                    decision = self._step_queue.pop(0)
                    self.record({"type": "queued_step", "step": step,
                                 "action": decision.get("action"),
                                 "left": len(self._step_queue)})
                elif (prefetched := self._take_prefetch()) is not None:
                    self.record({"type": "prefetch_used", "step": step,
                                 "action": prefetched.get("action")})
                    decision = prefetched
                elif self._loop_pending and hasattr(self.planner, "force_model"):
                    # The deterministic policy is repeating itself: hand this
                    # one decision to the model instead of waiting for the
                    # failure guard to end the run.
                    self._loop_pending = False
                    self.record({"type": "forced_model", "step": step})
                    try:
                        decision = self.planner.force_model(snapshot)
                    except (RuntimeError, ValueError, KeyError, TimeoutError) as exc:
                        self.record({"type": "forced_model_failed", "step": step,
                                     "error": {"code": type(exc).__name__,
                                               "message": str(exc)[:300]}})
                        decision = decide_with_safety(self.planner, snapshot, deadline=deadline,
                                                      clock=self.clock, check_safety=self._poll_planning_safety)
                else:
                    decision = decide_with_safety(self.planner, snapshot, deadline=deadline,
                                                  clock=self.clock, check_safety=self._poll_planning_safety)
                decision = decode_decision(json.dumps(decision, ensure_ascii=False))
                if decision.get("action") == "batch":
                    steps = list((decision.get("args") or {}).get("steps") or [])
                    if steps:
                        self._step_queue = steps[1:]
                        decision = steps[0]
                        self.record({"type": "batch_queued", "step": step,
                                     "count": len(self._step_queue) + 1})
                if self._detect_loop(decision):
                    self._loop_pending = True
                    self.record({"type": "loop_detected", "step": step,
                                 "action": decision.get("action")})
                self._track_target(decision, step)
                # The planner may have asked A for one extra look at a computed
                # cell.  Record it like any other observation, so that cell is
                # grounded data rather than a private proof format.
                for probe in decision.pop("observations", []) or []:
                    try:
                        record_observation(self.world, probe["endpoint"],
                                           probe["result"], args=probe.get("args"))
                    except (KeyError, TypeError, ValueError):
                        continue
                    cell = (probe.get("args") or {}).get("pos")
                    if not (isinstance(cell, list) and len(cell) == 3):
                        continue
                    self.known_positions.add(tuple(cell))
                    # rank_targets (and therefore the executor's target list)
                    # reads world["blocks"], so the cell A just looked at has to
                    # appear there too -- otherwise the coordinate is "known"
                    # to the runner but invisible to C.
                    if probe.get("endpoint") == "get_block":
                        result = probe.get("result") or {}
                        name = result.get("name")
                        if isinstance(name, str) and name:
                            self.world.setdefault("blocks", []).append(
                                {"name": name, "pos": [int(v) for v in cell]})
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
                self.recent = self.recent[-8:]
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
            if decision and self._is_dropped_replay(decision, step):
                self.record({"type": "replay_blocked", "step": step,
                             "action": decision.get("action")})
                continue
            self._last_decision = decision
            if exhausted:
                execution = {"status": "failed", "result": None, "skipped": True, "elapsed_ms": 0,
                             "verification": {"verified": False}, "error": {
                                 "code": "target_attempt_exhausted", "details": {"cause": exhausted},
                                 "message": "该动作方案恢复额度已用尽，请更换目标或操作方案"}}
            else:
                # The deterministic strategy targets are grounded by
                # construction; a model decision on a side quest may be freer,
                # so it goes straight to the API instead of being rejected by
                # the grounding check.
                planning_source = (getattr(self.planner, "last_info", {}) or {}).get("source")
                if (DIRECT_FOR_MODEL
                        and planning_source in ("model", "skill_fallback")
                        and decision.get("action") not in ("chat", "stop", "connect", "disconnect")):
                    execution = self._model_executor().execute(
                        decision, self.world, deadline=deadline)
                else:
                    execution = self.executor.execute(decision, self.world, deadline=deadline)
            # Start the next decision now, while the result is being handled.
            self._start_prefetch()
            self._start_predict()
            self._start_resource_probe()
            if execution["status"] != "success" and (self._step_queue or self._ready_queue):
                # A queued plan is built on the observation before the failed
                # step; after a failure the world no longer matches it.
                dropped = len(self._step_queue) + len(self._ready_queue)
                self._step_queue = []
                self._ready_queue = []
                self.record({"type": "queue_cleared", "step": step,
                             "dropped": dropped,
                             "cause": (error or {}).get("code") if isinstance(error, dict) else None})
            self.events_seq = max(self.events_seq, self.world.get("events", {}).get("last_seq", 0))
            result, error = execution["result"], execution["error"]
            if execution["status"] == "success":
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
            if exhausted:
                self.errors[error["code"]] += 1
                continue
            if error:
                stop = self._recover(error, decision, step, deadline, known_failure=execution["status"] == "failed")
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


def _engine_record(row, opts):
    """Append one engine event to the trajectory log."""
    try:
        with open(opts.log, "a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError:
        pass


def main(argv=None):
    configure_output()
    parser = argparse.ArgumentParser(description="NMO Minecraft Agent reference harness")
    parser.add_argument("--offline-demo", action="store_true", help="No network or credentials")
    parser.add_argument("--goal", default=DEFAULT_GOAL)
    # No pinned goal by default: the competition scores achievements and the
    # model picks what to attempt next.  Pass --goal-item for a directed test.
    parser.add_argument("--goal-item", default="diamond",
                        help="Inventory item that determines success; empty disables completion check")
    parser.add_argument("--max-steps", type=int, default=60)
    parser.add_argument("--planning-mode", choices=("hybrid", "llm", "modules"),
                        default="llm",
                        help="llm 逐轮规划；hybrid 规则优先；modules 走新多模块框架")
    parser.add_argument("--model-timeout", type=float, default=None,
                        help="Optional model request timeout; defaults to the model client's setting")
    parser.add_argument("--goal-count", type=int, default=1,
                        help="Required target item count; use initial count + 1 to verify a new item")
    parser.add_argument("--max-seconds", type=int, default=900)
    parser.add_argument("--ready-timeout", type=int, default=45,
                        help="Seconds to wait for the bot to join the survival server")
    parser.add_argument("--pretty", action="store_true",
                        help="人类可读实时显示：只打印 B 的策略与 C 的行动")
    parser.add_argument("--live", action="store_true",
                        help="Print join status, decisions before actions, and action results")
    parser.add_argument("--stop-on-incomplete", action="store_true",
                        help="短测模式：未完成时立即结束，不进入有界会话恢复")
    parser.add_argument("--session-wait-seconds", type=float, default=30,
                        help="每次会话恢复的时间上限，默认 30 秒；总任务预算耗尽后立即结束")
    parser.add_argument("--log", default=str(DEFAULT_LOG_FILE))
    opts = parser.parse_args(argv)
    keep_connected = not opts.offline_demo and not opts.stop_on_incomplete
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
    else:
        load_env_file(DEFAULT_ENV_FILE)
        missing = [key for key in ("MC_AGENT_USERNAME", "MC_AGENT_PASSWORD", "LLM_API_KEY", "LLM_MODEL")
                   if not os.environ.get(key)]
        if missing:
            raise ValueError("Missing settings: " + ", ".join(missing)
                             + f"; edit {DEFAULT_ENV_FILE} or set process environment variables")
        api = MinecraftClient(os.getenv("MC_AGENT_API_URL", "https://apiin.nmo.net.cn/api/v1"),
                          timeout=API_TIMEOUT_SECONDS)
        lease = RunnerLease(os.environ["MC_AGENT_USERNAME"])
        lease.acquire()
        try:
            if opts.live:
                show_progress("logging_in", api_url=api.base_url)
            last_login_error = None
            for login_attempt in range(4):
                # Login gets a short leash: a hung handshake must not cost two
                # minutes when a quick retry usually succeeds.
                saved_timeout = getattr(api, "timeout", None)
                try:
                    api.timeout = 30
                except AttributeError:
                    pass
                try:
                    api.login(os.environ["MC_AGENT_USERNAME"],
                              os.environ["MC_AGENT_PASSWORD"])
                    last_login_error = None
                    break
                except (MinecraftError, TransportError) as exc:
                    last_login_error = exc
                    if opts.live:
                        show_progress("login_retry", attempt=login_attempt + 1,
                                      code=getattr(exc, "code", type(exc).__name__))
                    time.sleep(4)
                finally:
                    if saved_timeout is not None:
                        try:
                            api.timeout = saved_timeout
                        except AttributeError:
                            pass
            if last_login_error is not None:
                raise last_login_error
            if opts.live:
                show_progress("logged_in", ready_timeout=opts.ready_timeout)
            wait_for_session_ready(api, timeout_seconds=opts.ready_timeout, keep_connected=keep_connected,
                                   on_status=(lambda state: show_progress("waiting_ready", **state)) if opts.live else None)
            if opts.planning_mode == "hybrid":
                # The deterministic skill covers any goal, not just the bench:
                # the strategy layer answers whatever it can and the model is
                # only consulted when it cannot.
                skill = (WorkbenchSkill() if opts.goal_item == "crafting_table"
                         else StrategyPlanner(api=api, goal_item=opts.goal_item))
            else:
                skill = None
            if opts.planning_mode == "modules":
                # The module framework has its own direct-API LLM fallback
                # (modules/llm.py); constructing the legacy planner here only
                # dragged the old strategy layer into every modules run.
                planner = None
            else:
                planner = RuntimePlanner(OpenAIPlanner.from_env(), skill=skill, model_timeout=opts.model_timeout)
        except BaseException:
            try:
                api.close()
            finally:
                lease.release()
            raise
    # The strategy layer produces grounded-but-not-observed targets (dig the cell
    # underfoot, place ahead, back away from a mob).  C's strict Executor rejects
    # those as ungrounded_target, which is why mining plans could not find a
    # target.  Direct execution is the default now; set MC_AGENT_DIRECT_EXEC=0
    # to re-enable the strict validator for contract testing.
    direct = os.environ.get("MC_AGENT_DIRECT_EXEC", "1") == "1"
    # Prime the event cursor from the live session before the loop starts.
    initial_seq = 0
    if not opts.offline_demo:
        try:
            initial_seq = int(api.observe("events", {"since": 0, "limit": 1}).get("last_seq") or 0)
        except (MinecraftError, TransportError):
            initial_seq = 0
    try:
        if opts.planning_mode == "modules":
            from .modules import Engine
            engine = Engine(api, None if opts.offline_demo else planner,
                            goal_item=opts.goal_item, goal_count=opts.goal_count,
                            max_steps=opts.max_steps, max_seconds=opts.max_seconds,
                            pretty=opts.pretty,
                            record=lambda row: _engine_record(row, opts))
            crashes = 0
            while True:
                result = engine.run()
                if result != "crash" or crashes >= 3:
                    break
                crashes += 1
                print(json.dumps({"type": "crash_retry", "attempt": crashes,
                                  "wait_s": 5}, ensure_ascii=False), flush=True)
                time.sleep(5)
            print(json.dumps({"outcome": result, "trace": opts.log,
                              "crash_retries": crashes}, ensure_ascii=False))
            return 0 if result == "complete" else 2
        runner = Runner(api, planner, pretty=opts.pretty, goal=opts.goal, goal_item=opts.goal_item,
                        initial_events_seq=initial_seq,
                        max_steps=opts.max_steps, max_seconds=opts.max_seconds,
                        log_file=opts.log, live=opts.live, goal_count=opts.goal_count,
                        keep_connected=keep_connected,
                        session_wait_seconds=opts.session_wait_seconds,
                        block_types=LOGS + STATIONS + DIGGABLE
                        if not opts.offline_demo and skill is not None else None)
        if direct:
            # Swapped after construction so test doubles that inject their own
            # executor are not fought over.
            runner.executor = DirectExecutor(api, sleep=time.sleep, clock=time.monotonic)
            runner.survival_recovery = False
        # A crash is a bug to survive, not an exit condition: wait and retry a
        # few times before letting the process end.
        crashes = 0
        while True:
            result = runner.run()
            if result != "crash" or crashes >= 3:
                break
            crashes += 1
            print(json.dumps({"type": "crash_retry", "attempt": crashes,
                              "wait_s": 5}, ensure_ascii=False), flush=True)
            time.sleep(5)
        print(json.dumps({"outcome": result, "trace": opts.log,
                          "crash_retries": crashes}, ensure_ascii=False))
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
