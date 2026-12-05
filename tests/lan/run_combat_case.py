"""Connect the production Runtime and wait for the LAN fixture to stage the player."""

import asyncio
import json
import sys
import time

from mc_harness.__main__ import game_connection, options
from mc_harness.config import load_settings
from mc_harness.journal import Journal, lease, print_live_event
from mc_harness.probe import Probe
from mc_harness.runtime import Runtime
from mc_harness.world import Observer


async def run(args):
    settings = load_settings(None, hybrid=False, lan=True)
    directory = args.state_dir
    with lease(directory / "session.lock"):
        journal = Journal(directory / "runtime.sqlite3", args.run_id, live_log=print_live_event)
        await journal.initialize()
        async with game_connection(args, settings) as api:
            await api.login()
            print("FIXTURE_CONNECTED", flush=True)
            if await asyncio.to_thread(sys.stdin.readline) != "go\n":
                return
            profile = {"目标": args.goal_item, "击杀目标": args.goal_mob, "角色": args.lan_bot_name, "练习": True}
            start = time.time()
            start, finish = await journal.open_run(start, args.duration, profile)
            await Runtime(api, Observer(api), Probe(api, cube_batch=4), journal, goal=args.goal_item,
                          goal_mob=args.goal_mob).run(start, finish)
        with (directory / "events.jsonl").open("x", encoding="utf-8") as output:
            for row in await journal.export():
                output.write(json.dumps(row, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    asyncio.run(run(options()))
