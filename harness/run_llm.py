"""Run the real Runner with LLM planning toward one concrete goal.

block_types is passed explicitly: find_blocks truncates by distance, so asking
for logs and stone in one query lets the nearby stone starve the distant trees.
One stage = one query type, which keeps the model's view honest.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcagent.api import MinecraftClient, MinecraftError, TransportError
from mcagent.config import load_env_file, DEFAULT_ENV_FILE
from mcagent.planner import OpenAIPlanner
from mcagent.runner import Runner
from mcagent.task_graph import WOOD_PREFIXES

STAGES = {
    "logs": {
        "types": [p + "_log" for p in WOOD_PREFIXES],
        "item": "wooden_pickaxe",
        "goal": ("从空背包开始：采集白桦原木，合成木板、木棍和工作台，"
                 "然后制作一把木镐并拿到手上。先做工作台再合成木镐。"),
    },
    "stone": {
        "types": ["stone", "andesite", "diorite", "granite"],
        "item": "stone_pickaxe",
        "goal": ("用已有的木镐采集圆石至少 3 个，放置工作台，"
                 "然后合成石镐并拿到手上。"),
    },
    "iron": {
        "types": ["iron_ore", "deepslate_iron_ore"],
        "item": "iron_ore",
        "goal": ("用石镐寻找并挖出铁矿石（iron_ore 或 deepslate_iron_ore）。"
                 "找不到就挖楼梯向下到 y=40 以下再找。注意安全，低血量先恢复。"),
    },
    "coal": {
        "types": ["coal_ore", "deepslate_coal_ore"],
        "item": "coal",
        "goal": "用石镐采集煤炭。",
    },
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=sorted(STAGES))
    parser.add_argument("--steps", type=int, default=60)
    parser.add_argument("--seconds", type=int, default=900)
    parser.add_argument("--log", default=None)
    opts = parser.parse_args()

    stage = STAGES[opts.stage]
    log_file = opts.log or f"llm-{opts.stage}.jsonl"

    load_env_file(DEFAULT_ENV_FILE)
    api = MinecraftClient(os.environ["MC_AGENT_API_URL"], timeout=90)

    last = None
    for attempt in range(3):
        try:
            api.login(os.environ["MC_AGENT_USERNAME"], os.environ["MC_AGENT_PASSWORD"])
            last = None
            break
        except (MinecraftError, TransportError) as exc:
            last = exc
            print("login retry", attempt + 1, getattr(exc, "code", type(exc).__name__),
                  flush=True)
            time.sleep(8)
    if last is not None:
        raise last

    api.ready(timeout_seconds=180)
    planner = OpenAIPlanner.from_env()
    runner = Runner(api, planner,
                    goal=stage["goal"],
                    goal_item=stage["item"],
                    max_steps=opts.steps,
                    max_seconds=opts.seconds,
                    block_types=stage["types"],
                    live=True,
                    log_file=log_file)
    try:
        outcome = runner.run()
        print(json.dumps({"outcome": outcome, "stage": opts.stage,
                          "log": log_file}, ensure_ascii=False))
    finally:
        api.close()


if __name__ == "__main__":
    main()
