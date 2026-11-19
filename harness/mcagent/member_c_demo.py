"""成员 C 的工作台增量验收；默认离线，--live 才连接授权测试环境。"""
from __future__ import annotations

import argparse
import json
import os
import time
from copy import deepcopy
from pathlib import Path

from .api import MinecraftClient
from .config import load_env_file
from .perception import normalize_inventory
from .recovery import sanitize
from .runner import (DEFAULT_LOG_FILE, SESSION_END_OUTCOMES, FakeAPI, Runner, SessionAccess,
                     SessionTimeBudget, configure_output, show_progress, wait_for_session_ready)
from .runtime_planner import RuntimePlanner
from .skills.crafting import LOGS, WOOD_TYPES, WorkbenchSkill
from .state import RunnerLease

class WorkbenchModelPlanner:
    """线上模型验收仅发送任务所需摘要，并把动作范围限制在木材与工作台。"""

    def __init__(self, planner):
        self.planner = planner
        self.api_key = getattr(planner, "api_key", None)

    @property
    def model(self):
        return self.planner.model

    @property
    def timeout(self):
        return self.planner.timeout

    @timeout.setter
    def timeout(self, value):
        self.planner.timeout = value

    def decide(self, observation):
        source = observation["world"]
        world = {"status": {key: deepcopy(source["status"][key]) for key in
                            ("pos", "health", "food")
                            if key in source["status"]},
                 "inventory": {"counts": deepcopy(source["inventory"]["counts"]),
                               "empty_slots": source["inventory"].get("empty_slots"),
                               "items": [{key: item[key] for key in ("name", "count", "slot") if key in item}
                                         for item in source["inventory"].get("items", [])]},
                 "events": {"events": [], "last_seq": 0},
                 "advancements": [],
                 "blocks": [], "entities": [], "candidates": []}
        for target in source.get("candidates", []):
            if target["name"] in LOGS and target["kind"] == "block":
                safe = {key: deepcopy(target[key]) for key in ("kind", "name", "pos", "dig", "move_to") if key in target}
                world["candidates"].append(safe)
                world["blocks"].append({"name": target["name"], "pos": deepcopy(target["pos"])})
        view = {"goal": observation["goal"], "step": observation["step"], "world": world,
                "known_positions": [target["pos"] for target in world["candidates"]],
                "recent": [{"action": row.get("action"), "error": {"code": (row.get("error") or {}).get("code")}}
                           for row in observation.get("recent", [])[-4:]]}
        request = self.planner.decide(view)
        action, args = request.get("action"), request.get("args", {})
        allowed = {"dig", "craft", "move_to", "find_blocks", "get_block", "get_entities", "inventory", "status", "wait"}
        if action not in allowed:
            raise ValueError("动作超出工作台验收范围")
        if action == "craft":
            item, count = args.get("item"), args.get("count", 1)
            supported = {"crafting_table", *(f"{wood}_planks" for wood in WOOD_TYPES)}
            if (not isinstance(item, str) or item not in supported or not isinstance(count, int)
                    or isinstance(count, bool) or not 1 <= count <= (1 if item == "crafting_table" else 4)):
                raise ValueError("合成操作超出工作台验收范围")
        if action in {"dig", "get_block"}:
            pos = args.get("pos", [args.get(key) for key in ("x", "y", "z")])
            if not any(target["pos"] == pos for target in world["candidates"]):
                raise ValueError("验收只允许操作已观察到的原木坐标")
        if action == "move_to":
            pos = args.get("pos")
            x, z = (pos[0], pos[2]) if isinstance(pos, list) and len(pos) == 3 else (args.get("x"), args.get("z"))
            if "entity_id" in args or not any(target["pos"][0] == x and target["pos"][2] == z for target in world["candidates"]):
                raise ValueError("验收移动目标必须来自已观察原木")
        return request


class WorkbenchPlanner(WorkbenchSkill):
    """固定验收路线，消费统一 Observation；不替代 B 的通用策略。"""


def main(argv=None):
    configure_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--stop-on-incomplete", action="store_true", help="兼容旧命令，线上忽略")
    parser.add_argument("--session-wait-seconds", type=float, default=30,
                        help="单轮生存恢复时间上限，默认 30 秒")
    parser.add_argument("--llm", action="store_true", help="在线验收时使用既有 B Planner")
    parser.add_argument("--planning-mode", choices=("hybrid", "llm"), default="hybrid",
                        help="开启模型时默认 hybrid 连续执行技能；llm 为逐轮模型规划")
    parser.add_argument("--model-timeout", type=float, default=None, help="可选的模型请求超时，默认沿用模型客户端设置")
    parser.add_argument("--max-steps", type=int, default=12)
    parser.add_argument("--max-seconds", type=int, default=120)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG_FILE.parent / "cache" / "member-c-demo.jsonl")
    opts = parser.parse_args(argv)
    if (opts.max_steps < 1 or not 1 <= opts.max_seconds <= 28800
            or not 0 < opts.session_wait_seconds < float("inf")
            or (opts.model_timeout is not None and not 0 < opts.model_timeout < float("inf"))):
        parser.error("步数和时间预算无效")
    if opts.llm and not opts.live:
        parser.error("--llm 需要显式启用 --live")
    api, lease = FakeAPI(), None
    access = deadline = None
    should_close = False
    planner = WorkbenchPlanner()
    try:
        if opts.live:
            load_env_file()
            missing = [key for key in ("MC_AGENT_USERNAME", "MC_AGENT_PASSWORD") if not os.environ.get(key)]
            if missing:
                raise ValueError("缺少配置项：" + ", ".join(missing))
            api = MinecraftClient(os.getenv("MC_AGENT_API_URL", "https://apiin.nmo.net.cn/api/v1"), timeout=15)
            if opts.llm:
                from .planner import OpenAIPlanner
                planner = RuntimePlanner(WorkbenchModelPlanner(OpenAIPlanner.from_env()),
                                         skill=WorkbenchSkill() if opts.planning_mode == "hybrid" else None,
                                         model_timeout=opts.model_timeout)
            lease = RunnerLease(os.environ["MC_AGENT_USERNAME"])
            lease.acquire()
            deadline = time.monotonic() + opts.max_seconds
            access = SessionAccess(api, login=lambda: api.login(os.environ["MC_AGENT_USERNAME"], os.environ["MC_AGENT_PASSWORD"]))
            starting_inventory = wait_for_session_ready(access, deadline=deadline, timeout_seconds=30,
                                                        read_inventory=True)
        else:
            starting_inventory = normalize_inventory(api.observe("inventory"))
        initial = starting_inventory["counts"].get("crafting_table", 0)
        runner = Runner(api, planner, goal=f"本次制作一个新工作台，使背包数量达到 {initial + 1}",
                        goal_count=initial + 1, max_steps=opts.max_steps, max_seconds=opts.max_seconds,
                        log_file=opts.log, block_types=LOGS, live=opts.live, keep_connected=opts.live, session_access=access,
                        session_wait_seconds=opts.session_wait_seconds)
        result = runner.run(deadline=deadline)
        should_close = result in SESSION_END_OUTCOMES
        final = (runner.world or {}).get("inventory", {}).get("counts", {}).get("crafting_table", initial)
        if "inventory" in (runner.world or {}).get("errors", {}):
            final = None
        print(json.dumps({"outcome": result, "live": opts.live, "planner": "llm" if opts.llm else "scripted",
                          "planning_mode": opts.planning_mode if opts.llm else "scripted",
                          "model_calls": getattr(planner, "model_calls", 0),
                          "initial_workbenches": initial, "final_workbenches": final,
                          "goal_count": initial + 1, "trace": str(opts.log)}, ensure_ascii=False))
        return 0 if result == "complete" else 2
    except SessionTimeBudget as exc:
        should_close = True
        show_progress("stop", scope="session", why="time_budget", cause=str(exc))
        return 2
    except KeyboardInterrupt:
        should_close = True
        raise
    except Exception as exc:
        secrets = (getattr(api, "token", None), getattr(planner, "api_key", None),
                   os.environ.get("MC_AGENT_PASSWORD"), os.environ.get("LLM_API_KEY"))
        print(json.dumps(sanitize({"outcome": "error", "code": getattr(exc, "code", type(exc).__name__),
                                   "message": str(exc)[:500]}, secrets), ensure_ascii=False))
        return 2
    finally:
        try:
            if should_close and access is not None:
                access.close()
        finally:
            if lease is not None:
                lease.release()


if __name__ == "__main__":
    raise SystemExit(main())
