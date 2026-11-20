import argparse
import asyncio
import json
import math
import sqlite3
import time
from pathlib import Path

from .api import GameClient
from .config import game_credentials, load_settings
from .journal import Journal, lease
from .model import Advisor
from .probe import Boundary, Probe
from .runtime import Runtime, SCORE_TABLE, timestamp
from .strategy import ROUTES
from .world import Observer, dimension_name


def boundary(value):
    try:
        dimension, *numbers = value.split(",")
        x, z, radius = map(float, numbers)
        if dimension not in {"overworld", "the_nether", "the_end", "nether", "end"}:
            raise ValueError
        if not all(map(math.isfinite, (x, z, radius))) or radius <= 3:
            raise ValueError
    except ValueError as exc:
        raise argparse.ArgumentTypeError("边界格式为 维度,中心X,中心Z,半径，半径大于 3") from exc
    return dimension_name(dimension), Boundary(x, z, radius)


def options():
    parser = argparse.ArgumentParser(description="Minecraft 竞赛 Harness")
    parser.add_argument("--state-dir", type=Path, default=Path(".harness"), help="状态目录")
    parser.add_argument("--run-id", help="场次编号，相同编号继续原时间窗")
    parser.add_argument("--env-file", type=Path, help="游戏启动时读取的 .env，可用 Windows DPAPI 格式")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="连接获授权的 Minecraft API")
    run.add_argument("--mode", choices=["rules", "hybrid"], default="rules", help="规划模式")
    run.add_argument("--duration", type=int, default=8 * 3600, help="场次时长，单位为秒")
    run.add_argument("--start-at", help="裁判公布的起点，ISO 8601 格式，包含时区")
    run.add_argument("--boundary", action="append", type=boundary, default=[], help="维度,中心X,中心Z,半径")
    run.add_argument("--conditional", action="append", default=[], help="本场适用的条件计分进度 ID")
    run.add_argument("--practice", action="store_true", help="在获授权的私人测试世界练习")
    goals = run.add_mutually_exclusive_group()
    goals.add_argument("--goal-item", help="按背包实物确认的调试目标")
    goals.add_argument("--goal-advancement", choices=ROUTES, help="已实现路线的调试进度")
    sub.add_parser("demo", help="在离线模拟世界完成铁镐")
    mining = sub.add_parser("mine-iron", help="在测试服从空背包自行采集第一块粗铁")
    mining.add_argument("--duration", type=int, default=1200, help="测试时限，单位为秒")
    mining.add_argument("--mode", choices=["rules", "hybrid"], default="hybrid", help="规划模式，默认启用模型")
    mining.set_defaults(practice=True, goal_item="raw_iron", goal_advancement=None,
                        start_at=None, boundary=(), conditional=())
    sub.add_parser("report", help="读取场次报告")
    export = sub.add_parser("export", help="导出 JSONL 日志")
    export.add_argument("output", type=Path, help="输出文件路径")
    return parser.parse_args()


async def run_live(args, journal):
    from_empty = args.command == "mine-iron"
    settings = load_settings(args.env_file, hybrid=args.mode == "hybrid")
    url, username, password = game_credentials(settings)
    if args.duration <= 0:
        raise ValueError("场次时长须大于零")
    bounds = dict(args.boundary)
    if not args.practice and "overworld" not in bounds:
        raise ValueError("计分模式需要已公布的主世界边界，私人练习可用 --practice")
    start = timestamp(args.start_at) if args.start_at else time.time()
    if start is None:
        raise ValueError("起点须为带时区的 ISO 8601 时间")
    if not args.practice and not args.start_at:
        raise ValueError("计分模式须提供 --start-at 裁判时间")
    if any(name not in SCORE_TABLE or not SCORE_TABLE[name]["条件"] for name in args.conditional):
        raise ValueError("条件进度须来自草案 v2 的条件计分表")
    advisor = None
    if args.mode == "hybrid":
        token = settings["LLM_API_KEY"]
        if not token:
            raise ValueError("混合模式需要 LLM_API_KEY")
        advisor = Advisor(settings["LLM_BASE_URL"] or "https://api.nju-aia.com/v1",
                          token, settings["LLM_MODEL"] or "qwen3.6-35b-a3b", journal)
    try:
        profile = {
            "目标": args.goal_item or args.goal_advancement, "接口": url, "角色": username,
            "边界": sorted((k, b.x, b.z, b.radius) for k, b in bounds.items()),
            "条件": sorted(args.conditional), "练习": args.practice,
        }
        if from_empty:
            profile["空背包挖铁"] = True
        start, finish = await journal.open_run(start, args.duration, profile)
        async with GameClient(url, username, password) as api:
            result = await Runtime(api, Observer(api), Probe(api, bounds), journal, advisor=advisor,
                                   goal=args.goal_item, advancement=args.goal_advancement,
                                   conditional=args.conditional, from_empty=from_empty).run(start, finish)
            print(f"{result}（场次 {journal.run_id}）" if from_empty else result)
            return result
    finally:
        if advisor:
            await advisor.close()


async def main(args):
    default_run_id = f"mine-iron-{time.time_ns()}" if args.command == "mine-iron" else "competition"
    journal = Journal(args.state_dir / "runtime.sqlite3", args.run_id or default_run_id)
    await journal.initialize()
    if args.command in {"run", "mine-iron"}:
        with lease(args.state_dir / "session.lock"):
            result = await run_live(args, journal)
        if args.command == "mine-iron" and result != "目标完成":
            return 1
    elif args.command == "demo":
        from .demo import run_demo
        outcome = await run_demo()
        print(json.dumps(outcome, ensure_ascii=False, indent=2))
        if outcome["结果"] != "目标完成":
            return 1
    elif args.command == "report":
        print(json.dumps(await journal.report(), ensure_ascii=False, indent=2))
    else:
        with args.output.open("x", encoding="utf-8") as file:
            for row in await journal.export():
                file.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(f"已导出至 {args.output}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(main(options())))
    except KeyboardInterrupt:
        print("已停止")
        raise SystemExit(130)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        print(f"运行失败：{error}")
        raise SystemExit(1)
