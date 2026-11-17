"""成员 C 的工作台增量验收；默认离线，--live 才连接授权测试环境。"""
from __future__ import annotations

import argparse
import json
import os
from copy import deepcopy
from pathlib import Path

from .api import MinecraftClient
from .config import load_env_file
from .perception import normalize_inventory
from .recovery import sanitize
from .runner import DEFAULT_LOG_FILE, FakeAPI, Runner, configure_output
from .skills.crafting import WOOD_TYPES
from .state import RunnerLease

LOGS = [f"{wood}_{suffix}" for wood in WOOD_TYPES for suffix in ("log", "wood")]


class WorkbenchModelPlanner:
    """线上模型验收仅发送任务所需摘要，并把动作范围限制在木材与工作台。"""

    def __init__(self, planner):
        self.planner = planner
        self.api_key = getattr(planner, "api_key", None)

    def decide(self, observation):
        source = observation["world"]
        world = {"status": {key: deepcopy(source["status"][key]) for key in
                            ("ready", "alive", "busy", "pos", "dimension", "health", "food")
                            if key in source["status"]},
                 "inventory": {"counts": deepcopy(source["inventory"]["counts"]),
                               "empty_slots": source["inventory"].get("empty_slots"),
                               "items": [{key: item[key] for key in ("name", "count", "slot") if key in item}
                                         for item in source["inventory"].get("items", [])]},
                 "events": {"events": [], "last_seq": source.get("events", {}).get("last_seq", 0)},
                 "advancements": deepcopy(source.get("advancements", [])),
                 "blocks": [], "entities": [], "candidates": []}
        for target in source.get("candidates", []):
            if target["name"] in LOGS and target["kind"] == "block":
                safe = {key: deepcopy(target[key]) for key in ("kind", "name", "pos", "distance", "risk", "dig", "move_to") if key in target}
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


class WorkbenchPlanner:
    """固定验收路线，消费统一 Observation；不替代 B 的通用策略。"""

    def decide(self, observation):
        world = observation["world"]
        counts = world["inventory"]["counts"]
        planks = sum(count for item, count in counts.items() if item.endswith("_planks"))
        if planks >= 4:
            return {"reason": "已有四块木板，合成工作台", "action": "craft",
                    "args": {"item": "crafting_table", "count": 1}}
        for wood in WOOD_TYPES:
            if any(counts.get(f"{prefix}{wood}_{suffix}", 0)
                   for prefix in ("", "stripped_") for suffix in ("log", "wood")):
                return {"reason": "将已有原木加工为对应木板", "action": "craft",
                        "args": {"item": f"{wood}_planks", "count": 4}}
        for target in world.get("candidates", []):
            if target["name"] in LOGS and "dig" in target:
                return {"reason": "采集 A 实际观察到的原木并验证背包", "action": "dig", "args": target["dig"]}
        return {"reason": "没有可验证的原木目标，重新查询", "action": "find_blocks",
                "args": {"types": LOGS, "radius": 24, "limit": 20}}


def main(argv=None):
    configure_output()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--llm", action="store_true", help="在线验收时使用既有 B Planner")
    parser.add_argument("--max-steps", type=int, default=12)
    parser.add_argument("--max-seconds", type=int, default=120)
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG_FILE.parent / "cache" / "member-c-demo.jsonl")
    opts = parser.parse_args(argv)
    if opts.max_steps < 1 or not 1 <= opts.max_seconds <= 28800:
        parser.error("步数和时间预算无效")
    if opts.llm and not opts.live:
        parser.error("--llm 需要显式启用 --live")
    api, lease = FakeAPI(), None
    planner = WorkbenchPlanner()
    try:
        if opts.live:
            load_env_file()
            missing = [key for key in ("MC_AGENT_USERNAME", "MC_AGENT_PASSWORD") if not os.environ.get(key)]
            if missing:
                raise ValueError("缺少配置项：" + ", ".join(missing))
            lease = RunnerLease(os.environ["MC_AGENT_USERNAME"])
            lease.acquire()
            api = MinecraftClient(os.getenv("MC_AGENT_API_URL", "https://apiin.nmo.net.cn/api/v1"), timeout=15)
            api.login(os.environ["MC_AGENT_USERNAME"], os.environ["MC_AGENT_PASSWORD"])
            api.ready(timeout_seconds=30)
            if opts.llm:
                from .planner import OpenAIPlanner
                planner = WorkbenchModelPlanner(OpenAIPlanner.from_env())
        initial = normalize_inventory(api.observe("inventory"))["counts"].get("crafting_table", 0)
        runner = Runner(api, planner, goal=f"本次制作一个新工作台，使背包数量达到 {initial + 1}",
                        goal_count=initial + 1, max_steps=opts.max_steps, max_seconds=opts.max_seconds,
                        log_file=opts.log, block_types=LOGS, live=opts.live)
        result = runner.run()
        final = (runner.world or {}).get("inventory", {}).get("counts", {}).get("crafting_table", initial)
        print(json.dumps({"outcome": result, "live": opts.live, "planner": "llm" if opts.llm else "scripted",
                          "initial_workbenches": initial, "final_workbenches": final,
                          "goal_count": initial + 1, "trace": str(opts.log)}, ensure_ascii=False))
        return 0 if result == "complete" else 2
    except Exception as exc:
        secrets = (getattr(api, "token", None), getattr(planner, "api_key", None),
                   os.environ.get("MC_AGENT_PASSWORD"), os.environ.get("LLM_API_KEY"))
        print(json.dumps(sanitize({"outcome": "error", "code": getattr(exc, "code", type(exc).__name__),
                                   "message": str(exc)[:500]}, secrets), ensure_ascii=False))
        return 2
    finally:
        try:
            if opts.live and getattr(api, "token", None):
                api.close()
        finally:
            if lease is not None:
                lease.release()


if __name__ == "__main__":
    raise SystemExit(main())
