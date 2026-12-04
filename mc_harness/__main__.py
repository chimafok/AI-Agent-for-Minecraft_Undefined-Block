import argparse
import asyncio
import json
import math
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path

from .api import GameClient, GameError
from .achievement_rules import OVERWORLD_REQUIRED
from .combat import MOB_TARGETS
from .config import game_credentials, load_settings
from .journal import Journal, LiveTestLog, lease, print_live_event
from .lan import lan_bot_name, lan_bridge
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


def unavailable_achievement(value):
    ident, _, reason = value.partition("=")
    if ident not in OVERWORLD_REQUIRED or not reason.strip():
        raise argparse.ArgumentTypeError("不可完成项目须为第 8 步成就 ID=已核实的场次限制")
    return ident, reason.strip()


def options(argv=None):
    parser = argparse.ArgumentParser(description="Minecraft 竞赛 Harness")
    parser.add_argument("--state-dir", type=Path, default=Path(".harness"), help="状态目录")
    parser.add_argument("--run-id", help="场次编号，相同编号继续原时间窗")
    parser.add_argument("--env-file", type=Path, help="游戏启动时读取的 .env，可用 Windows DPAPI 格式")
    parser.add_argument("--lan-port", type=int, help="聊天栏显示的 Java 版局域网游戏端口")
    parser.add_argument("--lan-host", default="127.0.0.1", help="局域网游戏主机地址，默认是本机")
    parser.add_argument("--mc-api-dir", type=Path, help="指定其他 mc-agent-api 安装目录，默认用项目的 .harness/mc-agent-api")
    parser.add_argument("--lan-auth", choices=["microsoft", "offline"], default="microsoft", help="Bot 的局域网认证方式")
    parser.add_argument("--lan-bot-name", help="局域网角色名。离线模式默认读取 MC_AGENT_USERNAME，未设置时用 HarnessBot")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="连接获授权的 Minecraft API")
    run.add_argument("--mode", choices=["rules", "hybrid"], default="rules", help="规划模式")
    run.add_argument("--duration", type=int,
                     help="场次时长，单位为秒。默认 8 小时，空背包验收默认 20 分钟，练习用 0 取消时限")
    run.add_argument("--start-at", help="裁判公布的起点，ISO 8601 格式，包含时区")
    run.add_argument("--boundary", action="append", type=boundary, default=[], help="维度,中心X,中心Z,半径")
    run.add_argument("--conditional", action="append", default=[], help="本场适用的条件计分进度 ID")
    run.add_argument("--unavailable-achievement", action="append", type=unavailable_achievement, default=[],
                     help="记录已核实的第 8 步成就限制，格式为成就 ID=原因")
    run.add_argument("--practice", action="store_true", help="在获授权的私人测试世界练习")
    goals = run.add_mutually_exclusive_group()
    goals.add_argument("--goal-item", help="按背包实物确认的调试目标")
    goals.add_argument("--goal-advancement", choices=ROUTES, help="已实现路线的调试进度")
    goals.add_argument("--goal-mob", choices=MOB_TARGETS, help="接战并核对一只指定种类的怪物")
    goals.add_argument("--from-empty", action="store_true", help="从空背包自主开采第一块粗铁并记录测试日志")
    sub.add_parser("demo", help="在离线模拟世界完成铁镐")
    mining = sub.add_parser("mine-iron", help="兼容旧脚本的空背包挖铁入口")
    mining.add_argument("--duration", type=int, default=1200, help="测试时限，单位为秒，0 为不限时")
    mining.add_argument("--mode", choices=["rules", "hybrid"], default="hybrid", help="规划模式，默认启用模型")
    mining.set_defaults(from_empty=True, practice=True, goal_item="raw_iron", goal_advancement=None, goal_mob=None,
                        start_at=None, boundary=(), conditional=())
    check = sub.add_parser("check-connection", help="确认 Bot 能进世界，只读取状态")
    check.add_argument("--timeout", type=int, default=120, help="等待 Bot 就绪的秒数")
    sub.add_parser("report", help="读取场次报告")
    export = sub.add_parser("export", help="导出 JSONL 日志")
    export.add_argument("output", type=Path, help="输出文件路径")
    args = parser.parse_args(argv)
    if args.command == "run":
        if args.from_empty:
            args.goal_item = "raw_iron"
            args.practice = True
        if args.duration is None:
            args.duration = 1200 if args.from_empty else 8 * 3600
    return args


@asynccontextmanager
async def game_connection(args, settings):
    if args.lan_port is None:
        async with GameClient(*game_credentials(settings)) as api:
            yield api
    else:
        if not 1 <= args.lan_port <= 65535:
            raise ValueError("局域网端口须在 1 至 65535 之间")
        async with lan_bridge(args, lan_bot_name(args, settings)) as credentials:
            async with GameClient(*credentials, trust_env=False) as api:
                yield api


async def check_connection(args):
    if args.timeout <= 0:
        raise ValueError("连接超时须大于零")
    settings = load_settings(args.env_file, hybrid=False, lan=args.lan_port is not None)
    async with game_connection(args, settings) as api:
        await api.login()
        last_error = None
        try:
            async with asyncio.timeout(args.timeout):
                while True:
                    try:
                        status = await api.observe("status")
                    except GameError as error:
                        if error.code not in {"not_connected", "not_ready", "wrong_server"}:
                            raise
                        last_error = error.code
                    else:
                        if status.get("ready") is True and status.get("alive") is True:
                            print(json.dumps({"结果": "连接就绪", **{
                                key: status[key] for key in ("username", "dimension", "pos", "server") if key in status
                            }}, ensure_ascii=False, indent=2))
                            return
                    await asyncio.sleep(0.5)
        except TimeoutError as error:
            detail = f"（{last_error}）" if last_error else ""
            raise RuntimeError(f"等待 Bot 就绪超时{detail}，请检查 Minecraft 端口或 API 日志") from error
        finally:
            await api.logout()


async def run_live(args, journal):
    goal_mob = args.goal_mob
    from_empty = args.from_empty
    lan = args.lan_port is not None
    practice = args.practice or lan
    hybrid = args.mode == "hybrid" and goal_mob is None
    if args.duration < 0:
        raise ValueError("场次时长不能小于零")
    if args.duration == 0 and not practice:
        raise ValueError("仅练习模式支持用 --duration 0 取消时限")
    settings = load_settings(args.env_file, hybrid=hybrid, lan=lan)
    bounds = dict(args.boundary)
    if not practice and "overworld" not in bounds:
        raise ValueError("计分模式需要已公布的主世界边界，私人练习可用 --practice")
    start = timestamp(args.start_at) if args.start_at else time.time()
    if start is None:
        raise ValueError("起点须为带时区的 ISO 8601 时间")
    if not practice and not args.start_at:
        raise ValueError("计分模式须提供 --start-at 裁判时间")
    if any(name not in SCORE_TABLE or not SCORE_TABLE[name]["条件"] for name in args.conditional):
        raise ValueError("条件进度须来自草案 v2 的条件计分表")
    advisor = Advisor.from_settings(settings, journal) if hybrid else None
    try:
        if lan:
            target = f"lan://{args.lan_host}:{args.lan_port}"
            username = lan_bot_name(args, settings)
        else:
            target, username, _ = game_credentials(settings)
        profile = {
            "目标": args.goal_item or args.goal_advancement,
            "接口": target, "角色": username,
            "边界": sorted((k, b.x, b.z, b.radius) for k, b in bounds.items()),
            "条件": sorted(args.conditional), "练习": practice,
        }
        if goal_mob:
            profile["击杀目标"] = goal_mob
        unavailable = dict(getattr(args, "unavailable_achievement", ()))
        if unavailable:
            profile["不可完成成就"] = unavailable
        if lan:
            profile["认证"] = args.lan_auth
        if from_empty:
            profile["空背包挖铁"] = True
        start, finish = await journal.open_run(start, args.duration, profile)
        while True:
            async with game_connection(args, settings) as api:
                runtime = Runtime(api, Observer(api), Probe(api, bounds, cube_batch=4), journal, advisor=advisor,
                                  goal=args.goal_item, advancement=args.goal_advancement, goal_mob=goal_mob,
                                  conditional=args.conditional, from_empty=from_empty,
                                  unavailable_achievements=unavailable,
                                  competition_route=not (args.goal_item or args.goal_advancement or goal_mob),
                                  logger=None if journal.live_log is not None else print)
                result = await runtime.run(start, finish)
            if not runtime.reconnect_requested or time.time() >= finish:
                print(f"{result}（场次 {journal.run_id}）" if journal.live_log is not None else result)
                return result
            await journal.event("自动重进", 原因=result)
    finally:
        if advisor:
            await advisor.close()


async def run_recorded_test(args):
    session = f"{args.command}-{time.time_ns()}"
    run_id = args.run_id or session
    folder = args.state_dir / "test-logs"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{session}.jsonl"
    with path.open("x", encoding="utf-8") as stream:
        print(f"测试日志 {path.resolve()}", flush=True)
        journal = Journal(args.state_dir / "runtime.sqlite3", run_id, live_log=LiveTestLog(stream, run_id))
        try:
            await journal.initialize()
            await journal.event("测试开始", 模式=args.mode, 目标=args.goal_item, 时限秒数=args.duration,
                                连接="局域网" if args.lan_port is not None else "官方 API")
            return await run_live(args, journal)
        except asyncio.CancelledError:
            journal.trace("测试中止", 原因="手动停止")
            raise
        except Exception as error:
            journal.trace("测试异常", 异常=type(error).__name__, 接口错误=getattr(error, "code", None))
            raise


async def main(args):
    if args.command == "check-connection":
        with lease(args.state_dir / "session.lock"):
            await check_connection(args)
        return 0

    if args.command == "demo":
        from .demo import run_demo
        outcome = await run_demo()
        print(json.dumps(outcome, ensure_ascii=False, indent=2))
        return 0 if outcome["结果"] == "目标完成" else 1

    if args.command in {"run", "mine-iron"}:
        with lease(args.state_dir / "session.lock"):
            if args.from_empty:
                result = await run_recorded_test(args)
                return 0 if result == "目标完成" else 1
            journal = Journal(args.state_dir / "runtime.sqlite3", args.run_id or "competition", live_log=print_live_event)
            await journal.initialize()
            await run_live(args, journal)
        return 0

    journal = Journal(args.state_dir / "runtime.sqlite3", args.run_id or "competition")
    await journal.initialize()
    if args.command == "report":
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
