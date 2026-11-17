"""Bounded observe-plan-act loop, with offline deterministic demo."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from .api import (MinecraftClient, MinecraftError, TransportError, OBSERVE,
                  QUERY_POST, ACTIONS, validate_action)
from .planner import OpenAIPlanner, decode_decision
from .config import DEFAULT_ENV_FILE, load_env_file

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


def show_progress(kind, **fields):
    print(json.dumps({"type": kind, **fields}, ensure_ascii=False), flush=True)

class Runner:
    def __init__(self, api, planner, *, goal=DEFAULT_GOAL,
                 goal_item="crafting_table", max_steps=60, max_seconds=900,
                 log_file=DEFAULT_LOG_FILE, sleep=time.sleep, live=False):
        self.api, self.planner = api, planner
        self.goal, self.goal_item = goal, goal_item
        self.max_steps, self.max_seconds = max_steps, max_seconds
        self.sleep, self.log_file = sleep, Path(log_file)
        self.recent, self.known_positions = [], set()
        self.events_seq = 0
        self.errors, self.advancements = Counter(), []
        self.consecutive_failures = 0
        self.live = live

    def record(self, row):
        row = {"at": datetime.now(timezone.utc).isoformat(), **row}
        self.log_file.parent.mkdir(parents=True, exist_ok=True)
        with self.log_file.open("a", encoding="utf-8") as file:
            file.write(json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n")
        if self.live:
            show_progress(row["type"], **{key: row[key] for key in
                          ("step", "why", "goal_item", "result", "error") if key in row})

    def _remember(self, result):
        if not isinstance(result, dict): return
        if isinstance(result.get("pos"), list) and len(result["pos"]) == 3:
            self.known_positions.add(tuple(round(v) for v in result["pos"]))
        blocks = result.get("blocks")
        if isinstance(blocks, list):
            for b in blocks:
                if isinstance(b, dict) and isinstance(b.get("pos"), list):
                    self.known_positions.add(tuple(round(v) for v in b["pos"]))
        if isinstance(blocks, dict):
            for b in blocks.values():
                if isinstance(b, dict) and isinstance(b.get("nearest"), list):
                    self.known_positions.add(tuple(round(v) for v in b["nearest"]))
        for ent in result.get("entities", []):
            if isinstance(ent, dict) and isinstance(ent.get("pos"), list):
                self.known_positions.add(tuple(round(v) for v in ent["pos"]))

    def observe(self, step):
        status = self.api.observe("status")
        inv = self.api.observe("inventory")
        if not status.get("ready"):
            raise MinecraftError("not_ready", "bot is not in the survival server")
        if not status.get("alive", True):
            raise MinecraftError("dead", "agent died; inspect logs before restarting")
        snapshot = {
            "goal": self.goal, "step": step,
            "world": {
                "status": status,
                "inventory": {
                    **inv,
                    "items": inv.get("items", []),
                    "counts": counts(inv),
                    "empty_slots": inv.get("empty_slots"),
                },
                "events": {"events": [], "last_seq": self.events_seq},
            },
            "recent": self.recent[-6:], "known_positions": [list(p) for p in sorted(self.known_positions)[-30:]],
        }
        # Events use monotonic seq, not timestamps; do not retry from zero.
        if step % 3 == 1:
            try:
                events = self.api.observe("events", {"since": self.events_seq, "limit": 30})
                self.events_seq = max(self.events_seq, int(events.get("last_seq", self.events_seq)))
                snapshot["world"]["events"] = {
                    **events,
                    "events": events.get("events", [])[-15:],
                    "last_seq": self.events_seq,
                }
            except (MinecraftError, TransportError):
                pass  # events are supplementary to status/inventory
        if step % 5 == 1:
            try:
                v = self.api.observe("advancements", {"status": "completed", "include_recipes": False})
                self.advancements = [a.get("id") for a in v.get("advancements", [])
                                     if isinstance(a, dict) and a.get("id")]
            except (MinecraftError, TransportError):
                pass
        snapshot["world"]["advancements"] = self.advancements[-60:]
        self._remember(status)
        return snapshot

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
        if tuple(round(v) for v in pos) not in self.known_positions:
            raise ValueError("coordinate is not grounded in observed blocks/entities")

    def run(self):
        deadline = time.monotonic() + self.max_seconds
        for step in range(1, self.max_steps + 1):
            if time.monotonic() >= deadline:
                self.record({"type": "stop", "why": "time_budget", "step": step})
                return "time_budget"
            snapshot = self.observe(step)
            world = snapshot["world"]
            if self.goal_item and world["inventory"]["counts"].get(self.goal_item, 0):
                self.record({"type": "complete", "step": step, "goal_item": self.goal_item})
                return "complete"
            if world["status"].get("busy"):
                self.record({"type": "busy", "step": step, "action": world["status"]["busy"]})
                self.sleep(1)
                continue
            if self.consecutive_failures >= 8:
                self.record({"type": "stop", "why": "failure_guard", "step": step})
                return "failure_guard"
            try:
                if self.live:
                    show_progress("planning", step=step)
                decision = self.planner.decide(snapshot)
                decision = decode_decision(json.dumps(decision, ensure_ascii=False))
                name, args = decision["action"], decision["args"]
                self._grounded(name, args)
            except (RuntimeError, ValueError, KeyError) as exc:
                self.consecutive_failures += 1
                error = {"code": "planner_error", "message": str(exc)[:450]}
                self.recent.append({"error": error})
                self.record({"type": "decision_error", "step": step, "observation": snapshot,
                             "error": error})
                continue
            if self.live:
                show_progress("decision", step=step, **decision)
            try:
                result = self._call(name, args)
                self._remember(result)
                error = None
                self.consecutive_failures = 0
            except MinecraftError as exc:
                result = None
                error = {"code": exc.code, "message": str(exc)[:400],
                         "details": exc.details}
                self.consecutive_failures += 1
                if exc.code == "busy":
                    self.sleep(1)
            except TransportError as exc:
                # Action outcome is unknown. Let the next status/inventory resynchronize.
                result = None
                error = {"code": "uncertain_transport", "message": str(exc)[:450]}
                self.consecutive_failures += 1
                self.sleep(2)
            row = {"type": "trace", "step": step, "goal": self.goal,
                   "observation": snapshot, "decision": decision,
                   "result": result, "error": error}
            self.record(row)
            self.recent.append({
                "action": name, "args": args,
                "result": condensed(result) if result is not None else None,
                "error": error
            })
            self.recent = self.recent[-8:]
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
                    "ready": True, "busy": None}
        if name == "inventory":
            return {"items": [{"name": k, "count": v} for k, v in self.items.items() if v],
                    "empty_slots": 35}
        if name == "events": return {"events": [], "last_seq": 0}
        if name == "advancements": return {"advancements": []}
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
    parser = argparse.ArgumentParser(description="NMO Minecraft Agent reference harness")
    parser.add_argument("--offline-demo", action="store_true", help="No network or credentials")
    parser.add_argument("--goal", default=DEFAULT_GOAL)
    parser.add_argument("--goal-item", default="crafting_table",
                        help="Inventory item that determines success; empty disables completion check")
    parser.add_argument("--max-steps", type=int, default=60)
    parser.add_argument("--max-seconds", type=int, default=900)
    parser.add_argument("--ready-timeout", type=int, default=45,
                        help="Seconds to wait for the bot to join the survival server")
    parser.add_argument("--live", action="store_true",
                        help="Print join status, decisions before actions, and action results")
    parser.add_argument("--log", default=str(DEFAULT_LOG_FILE))
    opts = parser.parse_args(argv)
    if opts.max_steps < 1 or not 1 <= opts.max_seconds <= 28800:
        parser.error("invalid step/time budget")
    if opts.ready_timeout < 1:
        parser.error("--ready-timeout must be positive")
    if opts.offline_demo:
        api, planner = FakeAPI(), ScriptedPlanner()
    else:
        load_env_file(DEFAULT_ENV_FILE)
        missing = [key for key in ("MC_AGENT_USERNAME", "MC_AGENT_PASSWORD", "LLM_API_KEY", "LLM_MODEL")
                   if not os.environ.get(key)]
        if missing:
            raise ValueError("Missing settings: " + ", ".join(missing)
                             + f"; edit {DEFAULT_ENV_FILE} or set process environment variables")
        api = MinecraftClient(os.getenv("MC_AGENT_API_URL", "https://apiin.nmo.net.cn/api/v1"))
        try:
            if opts.live:
                show_progress("logging_in", api_url=api.base_url)
            api.login(os.environ["MC_AGENT_USERNAME"], os.environ["MC_AGENT_PASSWORD"])
            if opts.live:
                show_progress("logged_in", ready_timeout=opts.ready_timeout)
            api.ready(timeout_seconds=opts.ready_timeout,
                      on_status=(lambda state: show_progress("waiting_ready", **state)) if opts.live else None)
            planner = OpenAIPlanner.from_env()
        except Exception:
            api.close()
            raise
    try:
        result = Runner(api, planner, goal=opts.goal, goal_item=opts.goal_item,
                        max_steps=opts.max_steps, max_seconds=opts.max_seconds,
                        log_file=opts.log, live=opts.live).run()
        print(json.dumps({"outcome": result, "trace": opts.log}, ensure_ascii=False))
        return 0 if result == "complete" else 2
    finally:
        if not opts.offline_demo:
            api.close()

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Interrupted; see trajectory logs for recovery state", file=sys.stderr)
        sys.exit(130)
