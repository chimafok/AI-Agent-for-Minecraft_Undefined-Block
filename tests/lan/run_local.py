"""Run the full route in a fresh local world, or run the offline suite."""

import argparse
import asyncio
from contextlib import AsyncExitStack
import json
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from mc_harness.__main__ import game_connection
from mc_harness.achievement_rules import BLAZE, ENTER_END, FORTRESS, STRONGHOLD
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
CONDITIONAL = (FORTRESS, BLAZE, STRONGHOLD, ENTER_END)
REQUIRED = set(ROUTES) | set(CONDITIONAL) | {
    "minecraft:story/lava_bucket", "minecraft:story/form_obsidian",
    "minecraft:story/enter_the_nether", "minecraft:end/enter_end_gateway",
    "minecraft:end/find_end_city",
}


def options():
    parser = argparse.ArgumentParser(description="Minecraft 1.21.11 本機端對端測試")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--lan-port", type=int, metavar="PORT", help="本機遊戲連接埠")
    mode.add_argument("--offline", action="store_true", help="執行離線鐵鎬模擬及全部 unittest 回歸")
    parser.add_argument("--mc-api-dir", type=Path, help="默认使用项目的 .harness/mc-agent-api")
    parser.add_argument("--lan-auth", choices=("offline", "microsoft"), default="offline",
                        help="Bot 登入方式，預設使用離線角色")
    parser.add_argument("--lan-bot-name", help="離線模式預設為每次建立一個新角色名")
    parser.add_argument("--mode", choices=("rules", "hybrid"), default="rules", help="實機規劃模式")
    parser.add_argument("--env-file", type=Path, help="提供 LLM_API_KEY 等設定的 .env 檔案")
    parser.add_argument("--duration", type=int, default=8 * 3600, help="實機場次秒數，預設 8 小時")
    parser.add_argument("--connect-timeout", type=int, default=120, help="等待遊戲狀態就緒的秒數")
    args = parser.parse_args()
    if args.lan_port is not None and not 1 <= args.lan_port <= 65535:
        parser.error("--lan-port 須在 1 至 65535 之間")
    if args.duration <= 0 or args.connect_timeout <= 0:
        parser.error("--duration 和 --connect-timeout 須大於零")
    if args.offline and args.mode == "hybrid":
        parser.error("--mode hybrid 請搭配 --lan-port")
    args.lan_host = "127.0.0.1"
    args.state_dir = ROOT / ".harness" / "local-full-test"
    return args


async def fresh_spawn(api, timeout):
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


async def run_live(args):
    unique = uuid4().hex[:10]
    args.lan_bot_name = args.lan_bot_name or (f"Local{unique}" if args.lan_auth == "offline" else "HarnessBot")
    run_id = f"local-{unique}"
    directory = args.state_dir / run_id
    hybrid = args.mode == "hybrid"
    settings = load_settings(args.env_file, hybrid=hybrid, lan=True)
    with lease(args.state_dir / "session.lock"):
        directory.mkdir()
        print(f"本機測試 {run_id}，記錄保存在 {directory}", flush=True)
        with (directory / "live.jsonl").open("x", encoding="utf-8") as stream:
            journal = Journal(directory / "runtime.sqlite3", run_id, live_log=LiveTestLog(stream, run_id))
            await journal.initialize()
            try:
                async with AsyncExitStack() as stack:
                    advisor = Advisor.from_settings(settings, journal) if hybrid else None
                    if advisor is not None:
                        stack.push_async_callback(advisor.close)
                    api = await stack.enter_async_context(game_connection(args, settings))
                    try:
                        spawn = await fresh_spawn(api, args.connect_timeout)
                        profile = {"角色": args.lan_bot_name, "連接埠": args.lan_port, "空背包開局": True,
                                   "模式": args.mode, "練習": True, "條件": CONDITIONAL}
                        start, finish = await journal.open_run(time.time(), args.duration, profile)
                        await journal.event("測試空背包開局", 座標=spawn, **profile)
                        print(f"主世界空背包檢查通過，起點 {spawn}", flush=True)
                        outcome = await Runtime(api, Observer(api), Probe(api, cube_batch=4), journal,
                                                advisor=advisor, conditional=CONDITIONAL, competition_route=True,
                                                logger=None).run(start, finish)
                    finally:
                        if api.token:
                            try:
                                await api.logout()
                            except GameError as error:
                                await journal.event("注销结果未知", **error.log_fields())
            finally:
                report = await journal.report()
                (directory / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                                       encoding="utf-8")
                with (directory / "events.jsonl").open("x", encoding="utf-8") as events:
                    for row in await journal.export():
                        events.write(json.dumps(row, ensure_ascii=False) + "\n")

        missing = sorted(REQUIRED - {row["advancement"] for row in report["进度"]})
        checkpoint = await journal.achievement_checkpoint() or {}
        result = {"結束原因": outcome, "原始分": report["草案原始分"], "缺少成就": missing,
                  "已從下界返回": checkpoint.get("nether_returned", False),
                  "已記錄末地落點": bool(checkpoint.get("end_landing")), "最後階段": checkpoint.get("stage")}
        passed = (not missing and result["已從下界返回"] and result["已記錄末地落點"]
                  and result["最後階段"] == 13 and outcome == "时间到")
        result["驗收"] = "PASS" if passed else "未通過"
        (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if passed else 1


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
        print("已停止測試，請查看本輪日誌", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError) as error:
        print(f"測試失敗：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
