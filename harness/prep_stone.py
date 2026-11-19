"""Prepare a crafting table deterministically, then let the LLM make a stone pickaxe.

One session, two layers: the fixed sub-task (logs -> planks -> table) is cheap
and fully known, so it runs as plain code; the open-ended part (find stone, keep
safe, place, craft) goes to the model.
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from iron_agent import Bot, LOG_TYPES, STONE_TYPES
from mcagent.planner import OpenAIPlanner
from mcagent.runner import Runner


def main():
    steps = int(sys.argv[1]) if len(sys.argv) > 1 else 30
    seconds = int(sys.argv[2]) if len(sys.argv) > 2 else 600
    bot = Bot()
    counts = bot.counts()
    bot.log("start inventory:", json.dumps(counts, ensure_ascii=False))

    if not counts.get("crafting_table"):
        bot.log("--- deterministic prep: crafting table ---")
        planks = counts.get("birch_planks", 0)
        if planks < 4:
            if sum(counts.get(n, 0) for n in LOG_TYPES) < 1:
                bot.harvest(LOG_TYPES, "birch_log", 1, "log")
            bot.craft("birch_planks", 4)
        bot.craft("crafting_table", 1)
        counts = bot.counts()
        bot.log("after prep:", json.dumps(counts, ensure_ascii=False))

    if counts.get("crafting_table"):
        bot.log("placing table next to the bot")
        bot.place("crafting_table")

    bot.log("--- handing over to LLM: stone pickaxe ---")
    planner = OpenAIPlanner.from_env()
    runner = Runner(bot.c, planner,
                    goal=("用木镐采集至少 3 个圆石，放置工作台，"
                          "然后合成石镐并装备到手上。背包已有工作台和木棍。"),
                    goal_item="stone_pickaxe",
                    max_steps=steps,
                    max_seconds=seconds,
                    block_types=STONE_TYPES,
                    live=True,
                    log_file="llm-stone.jsonl")
    try:
        outcome = runner.run()
        print(json.dumps({"outcome": outcome, "log": "llm-stone.jsonl"}, ensure_ascii=False))
    finally:
        bot.c.close()


if __name__ == "__main__":
    main()
