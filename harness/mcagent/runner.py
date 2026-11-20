"""有界动作与会话恢复循环；所有暂停均有次数、时间和明确结束原因。"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from math import dist, floor
from pathlib import Path
from uuid import uuid4

from .api import (MinecraftClient, MinecraftError, TransportError, OBSERVE,
                  QUERY_POST, valid_position)
from .advancements import COMPLETED_QUERY, completed_from_result
from .curriculum import CurriculumPlanner, PlanBlocked
from .planner import OpenAIPlanner, StrategyPlanner, decode_decision
from .config import DEFAULT_ENV_FILE, load_env_file
from .perception import normalize_inventory, observe_world, parse_time, record_observation
from .exploration import rank_targets
from .executor import ActionManager
from .recovery import (GATHER_FAILURE_LIMIT, RecoveryPolicy, gathering_target, local_route, movement_cell,
                       sanitize, spatial_attempt)
from .state import RunnerLease
from .runtime_planner import PlanningDeadline, decide_before_deadline
from .skills.combat import nearby_hostiles, nearby_threat
from .skills.crafting import LOGS
from .skills.memory import SkillMemory
from .skills.mining import MINED_MATERIALS, drop_item, failed_ore_route, ore_route
from .skills.navigation import (ACCESS_SKILLS, HAZARD_BLOCKS, WATER_BLOCKS, chunk_at, load_access_parents, local_walk,
                                ore_approach_cost, remember_access_step, scout_destinations, survey_cell,
                                terrain_damage, walk_edge)
from .skills.smelting import furnace_is_empty
from .skills.swimming import SwimRoute, in_water, on_dry_ground, water_cell
from .skills.workstations import failed_crafting_table
from .simulation import FakeAPI, StorySimulation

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
DEFAULT_LOG_FILE = Path(__file__).resolve().parents[2] / "test" / "trajectory.jsonl"
DEFAULT_SKILL_MEMORY = Path(__file__).resolve().parents[2] / ".mcagent" / "skills.sqlite3"
# Outcomes that mean the session is over rather than paused.
SESSION_END_OUTCOMES = {"complete", "time_budget", "step_budget", "emergency_stop", "plan_blocked"}
OBSERVE_RADIUS = 48
OBSERVE_BLOCK_LIMIT = 80
# Craft/window requests on the live server routinely take several seconds and
# occasionally tens of seconds; the old 30s client cut them off even though the
# server had already applied the craft, so the run retried finished work.
API_TIMEOUT_SECONDS = 150
LOG_TYPES = {"trace": 1}
TARGET_FAILURES = {"postcondition_failed", "path_not_found", "stalled", "timeout", "wet_route", "out_of_reach",
                   "out_of_range", "no_such_entity", "nothing_to_dig", "undiggable", "dig_unconfirmed",
                   "interrupted",
                   "protected_region"}
REPLANNABLE_ACTION_ERRORS = TARGET_FAILURES | {
    "ungrounded_target", "invalid_target", "missing_tool", "missing_ingredients", "missing_item",
    "need_crafting_table", "station_changed", "need_furnace", "inventory_full", "unsupported_skill", "unsupported_recipe",
    "no_recipe", "no_window", "no_support", "occupied", "place_failed", "blocked_by_self",
    "not_loaded", "not_hungry", "cannot_use", "need_block_target", "bad_args", "invalid_decision",
    "exploration_origin_changed", "local_step_changed", "water_state_changed", "threat_changed", "target_attempt_exhausted",
}
BLOCK_SEARCH_MAX_AGE_SECONDS = 30
UNSAFE_ROUTE_SECONDS = 90
ORE_ATTEMPT_LIMIT = 24
AUTH_ERRORS = {"invalid_token", "unauthorized", "http_401"}
SESSION_FATAL_ERRORS = {"invalid_credentials", "no_profile", "http_403"}
ADVANCEMENT_ID = re.compile(r"[a-z0-9_.-]+:[a-z0-9_./-]+")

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
        authenticate = self.login is not None and (not self.api.token or cause == "login" or cause in AUTH_ERRORS)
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
                if hasattr(self.api, "deadline"):
                    self.api.deadline = None
                self.api.close()
            except (TimeoutError, MinecraftError, TransportError) as exc:
                show_progress("session_close_error", error={"code": getattr(exc, "code", type(exc).__name__)})


def wait_for_session_ready(access, *, deadline, timeout_seconds, on_status=None,
                           read_inventory=False, keep_connected=True, sleep=time.sleep, clock=time.monotonic):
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
            cause = (access_result.get("error") or {}).get("code", cause)
            if cause in {"invalid_credentials", "no_profile", "http_403"}:
                raise MinecraftError(cause, "登录未成功")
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
        if not keep_connected:
            if clock() >= deadline:
                break
            raise MinecraftError("session_startup_exhausted", "Bot 未在短测启动窗口内就绪", {"cause": cause})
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
                 goal_count=1, block_types=None, initial_events_seq=0,
                 keep_connected=False, session_poll_seconds=5, session_wait_seconds=30,
                 session_access=None, goal_advancements=(), access_parents=None):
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
        self.goal_advancements = tuple(dict.fromkeys(goal_advancements))
        if any(not isinstance(item, str) or not ADVANCEMENT_ID.fullmatch(item)
               for item in self.goal_advancements):
            raise ValueError("进度目标必须使用完整 ID")
        if self.goal_advancements and goal == DEFAULT_GOAL:
            goal = "完成服务器进度 " + " → ".join(self.goal_advancements)
        elif goal == DEFAULT_GOAL and goal_item != "crafting_table":
            goal = (f"获得 {goal_count} 个 {goal_item} 并保持存活" if goal_item
                    else "根据当前资源和可执行技能选择计分进度")
        self.goal = goal
        self.goal_item = None if self.goal_advancements else goal_item
        self.max_steps, self.max_seconds = max_steps, max_seconds
        self.sleep, self.log_file = sleep, Path(log_file)
        self.recent, self.known_positions = [], set()
        self._recent_attempts = []
        self._loop_pending = False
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
        self.executor = executor or ActionManager(api, sleep=sleep, clock=clock,
                                                  defend_while_working=isinstance(planner, CurriculumPlanner))
        self.recovery = RecoveryPolicy(max_attempts=recovery_max_attempts,
                                       max_seconds=recovery_max_seconds)
        self.goal_count, self.block_types = goal_count, block_types
        # Starting cursor matters on a fresh session: sequence numbers restart,
        # so 0 would replay a stale death from the previous life.
        self.events_seq = int(initial_events_seq or 0)
        self.run_id = uuid4().hex
        self._running = False
        self.keep_connected, self.session_poll_seconds = keep_connected, session_poll_seconds
        self.session_wait_seconds = session_wait_seconds
        self.session_access = session_access
        self._reported_advancements = set()
        self._next_step = 1
        self._last_stop_error = None
        self._exhausted_targets = {}
        self._failed_skill_routes = {}
        self._failed_crafting_tables = {}
        self._failed_ore_routes = {}
        self._deferred_veins = {}
        self._deferred_logs = {}
        self._empty_furnaces = set()
        self._gather_failures = Counter()
        self._gathering = None
        self._route_visits = Counter()
        self._route_cell = None
        self._cycle_cell = None
        self._last_route_movement = None
        self._blocked_route_edges = {}
        self._surveyed_chunks = {}
        self._survey_cache = {}
        self._scout_anchors = {}
        self._last_dry_pos = {}
        self._dry_retreat = {}
        self._leaving_water = set()
        self._swim_routes = {}
        self._wet_ores = {}
        self._scout_failures = {}
        self._damaging_cells = {}
        self._access_parents = deepcopy(access_parents) if access_parents else {}

    def record(self, row):
        if row.get("type") == "stop":
            terminal = SESSION_END_OUTCOMES | {"interrupted"}
            row = {"scope": "actions" if self.keep_connected and row.get("why") not in terminal else "session", **row}
        row = sanitize({"at": datetime.now(timezone.utc).isoformat(), "run_id": self.run_id, **row},
                       (getattr(self.api, "token", None), getattr(self.planner, "api_key", None),
                        os.environ.get("MC_AGENT_PASSWORD"), os.environ.get("LLM_API_KEY")))
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        if self.live:
            show_progress(row["type"], **{key: row[key] for key in
                          ("step", "why", "scope", "cause", "attempt", "remaining_seconds", "max_attempts",
                           "max_seconds", "goal_item", "goal_advancement", "goal_advancements",
                           "result", "error", "planning", "recovery") if key in row})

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
        """保留仍有效的搜索、单格探测和放置证据。"""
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
        world = observe_world(self.api, since=self.events_seq,
                              # The very first observation pays for every query
                              # at once; keep it small so the run starts moving,
                              # then widen once the loop is warm.
                              radius=32 if step <= 1 else OBSERVE_RADIUS,
                              limit=60 if step <= 1 else OBSERVE_BLOCK_LIMIT,
                              block_types=self.block_types,
                              include_events=self._running or step % 3 == 1,
                              include_advancements=bool(self.goal_advancements) or step % 5 == 1)
        if self.live:
            show_progress("observe_done", step=step,
                          seconds=round(self.clock() - _t_obs, 1))
        status = world["status"]
        if self._accept_world(world, step):
            previous = None
        if status.get("ready") is not True:
            raise MinecraftError("not_ready", "bot is not in the survival server")
        if status.get("alive") is not True:
            raise MinecraftError("dead", "Waiting for the server to respawn the bot")
        self._update_advancements(world)
        world["advancements"] = self.advancements[-60:]
        self._carry_block_searches(previous, world)
        # A single find_blocks query shares one limit across every type, so
        # common stone crowds rare wood out of the window entirely -- the
        # strategy then never sees the trees standing 30 blocks away.  Ask for
        # the sparse families separately.
        threat = nearby_threat(world, nearby_hostiles(world)) if isinstance(self.planner, CurriculumPlanner) else None
        damage = terrain_damage(world)
        self._top_up_sparse_blocks(world, combat=threat is not None or damage is not None)
        gathering = self._observe_gathering(world, step)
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
            "recent": self.recent[-20:], "known_positions": [list(p) for p in sorted(self.known_positions)[-30:]],
        }
        pending = next((goal for goal in self.goal_advancements if goal not in self.advancements), None)
        if pending:
            snapshot["goal_advancement"] = pending
        if gathering:
            snapshot["gathering"] = gathering
        dimension = status.get("dimension")
        now = self.clock()
        self._observe_navigation(status, step)
        if self._cycle_cell is not None and self._cycle_cell == self._route_cell:
            snapshot["navigation_cycle"] = True
        self._blocked_route_edges = {key: expiry for key, expiry in self._blocked_route_edges.items() if now < expiry}
        route_edges = [(start, end) for dim, start, end in self._blocked_route_edges if dim == dimension]
        if route_edges:
            snapshot["blocked_route_edges"] = sorted(route_edges)
        self._deferred_veins = {key: expiry for key, expiry in self._deferred_veins.items() if now < expiry}
        deferred_veins = {}
        for dim, item, ore in self._deferred_veins:
            if dim == dimension:
                deferred_veins.setdefault(item, []).append(ore)
        if deferred_veins:
            snapshot["deferred_veins"] = deferred_veins
        self._deferred_logs = {key: expiry for key, expiry in self._deferred_logs.items() if now < expiry}
        if logs := [pos for dim, pos in self._deferred_logs if dim == dimension]:
            snapshot["deferred_logs"] = sorted(logs)
        self._refresh_empty_furnaces(world)
        if empty := sorted(pos for dim, pos in self._empty_furnaces if dim == dimension):
            snapshot["empty_furnaces"] = empty
        targets = [target for (dim, target), count in self._gather_failures.items()
                   if dim == dimension and count >= GATHER_FAILURE_LIMIT]
        if targets:
            snapshot["deferred_targets"] = sorted(targets)
        if in_water(status):
            self._leaving_water.add(dimension)
            if self.recent:
                self._remember_wet_route(self.recent[-1], dimension, self.recent[-1].get("route_origin"))
        elif on_dry_ground(status) or status.get("in_vehicle"):
            self._leaving_water.discard(dimension)
            self._swim_routes.pop(dimension, None)
        if dimension in self._leaving_water:
            snapshot["leaving_water"] = True
            swim = self._swim_routes.setdefault(dimension, SwimRoute())
            if swim.observe(status.get("pos"), self.recent):
                self.record({"type": "swim_cycle", "step": step, "position": status["pos"]})
            snapshot["swim_route"] = swim.snapshot()
        if wet_ores := self._wet_ores.get(dimension):
            snapshot["wet_ores"] = {item: sorted(points) for item, points in wet_ores.items()}
        self._scout_failures = {key: expiry for key, expiry in self._scout_failures.items() if now < expiry}
        edges = [(start, end) for dim, start, end in self._scout_failures if dim == dimension]
        if edges:
            snapshot["blocked_scout_edges"] = sorted(edges)
        if valid_position(status.get("pos")):
            cell = tuple(map(floor, status["pos"]))
            if damage and on_dry_ground(status):
                self._damaging_cells[(dimension, cell)] = now + UNSAFE_ROUTE_SECONDS
            self._damaging_cells = {key: expiry for key, expiry in self._damaging_cells.items() if now < expiry}
            harmful = {point for dim, point in self._damaging_cells if dim == dimension}
            if harmful:
                snapshot["damaging_cells"] = sorted(harmful)
            visited = self._surveyed_chunks.setdefault(dimension, set())
            if not in_water(status) and status.get("on_ground") is not False and cell not in harmful:
                visited.add(chunk_at(status["pos"]))
            snapshot["surveyed_chunks"] = sorted(visited)
            self._survey_cache = {key: expiry for key, expiry in self._survey_cache.items() if now < expiry}
            here = survey_cell(status["pos"])
            scans = [(types, radius) for dim, origin, types, radius in self._survey_cache
                     if dim == dimension and origin == here]
            if scans:
                snapshot["surveys"] = sorted(scans)
            if dimension in self._leaving_water and dimension in self._last_dry_pos:
                snapshot["last_dry_pos"] = self._last_dry_pos[dimension]
            elif on_dry_ground(status) and cell not in harmful:
                self._scout_anchors[(dimension, chunk_at(cell))] = cell
                neighbor_chunks = [chunk_at((cx, 0, cz)) for cx, cz in scout_destinations(cell)]
                anchors = [self._scout_anchors[dimension, chunk] for chunk in neighbor_chunks
                           if (dimension, chunk) in self._scout_anchors]
                if anchors:
                    snapshot["scout_anchors"] = anchors
                previous_dry = self._last_dry_pos.get(dimension)
                if previous_dry and self._route_origin({**status, "pos": previous_dry}) != self._route_cell:
                    self._dry_retreat[dimension] = previous_dry
                self._last_dry_pos[dimension] = status["pos"]
                if anchor := self._dry_retreat.get(dimension):
                    self.world["dry_retreat"] = snapshot["dry_retreat"] = anchor
            parents = self._access_parents.get((status.get("username"), dimension), {})
            if cell in parents:
                snapshot["access_parent"] = list(parents[cell])
                reserved = []
                while cell in parents:
                    cell = parents[cell]
                    reserved.append((cell[0], cell[1] - 1, cell[2]))
                snapshot["reserved_supports"] = reserved
        exhausted = [attempt[1:] for attempt in self._exhausted_targets if attempt[0] == dimension]
        local_failures = self._failed_skill_routes.get(self._route_origin(status), ())
        if local_failures:
            snapshot["navigation_failures"] = len({target for _, target, _ in local_failures})
            exhausted.extend(local_failures)
        if exhausted:
            snapshot["exhausted_targets"] = exhausted
        if tables := self._failed_crafting_tables.get(dimension):
            snapshot["failed_workstations"] = sorted(tables)
        if veins := self._failed_ore_routes.get(dimension):
            snapshot["failed_ore_routes"] = {item: sorted(ores) for item, ores in veins.items()}
        return snapshot

    def _update_advancements(self, world):
        result = next((entry["result"] for entry in reversed(world["observations"].values())
                       if entry["endpoint"] == "advancements"), None)
        completed = completed_from_result(result)
        if completed is not None:
            self.advancements = completed

    def _goal_complete(self, step, deadline, *, refresh=False):
        if self.goal_advancements:
            if self.clock() >= deadline:
                return False
            if refresh:
                try:
                    result = self.api.observe("advancements", COMPLETED_QUERY)
                    completed = completed_from_result(result)
                except (TimeoutError, MinecraftError, TransportError) as exc:
                    self.record({"type": "advancement_check_error", "step": step,
                                 "error": {"code": getattr(exc, "code", "transport_error")}})
                    return False
                if completed is None or self.clock() >= deadline:
                    return False
                self.advancements = completed
            for goal in self.goal_advancements:
                if goal in self.advancements and goal not in self._reported_advancements:
                    self._reported_advancements.add(goal)
                    self.record({"type": "advancement_complete", "step": step, "goal_advancement": goal})
            if not all(goal in self.advancements for goal in self.goal_advancements):
                return False
            target = {"goal_advancements": self.goal_advancements}
        else:
            if not self.goal_item or self.world["inventory"]["counts"].get(self.goal_item, 0) < self.goal_count:
                return False
            target = {"goal_item": self.goal_item}
        self.record({"type": "complete", "step": step, **target})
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

    def _top_up_sparse_blocks(self, world, *, combat=False):
        if not self.block_types:
            return
        visible = {block.get("name") for block in world.get("blocks") or []}
        queries = [{"types": list(types), "radius": OBSERVE_RADIUS, "limit": 8}
                   for types in self.SPARSE_FAMILIES.values() if not combat and visible.isdisjoint(types)]
        queries.append({"types": list(WATER_BLOCKS), "radius": 12, "limit": 32})
        queries.append({"types": list(HAZARD_BLOCKS), "radius": 8, "limit": 16})

        def find(args):
            try:
                return self.api.observe("find_blocks", args), datetime.now(timezone.utc)
            except (MinecraftError, TransportError, ValueError):
                return None, None

        with ThreadPoolExecutor(max_workers=len(queries)) as workers:
            for args, (result, observed_at) in zip(queries, workers.map(find, queries)):
                if isinstance(result, dict):
                    record_observation(world, "find_blocks", result, args=args, observed_at=observed_at)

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
        attempt = spatial_attempt(decision)
        return (self.world["status"].get("dimension"), *attempt) if attempt else None

    @staticmethod
    def _route_origin(status):
        pos = status.get("pos")
        return (status.get("dimension"), tuple(map(floor, pos))) if valid_position(pos) else None

    def _remember_action_failure(self, decision, error, status):
        if error.get("details", {}).get("cause") == "hurt":
            return
        dimension = status.get("dimension")
        if error["code"] == "wet_route":
            self._remember_wet_route(decision, dimension, status.get("pos"))
        elif error["code"] in TARGET_FAILURES:
            self._remember_scout_failure(decision, dimension, status.get("pos"))
        if error["code"] in TARGET_FAILURES and (target := gathering_target(decision)):
            self._gather_failures[(dimension, target)] += 1
        if (local_route(decision) and not decision["args"].get("scout")
                and error["code"] in TARGET_FAILURES and (origin := self._route_origin(status))):
            self._failed_skill_routes.setdefault(origin, set()).add(spatial_attempt(decision))
        if table := failed_crafting_table(decision, error):
            self._failed_crafting_tables.setdefault(dimension, set()).add(table)
        if failed := failed_ore_route(decision, error):
            item, pos = failed
            veins = self._failed_ore_routes.setdefault(dimension, {})
            veins.setdefault(item, set()).add(pos)

    def _remember_scout_failure(self, decision, dimension, origin):
        args = decision.get("args", {})
        target = args.get("pos", (args.get("x"), 0, args.get("z")))
        if args.get("scout") and valid_position(origin) and valid_position(target):
            self._scout_failures[(dimension, chunk_at(origin), chunk_at(target))] = self.clock() + UNSAFE_ROUTE_SECONDS

    def _remember_wet_route(self, decision, dimension, origin=None):
        if wet_ore := ore_route(decision):
            item, target = wet_ore
            self._wet_ores.setdefault(dimension, {}).setdefault(item, set()).add(target)
        self._remember_scout_failure(decision, dimension, origin)
        if (target := gathering_target(decision)) and target[0] == "entity":
            self._gather_failures[(dimension, target)] = GATHER_FAILURE_LIMIT
        if target and target[0] == "block" and decision.get("action") == "dig":
            item = decision.get("reason", "").partition(" ")[2]
            if item in MINED_MATERIALS:
                self._wet_ores.setdefault(dimension, {}).setdefault(item, set()).add(target[1])

    def _observe_navigation(self, status, step):
        cell = self._route_origin(status)
        if cell is None or cell == self._route_cell:
            return
        previous = self._route_cell
        self._route_cell = cell
        self._route_visits[cell] += 1
        if self._cycle_cell != cell:
            self._cycle_cell = None
        if previous is None or previous[0] != cell[0] or self._route_visits[cell] < 3 or not self.recent:
            return
        decision = self.recent[-1]
        skill = decision.get("reason", "").partition(" ")[0]
        if decision.get("action") not in {"move_to", "control"} or skill in {"backtrack", "evade", "leave_water", "leave_hazard"}:
            return
        self._cycle_cell = cell
        if target := gathering_target(decision):
            self._gather_failures[(cell[0], target)] = GATHER_FAILURE_LIMIT
        if decision["args"].get("scout"):
            self._remember_scout_failure(decision, previous[0], previous[1])
        elif local_route(decision):
            self._failed_skill_routes.setdefault(previous, set()).add(spatial_attempt(decision))
            self._blocked_route_edges[(previous[0], previous[1], cell[1])] = self.clock() + UNSAFE_ROUTE_SECONDS
        self.record({"type": "navigation_cycle", "step": step, "position": cell[1], "skill": skill,
                     "target": gathering_target(decision)})

    def _record_route_movement(self, decision, execution, step):
        if decision["action"] not in {"move_to", "control"}:
            return
        proof = execution.get("verification") or {}
        start, end = proof.get("start_pos"), proof.get("actual_pos")
        if not proof.get("verified") or not valid_position(start) or not valid_position(end):
            return
        source, target = tuple(map(floor, start)), tuple(map(floor, end))
        if source == target:
            return
        dimension = self.world["status"].get("dimension")
        self._cycle_cell = None
        if decision["reason"].partition(" ")[0] in {"evade", "leave_water", "leave_hazard"}:
            self._last_route_movement = None
            return
        intended = movement_cell(decision)
        previous = self._last_route_movement
        self._last_route_movement = (dimension, source, target, intended)
        if previous and previous[:3] == (dimension, target, source):
            for landing in {source, previous[3]} - {None}:
                self._blocked_route_edges[(dimension, target, landing)] = self.clock() + UNSAFE_ROUTE_SECONDS
            # Observe will move its cursor to the returned cell on the next pass.
            self._cycle_cell = (dimension, target)
            self.record({"type": "route_reversal", "step": step, "position": target, "blocked_landing": source})

    def _refresh_empty_furnaces(self, world):
        if not self._empty_furnaces:
            return
        dimension = world["status"].get("dimension")
        for block in world["blocks"]:
            if not valid_position(block.get("pos"), block=True):
                continue
            key = (dimension, tuple(block["pos"]))
            lit = (block.get("properties") or {}).get("lit")
            if key in self._empty_furnaces and (block.get("name") != "furnace" or lit in (True, "true")):
                self._empty_furnaces.discard(key)

    def _remember_furnace_window(self, decision, execution):
        if decision["action"] not in {"window/view", "window/act"}:
            return
        pos = decision["args"].get("target", {}).get("pos")
        if not valid_position(pos, block=True):
            return
        window = execution.get("result") or {}
        if decision["action"] == "window/act":
            window = window.get("window")
        key = (self.world["status"].get("dimension"), tuple(pos))
        if furnace_is_empty(window):
            self._empty_furnaces.add(key)
        else:
            self._empty_furnaces.discard(key)

    def _recover(self, error, decision, step, deadline, *, known_failure=False, retry_until_deadline=False):
        now = self.clock()
        plan = self.recovery.handle(error, decision=decision, now=now, remaining_seconds=deadline - now,
                                    retry_until_deadline=retry_until_deadline)
        if known_failure and plan["reason"] == "recovery_exhausted" and now < deadline:
            code = error["code"]
            target = self._target_attempt(decision) if code in TARGET_FAILURES else None
            if target is not None:
                if not local_route(decision):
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
        if deadline is None:
            deadline = self.clock() + self.max_seconds
        if hasattr(self.api, "deadline"):
            self.api.deadline = deadline
        self._running = True
        try:
            # 每次续跑都从下一步开始，沿用同一个总任务截止时间。
            while True:
                result = self._run(deadline=deadline)
                if result in SESSION_END_OUTCOMES or not self.keep_connected:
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

    def _accept_world(self, world, step):
        self.world = world
        self.events_seq = world["events"]["last_seq"]
        life_event = next((event["type"] for event in reversed(world["events"]["events"])
                           if event.get("type") in {"death", "respawn"}), None)
        if life_event:
            self._reset_session()
            self.record({"type": "life_changed", "step": step, "event": life_event})
        return life_event

    def _reset_session(self):
        self.executor.reset_session()
        if isinstance(self.planner, CurriculumPlanner):
            self.planner.reset_recovery()
        self.known_positions.clear()
        self.recent.clear()
        self._recent_attempts.clear()
        self._loop_pending = False
        self._exhausted_targets.clear()
        self._failed_skill_routes.clear()
        self._failed_crafting_tables.clear()
        self._failed_ore_routes.clear()
        self._deferred_veins.clear()
        self._deferred_logs.clear()
        self._empty_furnaces.clear()
        self._gather_failures.clear()
        self._gathering = None
        self._route_visits.clear()
        self._route_cell = self._cycle_cell = None
        self._last_route_movement = None
        self._blocked_route_edges.clear()
        self._surveyed_chunks.clear()
        self._survey_cache.clear()
        self._scout_anchors.clear()
        self._scout_failures.clear()
        self._damaging_cells.clear()
        self._last_dry_pos.clear()
        self._dry_retreat.clear()
        self._leaving_water.clear()
        self._swim_routes.clear()
        self._access_parents.clear()
        self.consecutive_failures = 0

    def _wait_connected(self, reason, deadline):
        if self.clock() >= deadline:
            return self._end_session("time_budget", reason)
        if self._next_step > self.max_steps:
            return self._end_session("step_budget", reason)
        cause = (self._last_stop_error or reason) if reason == "recovery_exhausted" else reason
        if not (self.executor.has_pending or cause in {"dead", "busy", "not_ready", "not_connected",
                "not_loaded", "transport_error", "death_loop_cooldown"} or
                (self.session_access is not None and cause in AUTH_ERRORS | {"wrong_server"})):
            return self._end_session(reason, cause)
        if cause == "dead":
            self._reset_session()
        until = min(deadline, self.clock() + self.session_wait_seconds)
        self.record({"type": "session_paused", "why": reason, "pending_action": self.executor.has_pending})
        cancel_sent = False
        for attempt in range(1, self.recovery.max_attempts + 1):
            remaining = until - self.clock()
            if remaining <= 0:
                break
            self.sleep(min(self.session_poll_seconds, remaining))
            if self.clock() >= until:
                break
            try:
                if self.session_access is not None:
                    access_result = self.session_access.recover(cause, self.clock)
                    if access_result is not None:
                        self.record({"type": "session_access", **access_result})
                world = observe_world(self.api, since=self.events_seq, include_blocks=False,
                                      include_events=True, include_advancements=True)
                self._accept_world(world, self._next_step - 1)
                status = world["status"]
                ready = status.get("ready") is True and status.get("alive") is True
                if not ready:
                    cause = "dead" if status.get("alive") is False else "wrong_server"
                if ready and self.executor.has_pending:
                    decision = self.executor.pending_decision
                    cancel = bool(status.get("busy")) and not cancel_sent
                    cancel_sent |= cancel
                    execution = self.executor.reconcile(world, deadline=until, cancel_busy=cancel)
                    self.record({"type": "reconciliation", "step": self._next_step - 1,
                                 "decision": decision, "result": execution["result"],
                                 "error": execution["error"], "execution": execution})
                    if execution["status"] == "success":
                        self.recovery.resolved(decision)
                        self._record_effect(decision, execution, self._next_step - 1)
                    elif execution["status"] == "failed":
                        self._remember_action_failure(decision, execution["error"], world["status"])
                    status = world["status"]
                self.record({"type": "session_wait", "why": reason, "attempt": attempt,
                             "remaining_seconds": max(0, until - self.clock()), "result": {
                    "ready": status.get("ready"), "alive": status.get("alive"), "busy": status.get("busy"),
                    "pending_action": self.executor.has_pending}})
                if (status.get("ready") is True and status.get("alive") is True and not status.get("busy")
                        and not self.executor.has_pending and self.clock() < deadline):
                    self._update_advancements(world)
                    if self._goal_complete(self._next_step - 1, deadline):
                        return "complete"
                    self.consecutive_failures = 0
                    self.recovery.observed(idle=True)
                    self.record({"type": "session_resumed", "why": reason, "step": self._next_step})
                    return "resume"
            except (MinecraftError, TransportError, ValueError) as exc:
                cause = getattr(exc, "code", "transport_error")
                if cause in SESSION_FATAL_ERRORS:
                    return self._end_session(cause, reason)
                self.record({"type": "session_wait", "why": reason, "attempt": attempt,
                             "error": {"code": cause, "message": str(exc)[:400]}})
        return self._end_session("time_budget" if self.clock() >= deadline else "session_recovery_exhausted", reason)

    def _choose_action(self, snapshot, step, deadline):
        if hasattr(self.planner, "set_deadline"):
            self.planner.set_deadline(deadline)
        decide = None
        if self._loop_pending:
            self._loop_pending = False
            decide = getattr(self.planner, "force_model", None)
        previous_calls = getattr(self.planner, "model_calls", None)
        try:
            raw = decide_before_deadline(decide or self.planner.decide, snapshot, deadline=deadline, clock=self.clock)
        finally:
            if decide is not None:
                attempted = {"type": "forced_model", "step": step}
                if previous_calls is not None:
                    attempted["model_called"] = self.planner.model_calls > previous_calls
                self.record(attempted)
        decision = decode_decision(json.dumps(raw, ensure_ascii=False))
        self._record_strategy_probes(decision.pop("observations", []), snapshot)
        return decision

    @staticmethod
    def _gathering_drops(world, gathering):
        drops = [entity for entity in rank_targets(world, ["item"], limit=40)
                 if entity["kind"] == "entity" and drop_item(entity) == gathering["item"]]
        if gathering["id"] is not None:
            return next((drop for drop in drops if drop["id"] == gathering["id"]), None)
        x, y, z = gathering["pos"]
        return min((drop for drop in drops if drop["id"] not in gathering["existing"]
                    and y - 16 <= drop["pos"][1] <= y + 2
                    and dist((x + 0.5, z + 0.5), (drop["pos"][0], drop["pos"][2])) <= 5),
                   key=lambda drop: dist(drop["pos"], (x + 0.5, y, z + 0.5)), default=None)

    def _observe_gathering(self, world, step):
        gathering = self._gathering
        if not gathering:
            return None
        if gathering["dimension"] != world["status"].get("dimension"):
            self._gathering = None
            return None
        if gathering["attempts"] >= ORE_ATTEMPT_LIMIT:
            phase = gathering["phase"]
            if phase in {"ore", "log"}:
                key = (gathering["dimension"], gathering["item"], gathering["pos"])
                if phase == "ore":
                    self._deferred_veins[key] = self.clock() + UNSAFE_ROUTE_SECONDS
                else:
                    self._deferred_logs[(key[0], key[2])] = self.clock() + BLOCK_SEARCH_MAX_AGE_SECONDS
                self.record({"type": "defer_vein" if phase == "ore" else "defer_log",
                             "step": step, "item": key[1], "position": key[2],
                             "attempts_without_progress": gathering["attempts"]})
            self._gathering = None
            return None
        if self.clock() >= gathering["expires"]:
            self._gathering = None
            return None
        if gathering["phase"] in {"ore", "log"}:
            return {key: gathering[key] for key in ("phase", "item", "pos", "route", "stance") if gathering.get(key)}
        if world["inventory"]["counts"].get(gathering["item"], 0) > gathering["before"]:
            self._gathering = None
            return None
        drop = self._gathering_drops(world, gathering)
        if drop is None:
            args = {"radius": 24, "types": ["item"]}
            try:
                result = self.api.observe("get_entities", args)
                record_observation(world, "get_entities", result, args=args)
                drop = self._gathering_drops(world, gathering)
            except (MinecraftError, TransportError, ValueError):
                pass
        if drop is None:
            gathering["missing"] += 1
            if gathering["missing"] > 2:
                self._gathering = None
                return None
            return {"phase": "drop", "item": gathering["item"], "missing": True}
        gathering.update(id=drop["id"], missing=0)
        return {"phase": "drop", "item": gathering["item"], "id": drop["id"], "drop_pos": drop["pos"],
                "direct_failed": gathering.get("failed_cell") == tuple(map(floor, drop["pos"]))}

    def _remember_gathering(self, decision, execution, snapshot):
        if not isinstance(self.planner, CurriculumPlanner):
            return
        skill, _, item = decision["reason"].partition(" ")
        info = self.planner.last_info
        phase = "log" if "log" in info else "ore"
        pos = info.get(phase)
        proof = execution.get("verification") or {}
        dimension = self.world["status"].get("dimension")
        gathering = self._gathering
        if skill == "collect" and execution["status"] == "success":
            self._gathering = None
        elif skill == "collect" and proof.get("block_verified") and execution["status"] == "failed":
            item = proof.get("expected_item")
            origin = decision["args"].get("pos")
            if (item in MINED_MATERIALS or item in LOGS) and valid_position(origin, block=True):
                old = {entity["id"] for entity in snapshot["world"]["entities"] if drop_item(entity) == item}
                self._gathering = {"phase": "drop", "item": item, "pos": origin, "dimension": dimension,
                                   "before": proof["before"].get(item, 0), "existing": old, "id": None,
                                   "attempts": 0, "missing": 0, "expires": self.clock() + 90}
        elif gathering and gathering["phase"] == "drop" and skill in {"pick_up", "open_item_access", "track_drop"}:
            gathering["attempts"] += 1
            observed = snapshot.get("gathering") or {}
            error = execution.get("error") or {}
            if (skill == "pick_up" and decision["args"].get("entity_id") == gathering["id"]
                    and observed.get("drop_pos") and execution["status"] == "failed"
                    and error.get("details", {}).get("cause") != "hurt"):
                gathering["failed_cell"] = tuple(map(floor, observed["drop_pos"]))
        elif pos is not None and execution["status"] != "unknown":
            if phase == "log" and gathering and gathering["phase"] == "log" and gathering["pos"] != pos:
                self._deferred_logs[(dimension, gathering["pos"])] = self.clock() + BLOCK_SEARCH_MAX_AGE_SECONDS
            if not gathering or gathering["phase"] != phase or gathering["pos"] != pos:
                start = snapshot["world"]["status"].get("pos")
                gathering = self._gathering = {"phase": phase, "item": item, "pos": pos, "dimension": dimension,
                                               "attempts": 0, "expires": self.clock() + UNSAFE_ROUTE_SECONDS}
                if valid_position(start):
                    gathering["best_distance"] = dist(start, pos)
                    if phase == "ore":
                        gathering["approach_best"] = ore_approach_cost(start, pos)
            if (execution.get("error") or {}).get("details", {}).get("cause") != "hurt":
                gathering["attempts"] += 1
            if execution["status"] == "success":
                gathering["route"] = info.get(phase + "_route", ())
                gathering["stance"] = info.get("log_stance")
            elif (execution.get("error") or {}).get("details", {}).get("cause") != "hurt":
                gathering.update(route=(), stance=None)

    def _record_effect(self, decision, execution, step):
        skill = decision["reason"].partition(" ")[0]
        proof = execution.get("verification") or {}
        if proof.get("verified"):
            self._record_route_movement(decision, execution, step)
            self._remember_furnace_window(decision, execution)
        if skill in {"survey", "seek_food"} and decision["action"] == "find_blocks" and isinstance(
                (execution.get("result") or {}).get("blocks"), list):
            status = self.world["status"]
            if valid_position(status.get("pos")):
                args = decision["args"]
                key = (status.get("dimension"), survey_cell(status["pos"]), tuple(args["types"]), args["radius"])
                self._survey_cache[key] = self.clock() + BLOCK_SEARCH_MAX_AGE_SECONDS
        if skill in {"seek_ore", "open_ore_access", "approach_resource", "approach_log"} and self._gathering:
            self._record_gathering_progress(skill, proof)
        if proof.get("verified") and proof.get("kind") in {"inventory_gain", "dig", "window_ops"}:
            if target := gathering_target(decision):
                self._gather_failures.pop((self.world["status"].get("dimension"), target), None)
            self._route_visits.clear()
            self._route_cell = self._cycle_cell = None
            self._last_route_movement = None
        if skill in ACCESS_SKILLS or skill == "backtrack":
            progressed = proof.get("verified") and proof.get("kind") in {"block_cleared", "block_placed"}
            edge = walk_edge(decision, execution, self.world["status"])
            if edge:
                key, source, target = edge
                parents = self._access_parents.setdefault(key, {})
                if skill in ACCESS_SKILLS:
                    progressed = remember_access_step(parents, source, target) or progressed
                elif skill == "backtrack" and parents.get(source) == target:
                    down = {"action": "move_to", "args": local_walk(source)}
                    route = self._failed_skill_routes.setdefault((key[1], target), set())
                    route.update((spatial_attempt(down), ("control", source, None)))
            if progressed and skill == "open_item_access":
                self._route_visits.clear()
                self._cycle_cell = None
                if self._gathering:
                    self._gathering.update(attempts=0, expires=self.clock() + 90)
        learn = getattr(self.planner, "record_effect", None)
        if learn is not None:
            try:
                learn(decision, execution)
            except (OSError, sqlite3.Error) as exc:
                self.record({"type": "skill_memory_error", "step": step, "error": {"message": str(exc)}})

    def _record_gathering_progress(self, skill, proof):
        gathering = self._gathering
        end = proof.get("actual_pos")
        if gathering["phase"] not in {"ore", "log"} or not proof.get("verified") or not valid_position(end):
            return
        target = gathering["pos"]
        if skill == "seek_ore":
            key, cost, threshold = "approach_best", ore_approach_cost(end, target), 0.25
        else:
            key, cost, threshold = "best_distance", dist(end, target), 0.5
        if cost < gathering.get(key, float("inf")) - threshold:
            gathering.update({key: cost, "attempts": 0, "expires": self.clock() + UNSAFE_ROUTE_SECONDS})

    def _record_strategy_probes(self, probes, snapshot):
        skill = getattr(self.planner, "skill", None)
        source = (getattr(self.planner, "last_info", {}) or {}).get("source")
        if not (isinstance(self.planner, StrategyPlanner)
                or (isinstance(skill, StrategyPlanner) and source == "skill")):
            return
        dimension = snapshot["world"]["status"].get("dimension")
        for probe in probes:
            if probe.get("endpoint") != "get_block" or probe.get("dimension") != dimension:
                continue
            args, result = probe.get("args", {}), probe.get("result", {})
            pos = args.get("pos")
            if valid_position(pos, block=True) and result.get("pos") == pos and probe.get("observed_at"):
                record_observation(self.world, "get_block", result, args=args, observed_at=probe["observed_at"])
                self.known_positions.add(tuple(pos))

    def _track_progress(self, decision, snapshot, step):
        name = decision["action"]
        if name in OBSERVE | QUERY_POST or name == "wait":
            self._recent_attempts.clear()
            return
        world = snapshot["world"]
        state = (world["status"].get("pos"), world["inventory"]["counts"], snapshot.get("goal_advancement"))
        self._recent_attempts.append((name, decision["args"], state))
        self._recent_attempts = self._recent_attempts[-6:]
        recent = self._recent_attempts
        if recent[-4:] == recent[-1:] * 4 or recent == recent[-2:] * 3:
            self._loop_pending = True
            recent.clear()
            self.record({"type": "loop_detected", "step": step, "action": name})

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
        row = {"why": "admin_stop", "step": step, "player": player, "message": message, "last_action": last}
        show_progress("emergency_stop", **row)
        self.record({"type": "emergency_stop", **row})

    def _run(self, *, deadline):
        for step in range(self._next_step, self.max_steps + 1):
            self._next_step = step + 1
            if self.clock() >= deadline:
                self.record({"type": "stop", "why": "time_budget", "step": step})
                return "time_budget"
            if self.consecutive_failures >= self.max_failures:
                self.record({"type": "stop", "why": "failure_guard", "step": step})
                return "failure_guard"
            signal = self._emergency_signal() if getattr(self.api, "supports_stop_signal", False) else None
            if signal:
                self._report_emergency_stop(signal, step)
                return "emergency_stop"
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
                self._remember_gathering(decision, execution, snapshot)
                self.events_seq = max(self.events_seq, self.world.get("events", {}).get("last_seq", 0))
                self.record({"type": "reconciliation", "step": step, "observation": snapshot,
                             "decision": decision, "result": execution["result"],
                             "error": execution["error"], "execution": execution})
                if execution["status"] == "success":
                    self.consecutive_failures = 0
                    self.recovery.resolved(decision)
                    self._record_effect(decision, execution, step)
                    if self._goal_complete(step, deadline, refresh=True):
                        return "complete"
                else:
                    error = execution["error"]
                    known_failure = execution["status"] == "failed"
                    if known_failure:
                        self._remember_action_failure(decision, error, self.world["status"])
                    if not (self.keep_connected and known_failure and error["code"] in REPLANNABLE_ACTION_ERRORS):
                        self.consecutive_failures += 1
                    stop = self._recover(error, decision, step, deadline, known_failure=known_failure)
                    if stop:
                        return stop
                continue
            if self._goal_complete(step, deadline):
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
                decision = self._choose_action(snapshot, step, deadline)
                self._track_progress(decision, snapshot, step)
                name, args = decision["action"], decision["args"]
            except PlanningDeadline:
                self.record({"type": "stop", "step": step, "why": "time_budget"})
                return "time_budget"
            except PlanBlocked as exc:
                self.record({"type": "stop", "scope": "session", "step": step, "why": "plan_blocked",
                             "observation": snapshot,
                             "error": {"code": "plan_blocked", "message": str(exc),
                                       **({"details": exc.details} if exc.details else {})}})
                return "plan_blocked"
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
            if exhausted:
                execution = {"status": "failed", "result": None, "skipped": True, "elapsed_ms": 0,
                             "verification": {"verified": False}, "error": {
                                 "code": "target_attempt_exhausted", "details": {"cause": exhausted},
                                 "message": "该动作方案恢复额度已用尽，请更换目标或操作方案"}}
            else:
                execution = self.executor.execute(decision, self.world, deadline=deadline)
            self._remember_gathering(decision, execution, snapshot)
            self.events_seq = max(self.events_seq, self.world.get("events", {}).get("last_seq", 0))
            result, error = execution["result"], execution["error"]
            route_origin = None
            if local_route(decision):
                route_origin = self._route_origin(snapshot["world"]["status"])
            if error and execution["status"] == "failed":
                self._remember_action_failure(decision, error, snapshot["world"]["status"])
            if execution["status"] == "success":
                self.consecutive_failures = 0
                self.recovery.resolved(decision)
                self._record_effect(decision, execution, step)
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
                "step": step, "action": name, "args": args, "reason": decision["reason"],
                "result": condensed(result) if result is not None else None,
                "error": error
            })
            if route_origin:
                self.recent[-1]["route_origin"] = route_origin[1]
            if decision["reason"].startswith("evade "):
                verification = execution.get("verification") or {}
                self.recent[-1]["pursuit"] = {key: verification[key] for key in (
                    "pursuer_gain", "escape_clear", "escape_took_damage") if key in verification}
            if name == "control" and valid_position(snapshot["world"]["status"].get("pos")):
                pos = snapshot["world"]["status"]["pos"]
                self.recent[-1].update(water_cell=water_cell(pos), swim_start=pos)
            self.recent = self.recent[-8:]
            if exhausted:
                self.errors[error["code"]] += 1
                continue
            if error:
                stop = self._recover(error, decision, step, deadline, known_failure=execution["status"] == "failed")
                if stop:
                    return stop
            elif self._goal_complete(step, deadline, refresh=name not in OBSERVE | QUERY_POST | {"wait"}
                                     and not decision["reason"].startswith(("evade ", "defend ", "leave_hazard "))):
                return "complete"
        self.record({"type": "stop", "why": "step_budget", "step": self.max_steps})
        return "step_budget"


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
                            help="Inventory item that determines success; empty enables open-ended planning")
    completion.add_argument("--goal-advancement", action="append", default=[],
                            help="Server advancement ID; repeat to complete several in order")
    completion.add_argument("--auto-curriculum", action="store_true",
                            help="Select the next scored advancement from the executable frontier")
    parser.add_argument("--max-steps", type=int, default=60)
    parser.add_argument("--planning-mode", choices=("hybrid", "llm"), default="hybrid",
                        help="hybrid 默认用确定性技能；llm 让模型从可用技能选项中选择")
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
    parser.add_argument("--route-from", type=Path,
                        help="Recheck stair routes recorded in an earlier JSONL trace")
    parser.add_argument("--skill-memory", type=Path,
                        help="SQLite skill memory path (live default: .mcagent/skills.sqlite3)")
    opts = parser.parse_args(argv)
    if opts.auto_curriculum:
        opts.goal_item = ""
    if any(not ADVANCEMENT_ID.fullmatch(goal) for goal in opts.goal_advancement):
        parser.error("--goal-advancement 需要完整进度 ID")
    keep_connected = not opts.offline_demo and not opts.stop_on_incomplete
    if (opts.max_steps < 1 or opts.goal_count < 1 or not 1 <= opts.max_seconds <= 28800
            or (opts.model_timeout is not None and not 0 < opts.model_timeout < float("inf"))):
        parser.error("invalid step/time budget")
    if opts.ready_timeout < 1:
        parser.error("--ready-timeout must be positive")
    if not 0 < opts.session_wait_seconds < float("inf"):
        parser.error("--session-wait-seconds 必须为有限正数")
    try:
        access_parents = load_access_parents(opts.route_from) if opts.route_from else None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        parser.error(f"Cannot read stair routes from {opts.route_from}: {exc}")
    access = lease = deadline = None
    if opts.offline_demo:
        api = FakeAPI() if not opts.goal_advancement and opts.goal_item == "crafting_table" else StorySimulation()
        model = None
    else:
        load_env_file(DEFAULT_ENV_FILE)
        missing = [key for key in ("MC_AGENT_USERNAME", "MC_AGENT_PASSWORD", "LLM_API_KEY", "LLM_MODEL")
                   if not os.environ.get(key)]
        if missing:
            raise ValueError("Missing settings: " + ", ".join(missing)
                             + f"; edit {DEFAULT_ENV_FILE} or set process environment variables")
        api = MinecraftClient(os.getenv("MC_AGENT_API_URL", "https://apiin.nmo.net.cn/api/v1"),
                              timeout=API_TIMEOUT_SECONDS)
        model = OpenAIPlanner.from_env()
        access = SessionAccess(api, login=lambda: api.login(os.environ["MC_AGENT_USERNAME"],
                                                            os.environ["MC_AGENT_PASSWORD"]))
        lease = RunnerLease(os.environ["MC_AGENT_USERNAME"])
        lease.acquire()
        deadline = time.monotonic() + opts.max_seconds
        api.deadline = deadline
    try:
        memory_path = opts.skill_memory or (None if opts.offline_demo else DEFAULT_SKILL_MEMORY)
        try:
            memory = SkillMemory(memory_path)
        except (OSError, sqlite3.Error) as exc:
            show_progress("skill_memory_error", message=str(exc))
            memory = SkillMemory()
        planner = CurriculumPlanner(model, goal_item=None if opts.goal_advancement else opts.goal_item,
                                    goal_count=opts.goal_count, mode=opts.planning_mode,
                                    model_timeout=opts.model_timeout, memory=memory)
        initial_seq = 0
        if access is not None:
            if opts.live:
                show_progress("logging_in", api_url=api.base_url)
            wait_for_session_ready(access, deadline=deadline, timeout_seconds=opts.ready_timeout,
                                   keep_connected=keep_connected,
                                   on_status=(lambda state: show_progress("waiting_ready", **state)) if opts.live else None)
            try:
                initial_seq = int(api.observe("events", {"since": 0, "limit": 1}).get("last_seq") or 0)
            except (MinecraftError, TransportError):
                pass
        runner = Runner(api, planner, pretty=opts.pretty, goal=opts.goal, goal_item=opts.goal_item,
                        goal_advancements=opts.goal_advancement, initial_events_seq=initial_seq,
                        max_steps=opts.max_steps, max_seconds=opts.max_seconds,
                        log_file=opts.log, live=opts.live, goal_count=opts.goal_count,
                        access_parents=access_parents,
                        keep_connected=keep_connected, session_access=access,
                        session_wait_seconds=opts.session_wait_seconds,
                        block_types=LOGS + STATIONS + DIGGABLE if not opts.offline_demo else None)
        result = runner.run(deadline=deadline)
        print(json.dumps({"outcome": result, "trace": opts.log}, ensure_ascii=False))
        return 0 if result == "complete" else 2
    except SessionTimeBudget as exc:
        show_progress("stop", scope="session", why="time_budget", cause=str(exc))
        return 2
    finally:
        if lease is not None:
            try:
                access.close()
            finally:
                lease.release()

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Interrupted; see trajectory logs for recovery state", file=sys.stderr)
        sys.exit(130)
