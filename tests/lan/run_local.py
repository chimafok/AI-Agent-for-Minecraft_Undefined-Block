"""Run or resume the full route in a local world, or run the offline suite."""

import argparse
import asyncio
from contextlib import AsyncExitStack
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4

from mc_harness.__main__ import game_connection
from mc_harness.achievement_rules import (ANCIENT, BASTION, BASTION_LOOT, BLAZE, FORTRESS, NETHER_BIOMES,
                                          NETHERITE_ARMOR, NETHERITE_HOE, OVERWORLD_REQUIRED, WITHER_SKULL)
from mc_harness.api import GameError
from mc_harness.config import load_settings
from mc_harness.demo import run_demo
from mc_harness.inventory import count_items
from mc_harness.journal import Journal, LiveTestLog, lease
from mc_harness.model import Advisor
from mc_harness.probe import Probe
from mc_harness.runtime import Runtime
from mc_harness.strategy import ROUTES
from mc_harness.world import Observer, dimension_name


ROOT = Path(__file__).resolve().parents[2]
CONDITIONAL = (FORTRESS, BLAZE, BASTION, BASTION_LOOT, NETHERITE_ARMOR, NETHERITE_HOE,
               NETHER_BIOMES, WITHER_SKULL)
REQUIRED = set(ROUTES) | OVERWORLD_REQUIRED | {
    "minecraft:story/lava_bucket", "minecraft:story/form_obsidian", "minecraft:story/enter_the_nether",
    ANCIENT, NETHERITE_ARMOR,
}


def options(argv=None):
    parser = argparse.ArgumentParser(description="Minecraft 1.21.11 本機端對端測試")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--lan-port", type=int, metavar="PORT", help="本機遊戲連接埠")
    mode.add_argument("--offline", action="store_true", help="執行離線鐵鎬模擬及全部 unittest 回歸")
    parser.add_argument("--run-id", default="local-full", help="測試場次編號，相同編號續跑，預設 local-full")
    parser.add_argument("--mc-api-dir", type=Path, help="默认使用项目的 .harness/mc-agent-api")
    parser.add_argument("--lan-auth", choices=("offline", "microsoft"), help="新場次預設使用離線角色")
    parser.add_argument("--lan-bot-name", help="未指定時，新場次建立離線角色，續跑沿用原角色")
    parser.add_argument("--mode", choices=("rules", "hybrid"), help="新場次預設使用 rules")
    parser.add_argument("--env-file", type=Path, help="提供 LLM_API_KEY 等設定的 .env 檔案")
    parser.add_argument("--duration", type=int, help="場次秒數，新場次預設不限時，0 也可解除舊場次時限")
    parser.add_argument("--connect-timeout", type=int, default=120, help="等待遊戲狀態就緒的秒數")
    args = parser.parse_args(argv)
    if args.lan_port is not None and not 1 <= args.lan_port <= 65535:
        parser.error("--lan-port 須在 1 至 65535 之間")
    if args.duration is not None and args.duration < 0:
        parser.error("--duration 須大於或等於零")
    if args.connect_timeout <= 0:
        parser.error("--connect-timeout 須大於零")
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", args.run_id):
        parser.error("--run-id 須為 1 至 64 個小寫英文字母、數字、連字號或底線，並以字母或數字開頭")
    if args.offline and args.mode == "hybrid":
        parser.error("--mode hybrid 請搭配 --lan-port")
    args.lan_host = "127.0.0.1"
    args.state_dir = ROOT / ".harness" / "local-full-test"
    return args


async def wait_for_spawn(api, timeout):
    await api.login()
    try:
        async with asyncio.timeout(timeout):
            while True:
                try:
                    status = await api.observe("status")
                    if status.get("ready") and status.get("alive"):
                        progress = await api.observe("advancements", {"status": "completed", "include_recipes": False})
                        if progress.get("ready") is True:
                            break
                except GameError as error:
                    if error.code not in {"not_connected", "not_ready", "wrong_server"}:
                        raise
                await asyncio.sleep(0.5)
    except TimeoutError as error:
        raise RuntimeError("等候本機世界或成就資料就緒逾時，請檢查 LAN 連接埠及登入方式") from error
    return status, progress


async def check_fresh_spawn(api, status, progress):
    if dimension_name(status.get("dimension")) != "overworld":
        raise ValueError("請在主世界開局")
    if status.get("gamemode") != "survival":
        raise ValueError("請使用生存模式開局")
    inventory = await api.observe("inventory")
    if (count_items(inventory) or inventory.get("held") or inventory.get("offhand")
            or any((inventory.get("armor") or {}).values())):
        raise ValueError("開局背包、主副手及護甲欄必須清空")
    completed = {row.get("id") for row in progress.get("advancements", ()) if row.get("status") == "completed"}
    if previous := sorted(REQUIRED & completed):
        raise ValueError("測試角色已完成目標成就，請使用新世界或新角色。" + ", ".join(previous))
    return status.get("pos")


def configure_bot(args, profile):
    for name, key, default in (
        ("mode", "模式", "rules"), ("lan_auth", "認證", "offline"), ("lan_bot_name", "角色", None)
    ):
        saved = profile.get(key)
        requested = getattr(args, name)
        if saved is not None and requested is not None and requested != saved:
            raise ValueError(f"{key}與原場次不符，請沿用 {saved} 或使用新的 --run-id")
        setattr(args, name, saved or requested or default)
    if args.lan_bot_name is None:
        args.lan_bot_name = f"Local{uuid4().hex[:10]}" if args.lan_auth == "offline" else "HarnessBot"


async def resume_route(journal, last_activity, port):
    paused = max(0, time.time() - last_activity)
    checkpoint = await journal.achievement_checkpoint() or {}
    # Pause the route's search budgets. Game-world cooldowns still use real time.
    for field in ("nether_started", "pearl_search_started", "stronghold_started", "end_started"):
        if field in checkpoint:
            checkpoint[field] += paused
    work = checkpoint.get("overworld_work", {})
    if "until" in checkpoint.get("nether_work", {}):
        checkpoint["nether_work"]["until"] += paused
    if "round" in work:
        work["round"]["until"] += paused
    if "idle_until" in work:
        work["idle_until"] += paused
    if checkpoint:
        await journal.event("成就路线检查点", state=checkpoint)
    await journal.event("本機測試續跑", 連接埠=port, 最後階段=checkpoint.get("stage"))


def route_completed(checkpoint):
    return checkpoint.get("stage") == 13 and bool(checkpoint.get("nether_returned"))


def missing_achievements(report):
    return sorted(REQUIRED - {row["advancement"] for row in report["进度"]})


def write_snapshot(path, contents):
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as stream:
        stream.writelines(contents)
    temporary.replace(path)


async def write_reports(directory, journal, outcome):
    report = await journal.report()
    checkpoint = await journal.achievement_checkpoint() or {}
    missing = missing_achievements(report)
    passed = outcome in {"目标完成", "时间到"} and not missing and route_completed(checkpoint)
    result = {"結束原因": outcome, "原始分": report["草案原始分"], "缺少成就": missing,
              "已從下界返回": checkpoint.get("nether_returned", False),
              "最後階段": checkpoint.get("stage"),
              "驗收": "PASS" if passed else "已暫停" if outcome == "手動停止" else "未通過"}
    write_snapshot(directory / "report.json", (json.dumps(report, ensure_ascii=False, indent=2) + "\n",))
    write_snapshot(directory / "events.jsonl", (json.dumps(row, ensure_ascii=False) + "\n"
                                              for row in await journal.export()))
    write_snapshot(directory / "result.json", (json.dumps(result, ensure_ascii=False, indent=2) + "\n",))
    return result


async def run_live(args):
    run_id = args.run_id
    directory = args.state_dir / run_id
    with lease(args.state_dir / "session.lock"):
        directory.mkdir(exist_ok=True)
        print(f"本機測試 {run_id}，記錄保存在 {directory}", flush=True)
        result_path = directory / "result.json"
        if result_path.is_file():
            previous_result = json.loads(result_path.read_text(encoding="utf-8"))
            if previous_result["驗收"] == "PASS":
                print(json.dumps(previous_result, ensure_ascii=False, indent=2))
                return 0

        with (directory / "live.jsonl").open("a", encoding="utf-8") as stream:
            journal = Journal(directory / "runtime.sqlite3", run_id, live_log=LiveTestLog(stream, run_id))
            await journal.initialize()
            saved = await journal.run_configuration()
            if saved:
                start, finish, profile, last_activity = saved
            else:
                profile = {}
            configure_bot(args, profile)
            if saved and finish <= time.time() and args.duration != 0:
                raise ValueError("原場次已到時，可加 --duration 0 以原進度繼續")
            hybrid = args.mode == "hybrid"
            settings = load_settings(args.env_file, hybrid=hybrid, lan=True)
            outcome = "執行失敗"

            async def route_finished(checkpoint, completed):
                return (route_completed(checkpoint) and REQUIRED <= completed
                        and not missing_achievements(await journal.report()))

            try:
                async with AsyncExitStack() as stack:
                    advisor = Advisor.from_settings(settings, journal) if hybrid else None
                    if advisor is not None:
                        stack.push_async_callback(advisor.close)
                    api = await stack.enter_async_context(game_connection(args, settings))
                    try:
                        status, progress = await wait_for_spawn(api, args.connect_timeout)
                        if saved:
                            if args.duration == 0:
                                start, finish = await journal.open_run(start, 0, profile)
                            await resume_route(journal, last_activity, args.lan_port)
                            print(f"沿用角色 {args.lan_bot_name}，從場次 {run_id} 的檢查點續跑", flush=True)
                        else:
                            spawn = await check_fresh_spawn(api, status, progress)
                            profile = {"角色": args.lan_bot_name, "連接埠": args.lan_port, "空背包開局": True,
                                       "模式": args.mode, "認證": args.lan_auth, "練習": True, "條件": CONDITIONAL}
                            start, finish = await journal.open_run(time.time(), args.duration or 0, profile)
                            await journal.event("測試空背包開局", 座標=spawn, **profile)
                            print(f"主世界空背包檢查通過，起點 {spawn}", flush=True)
                        outcome = await Runtime(api, Observer(api), Probe(api, cube_batch=4), journal,
                                                advisor=advisor, conditional=CONDITIONAL, competition_route=True,
                                                logger=None).run(start, finish, route_finished=route_finished)
                    finally:
                        if api.token:
                            try:
                                await api.logout()
                            except GameError as error:
                                await journal.event("注销结果未知", **error.log_fields())
            except asyncio.CancelledError:
                outcome = "手動停止"
                raise
            finally:
                result = await write_reports(directory, journal, outcome)

        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["驗收"] == "PASS" else 1


def main():
    args = options()
    if args.offline:
        demo = asyncio.run(run_demo())
        print(json.dumps(demo, ensure_ascii=False, indent=2), flush=True)
        tests = subprocess.run([sys.executable, "-X", "utf8", "-m", "unittest", "discover", "-s", "tests", "-v"], cwd=ROOT)
        return tests.returncode or int(demo["结果"] != "目标完成" or demo["铁镐"] < 1)
    try:
        return asyncio.run(run_live(args))
    except KeyboardInterrupt:
        print("已暫停測試，重跑同一條指令可續跑", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError) as error:
        print(f"測試失敗：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
