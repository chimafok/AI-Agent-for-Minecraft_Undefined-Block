import argparse
import asyncio
import json
import math
import sqlite3
import time
from contextlib import asynccontextmanager
from pathlib import Path

from .api import GameClient, GameError
from .config import game_credentials, load_settings
from .journal import Journal, LiveTestLog, lease
from .lan import lan_bridge
from .model import Advisor
from .probe import Boundary, Probe
from .runtime import Runtime, SCORE_TABLE, timestamp
from .strategy import ROUTES
from .world import Observer, dimension_name


DIAMOND_TESTS = {"mine-diamond", "mine-diamond-boots"}
RECORDED_TESTS = DIAMOND_TESTS | {"mine-iron"}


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


def options(argv=None):
    parser = argparse.ArgumentParser(description="Minecraft 竞赛 Harness")
    parser.add_argument("--state-dir", type=Path, default=Path(".harness"), help="状态目录")
    parser.add_argument("--run-id", help="场次编号，相同编号继续原时间窗")
    parser.add_argument("--env-file", type=Path, help="游戏启动时读取的 .env，可用 Windows DPAPI 格式")
    parser.add_argument("--lan-port", type=int, help="聊天栏显示的 Java 版局域网游戏端口")
    parser.add_argument("--lan-host", default="127.0.0.1", help="局域网游戏主机地址，默认是本机")
    parser.add_argument("--mc-api-dir", type=Path, help="已安装依赖的 mc-agent-api 本地目录")
    parser.add_argument("--lan-auth", choices=["microsoft", "offline"], default="microsoft", help="Bot 的局域网认证方式")
    parser.add_argument("--lan-bot-name", default="HarnessBot", help="局域网缓存名称，离线模式下也是游戏角色名")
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
    diamond = sub.add_parser("mine-diamond", help="持续测试，确认钻石入包后结束")
    diamond.add_argument("--mode", choices=["rules", "hybrid"], default="hybrid", help="规划模式，默认启用模型")
    diamond.add_argument("--from-empty", action="store_true", help="首轮确认背包和装备为空后才开始")
    diamond.set_defaults(practice=True, goal_item="diamond", goal_advancement=None, duration=math.inf,
                         start_at=None, boundary=(), conditional=())
    boots = sub.add_parser("mine-diamond-boots", help="持续测试，确认钻石靴入包后结束")
    boots.add_argument("--mode", choices=["rules", "hybrid"], default="hybrid", help="规划模式，默认启用模型")
    boots.set_defaults(practice=True, goal_item="diamond_boots", goal_advancement=None, duration=math.inf,
                       start_at=None, boundary=(), conditional=())
    check = sub.add_parser("check-connection", help="确认 Bot 能进世界，只读取状态")
    check.add_argument("--timeout", type=int, default=120, help="等待 Bot 就绪的秒数")
    sub.add_parser("report", help="读取场次报告")
    export = sub.add_parser("export", help="导出 JSONL 日志")
    export.add_argument("output", type=Path, help="输出文件路径")
    return parser.parse_args(argv)


@asynccontextmanager
async def game_connection(args, settings):
    if args.lan_port is None:
        async with GameClient(*game_credentials(settings)) as api:
            yield api
    else:
        if not 1 <= args.lan_port <= 65535:
            raise ValueError("局域网端口须在 1 至 65535 之间")
        async with lan_bridge(args) as credentials:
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
    from_empty = args.command == "mine-iron"
    require_empty = args.command == "mine-diamond" and args.from_empty
    lan = args.lan_port is not None
    practice = args.practice or lan
    settings = load_settings(args.env_file, hybrid=args.mode == "hybrid", lan=lan)
    if args.duration <= 0:
        raise ValueError("场次时长须大于零")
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
    advisor = None
    if args.mode == "hybrid":
        token = settings["LLM_API_KEY"]
        if not token:
            raise ValueError("混合模式需要 LLM_API_KEY")
        advisor = Advisor(settings["LLM_BASE_URL"] or "https://api.nju-aia.com/v1",
                          token, settings["LLM_MODEL"] or "qwen3.6-35b-a3b", journal)
    try:
        if lan:
            target, username = f"lan://{args.lan_host}:{args.lan_port}", args.lan_bot_name
        else:
            target, username, _ = game_credentials(settings)
        profile = {
            "目标": args.goal_item or args.goal_advancement,
            "接口": target, "角色": username,
            "边界": sorted((k, b.x, b.z, b.radius) for k, b in bounds.items()),
            "条件": sorted(args.conditional), "练习": practice,
        }
        if lan:
            profile["认证"] = args.lan_auth
        if from_empty:
            profile["空背包挖铁"] = True
        if require_empty:
            profile["空背包挖钻石"] = True
        if math.isinf(args.duration):
            profile["无时限"] = True
        start, finish = await journal.open_run(start, args.duration, profile)
        async with game_connection(args, settings) as api:
            result = await Runtime(api, Observer(api), Probe(api, bounds, cube_batch=16 if lan else 4), journal, advisor=advisor,
                                   goal=args.goal_item, advancement=args.goal_advancement,
                                   conditional=args.conditional, from_empty=from_empty, require_empty=require_empty,
                                   buried_routes=lan,
                                   continuous_approach=args.command in DIAMOND_TESTS,
                                   logger=None if journal.live_log is not None else print).run(start, finish)
            print(f"{result}（场次 {journal.run_id}）" if journal.live_log is not None else result)
            return result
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
            duration = args.duration if math.isfinite(args.duration) else None
            await journal.event("测试开始", 模式=args.mode, 目标=args.goal_item, 时限秒数=duration,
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

    if args.command in RECORDED_TESTS:
        with lease(args.state_dir / "session.lock"):
            result = await run_recorded_test(args)
        return 0 if result == "目标完成" else 1

    journal = Journal(args.state_dir / "runtime.sqlite3", args.run_id or "competition")
    await journal.initialize()
    if args.command == "run":
        with lease(args.state_dir / "session.lock"):
            await run_live(args, journal)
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
