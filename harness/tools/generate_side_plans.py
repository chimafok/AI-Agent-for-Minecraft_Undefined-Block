"""Generate shortcut plans for side-quest achievements using the qwen model.

Run offline while developing.  The model proposes `{items, action}` entries in
the same shape as task_graph.ADVANCEMENT_PLANS; this script only *collects*
candidates, it never installs them.  A human reviews and the plan is validated
by the existing unit tests before it is merged into task_graph.

Usage:
    python tools/generate_side_plans.py [--count 10] [--out candidates.json]
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from mcagent import advancements as adv
from mcagent import task_graph as tg
from mcagent.config import DEFAULT_ENV_FILE, load_env_file

# The action vocabulary the executor accepts, and the shape of a plan entry,
# are the only things we actually give the model to work with.
SYSTEM = """你是 Minecraft Agent 的开发者。任务：为成就补全「快捷路径计划」。

快捷路径的格式（JSON）：

    {"items": {"物品名": 数量, ...}, "action": "可选动作名"}

含义：
- items 是达成该成就还需要放进背包的东西（成品或原料都行）
- action 是达成条件要执行的动作（attack / use_item / window/act），
  如果只是「拥有某物」就省略

可用的合成配方（abstract 名）：
__RECIPES__

可采集的原料：
__GATHERED__

规则：
1. 只输出严格 JSON，形如 {{"minecraft:xxx": {{"items": {{...}}, "action": "..."}}}}
2. 不确定的成就直接跳过，不要编造不存在的物品
3. items 里的名字必须是 Minecraft 的物品 id（snake_case）
4. 不要输出解释文字
"""

USER_TEMPLATE = """请为下面这些成就生成快捷路径计划：

{achievements}
"""


def select_branches(limit):
    planned = set(tg.ADVANCEMENT_PLANS)
    picked = []
    for aid, meta in adv.ADVANCEMENTS.items():
        if aid in planned or meta.get("points", 0) <= 0:
            continue
        picked.append({"id": aid, "name": meta.get("name"),
                       "condition": meta.get("condition"),
                       "points": meta.get("points"),
                       "category": meta.get("category")})
    # Cheapest difficulty first: these are the ones worth automating early.
    picked.sort(key=lambda x: (x["points"], x["id"]))
    return picked[:limit]


def ask_model(branches):
    env = os.environ
    url = env["LLM_BASE_URL"].rstrip("/") + "/chat/completions"
    recipes = {name: {"inputs": spec.get("inputs", {}),
                      "output": spec.get("output", 1)}
               for name, spec in tg.RECIPES.items()}
    system = (SYSTEM
              .replace("__RECIPES__", json.dumps(recipes, ensure_ascii=False))
              .replace("__GATHERED__", json.dumps(sorted(tg.GATHER_BLOCKS),
                                                  ensure_ascii=False)))
    user = USER_TEMPLATE.format(
        achievements=json.dumps(branches, ensure_ascii=False, indent=1))
    payload = {
        "model": env["LLM_MODEL"],
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": 0.0,
        "max_tokens": 2048,
    }
    request = urllib.request.Request(
        url, json.dumps(payload).encode(),
        {"Authorization": "Bearer " + env["LLM_API_KEY"],
         "Content-Type": "application/json",
         "User-Agent": "mcagent-harness/1.0"},
        method="POST")
    with urllib.request.urlopen(request, timeout=120) as response:
        doc = json.loads(response.read().decode())
    return doc["choices"][0]["message"].get("content") or ""


def extract_json(text):
    start = text.find("{")
    while start != -1:
        depth, end = 0, None
        for index in range(start, len(text)):
            if text[index] == "{":
                depth += 1
            elif text[index] == "}":
                depth -= 1
                if depth == 0:
                    end = index + 1
                    break
        if end:
            try:
                return json.loads(text[start:end])
            except ValueError:
                pass
        start = text.find("{", start + 1)
    return {}


def executable(plan):
    """True when every required item can actually be obtained."""
    if not isinstance(plan, dict):
        return False
    items = plan.get("items")
    if items is None:
        return False
    if not isinstance(items, dict):
        return False
    for item in items:
        if item in tg.RECIPES:
            continue
        if item in tg.GATHER_BLOCKS:
            continue
        if item in tg.KILL_DROPS:
            continue
        return False          # unknown item: the plan cannot be driven
    action = plan.get("action")
    if action is not None and action not in ("attack", "use_item", "window/act"):
        return False
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--count", type=int, default=10)
    parser.add_argument("--out", default="candidates.json")
    args = parser.parse_args()

    load_env_file(DEFAULT_ENV_FILE)
    branches = select_branches(args.count)
    print(f"asking for {len(branches)} side-quest plans")
    raw = ask_model(branches)
    raw_plans = extract_json(raw)
    plans = {aid: plan for aid, plan in raw_plans.items() if executable(plan)}
    print(f"model returned {len(raw_plans)} plans, {len(plans)} executable")
    for aid, plan in list(plans.items())[:20]:
        print(f"  {aid}: {json.dumps(plan, ensure_ascii=False)[:110]}")
    with open(args.out, "w", encoding="utf-8") as handle:
        json.dump(plans, handle, ensure_ascii=False, indent=2)
    print(f"written to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
