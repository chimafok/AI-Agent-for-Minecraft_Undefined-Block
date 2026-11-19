"""LLM planner: JSON-only tool decisions, bounded context and no code execution.

Member B owns this file.  The prompt is built from three sources:

* static rules (what the agent may and may not do),
* the observation the Runner passes in (member A's normalized world),
* a *strategy hint* computed locally by ``strategy``/``task_graph`` so the model
  does not have to re-derive recipes or re-rank candidates on every step.

``HybridPlanner`` answers routine steps deterministically and only spends a model
call when the situation is genuinely open-ended.
"""
from __future__ import annotations

import json
import math
import os
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from . import advancements, escape, strategy
from . import task_graph as tg
from .api import validate_action

SYSTEM = """你是 Minecraft Java 1.21.11 自主 Agent 的决策模块。目标由用户提供。
仅通过赛事公开 API 观察世界；禁止地图透视、服务器命令、人工代打或猜测坐标。
每轮只返回一个严格 JSON 对象：{"reason":"简短理由","action":"动作名","args":{}}。

输入观察在 world 中：world.status、world.inventory（items 槽位明细、counts 物品总数、
empty_slots 空格数）、world.blocks、world.entities、world.events、world.advancements、
world.candidates；goal、step、recent、known_positions 在外层。

world.candidates 是已按距离、风险和优先级排序的目标候选，字段：
kind（block/entity）、name、pos、distance、score（越小越优先）、risk、
move_to（可直接作为 move_to 的 args）、dig（可直接作为 dig 的 args）、source。
优先直接使用候选里现成的 move_to / dig 参数，不要再自己编坐标。

观察：status {}, inventory {}, find_blocks {"types":["oak_log"],"radius":32,"limit":5},
get_block {"pos":[x,y,z]}, get_entities {"radius":24}, advancements {"status":"completed"},
events {}, window/view {"target":{"pos":[x,y,z]}}。
动作：move_to {"pos":[x,y,z],"range":2}, dig {"pos":[x,y,z],"collect":true},
craft {"item":"crafting_table","count":1}, place {"item":"crafting_table"},
interact {"pos":[x,y,z]}, use_item {"item":"bread"}, equip {"item":"wooden_pickaxe","slot":"hand"},
window/act {"target":{"pos":[x,y,z]},"ops":[{"op":"take","from":"output","count":1}]},
attack {"entity_id":123}, shoot {"entity_id":123,"weapon":"bow"},
posture {"sneak":true}, wait {"seconds":1}（wait 是本地 harness 操作）。

先考虑健康、饥饿、危险地形、虚空边界、背包容量。遇到失败先看返回 error。
一个时刻只能执行一个状态改变动作。坐标和实体 id 只能从工具观察取得。
move_to 和 dig 的坐标必须来自 world.candidates 或 known_positions；自行推算的新坐标
会被执行层以 ungrounded_target 拒绝。需要逃跑时，从候选里挑一个离怪物最远的已观察
方块走过去，不要凭空计算"往哪个方向跑多远"。
行动前必须核对 world.inventory.counts：背包里没有的物品不要尝试 place 或 craft，
缺少材料时先采集或合成；只有观察到的候选才能作为 dig/move_to 的目标。
移动被卡住时的处理顺序：先挖掉正前方挡路的方块开路，再用背包里的方块在脚下垫高
爬上坡/脱出坑洞，两者都无效才更换目标，不要反复发送同一个被拒绝的动作。
若本轮的策略提示已经给出明确的下一步（材料清单、候选坐标），直接执行它，
不要推翻；只有提示缺失、失败、或出现新危险时才重新规划。
不能把推测当成已完成进度；不能声称没有观察到的 Advancement 已完成。
禁用 markdown 代码块。
输出必须以一个完整的 JSON 对象结尾（{"reason":...,"action":...,"args":{...}} 或 {"steps":[...]}）；
如果本次思考让你接近输出上限，立刻停止思考并输出这个 JSON，不要写解释。"""


# The planner may answer with a short plan instead of one action: executing a
# few steps while the model thinks about the next batch is the whole point of
# the pipeline.  Format: {"steps": [{"action": ..., "args": {...}}, ...]}.
MULTI_STEP_NOTE = ("You may answer with {\"steps\": [{action, args}, ...]} to queue up "
                   "to four actions, or with a single {action, args} object as before.\n\n")

# Four-layer decision frame: detect -> pre-compute -> filter -> execute.
LAYER_NOTE = ("思考分四层, 同层并行:\n"
              "L1 检测: 状态/安全/资源/物品栏/上一步执行结果\n"
              "L2 预计算: 行为预输入(候选动作), 资源预计算(还缺什么), 完成链路(距离目标还差几步)\n"
              "L3 筛选: 从 L2 的候选里按安全>收益>成本排序, 选出要执行的动作\n"
              "L4 执行: 动作发出前再看一眼安全(脚下液体/怪/血); 危险则打断并重新规划\n"
              "输出只写最终选出的动作(或 steps), 不要输出分层过程.\n\n")


# The planner can ask the perception layer (member A) for exactly the evidence
# it needs instead of accepting whatever the fixed observation happened to
# include.  The runner executes these probes before the action.
ON_DEMAND_NOTE = ("观察只含有限的地形方块. 需要别的证据时, 在 JSON 里附带 "
                  "\"observations\": [{\"endpoint\": \"find_blocks\", \"args\": {\"types\":[...], "
                  "\"radius\":32, \"limit\":8}}, {\"endpoint\": \"get_block\", \"args\": {\"pos\":[x,y,z]}}], "
                  "runner 会先让 A 查这些, 再执行动作.\n\n")



def decode_decision(text):
    """Parse one JSON decision out of the model reply."""
    text = text.strip()
    fence = chr(96) * 3
    if text.startswith(fence):
        parts = text.splitlines()
        if parts and parts[0].startswith(fence):
            parts = parts[1:]
        if parts and parts[-1].strip() == fence:
            parts = parts[:-1]
        text = "\n".join(parts)
    dec = json.JSONDecoder()
    doc = None
    attempts = [text]
    # Thinking models like to wrap the JSON in prose.  Try the raw text first,
    # then every brace that could start a decision, keeping the one that looks
    # like an action.
    positions = [i for i, ch in enumerate(text) if ch == "{"]
    for start in positions:
        attempts.append(text[start:])
    for candidate in attempts:
        try:
            parsed, _ = dec.raw_decode(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict) and isinstance(parsed.get("action"), str):
            doc = parsed
            break
        if doc is None and isinstance(parsed, dict):
            doc = parsed
    if doc is None:
        raise ValueError("model did not return JSON")
    if not isinstance(doc, dict):
        raise ValueError("model response must be an object")
    if isinstance(doc.get("steps"), list) and doc["steps"]:
        steps = []
        for entry in doc["steps"][:4]:
            if not isinstance(entry, dict) or not isinstance(entry.get("action"), str):
                continue
            steps.append({"reason": str(entry.get("reason", ""))[:200],
                          "action": entry["action"],
                          "args": entry.get("args") or {}})
        if steps:
            return {"reason": str(doc.get("reason", ""))[:200] or "queued plan",
                    "action": "batch", "args": {"steps": steps}}
    action, args = doc.get("action"), doc.get("args", {})
    if not isinstance(action, str):
        raise ValueError("missing action")
    validate_action(action, args)
    if action in {"connect", "disconnect", "chat", "stop"}:
        raise ValueError("administrative commands are not delegated to the LLM")
    out = {"reason": str(doc.get("reason", ""))[:400], "action": action, "args": args}
    # Observations A was asked for on the way to this decision must survive
    # decoding; the runner records them as normal observation data.
    observations = doc.get("observations")
    if isinstance(observations, list) and observations:
        out["observations"] = observations
    return out


_GOAL_CHAINS = {
    "diamond": (("钻镐", "diamond_pickaxe"), ("铁镐", "iron_pickaxe"),
                ("铁锭", "iron_ingot"), ("熔炉", "furnace"),
                ("石镐", "stone_pickaxe"), ("木镐", "wooden_pickaxe")),
    "diamond_pickaxe": (("钻镐", "diamond_pickaxe"), ("铁镐", "iron_pickaxe"),
                        ("铁锭", "iron_ingot"), ("石镐", "stone_pickaxe"),
                        ("木镐", "wooden_pickaxe")),
    "iron_ingot": (("铁锭", "iron_ingot"), ("熔炉", "furnace"),
                   ("石镐", "stone_pickaxe"), ("木镐", "wooden_pickaxe")),
}


def _goal_item_of(observation):
    world = (observation or {}).get("world") or {}
    return world.get("goal_item") or (observation or {}).get("goal_item")


def _goal_chain(counts, goal_item):
    """Human-readable 'closest missing step' toward the goal item.

    Later steps supersede earlier ones: once the smelted product is in the bag,
    the furnace and the ore that fed it are no longer missing.
    """
    chain = _GOAL_CHAINS.get(goal_item)
    if not chain:
        return ""
    superseded = set()
    if counts.get("iron_ingot") or counts.get("iron_pickaxe"):
        superseded |= {"furnace", "iron_ore", "deepslate_iron_ore"}
    if counts.get("iron_pickaxe") or counts.get("diamond_pickaxe"):
        superseded |= {"stone_pickaxe", "cobblestone", "wooden_pickaxe", "oak_log"}
    missing = [label for label, name in chain
               if not counts.get(name) and name not in superseded]
    if not missing:
        return f"已具备通向 {goal_item} 的全部前置"
    return " → ".join(reversed(missing[:4])) + f" → {goal_item}"


def strategy_hint(observation):
    """Compact, human-readable strategy block appended to the model input."""
    world = (observation or {}).get("world") or {}
    counts = (world.get("inventory") or {}).get("counts") or {}
    info = strategy.describe(world)
    lines = ["# 本轮策略提示（本地确定性计算，非模型推测）"]
    goal = str((observation or {}).get("goal") or "").split("。")[0][:120]
    if goal:
        lines.append(f"- 当前目标：{goal}")
    # What the goal chain still needs, so the model works toward the objective
    # instead of whatever milestone the generic planner suggests.
    goal_item = (observation or {}).get("goal_item") or _goal_item_of(observation)
    if goal_item:
        chain = _goal_chain(counts, goal_item)
        if chain:
            lines.append(f"- 目标缺口：{chain}")
    # Depth guidance: a diamond goal is unreachable without descending.
    if goal_item in ("diamond", "diamond_pickaxe"):
        pos = (world.get("status") or {}).get("pos")
        if isinstance(pos, list) and len(pos) == 3 and pos[1] > 16:
            lines.append(f"- 当前 y={int(pos[1])}，钻石矿在 y<16：这一阶段的核心任务是"
                         f"**垂直往下挖**（dig 正下方 y-1），不要横向挖石头、不要挖铁矿")
            lines.append("- 往下挖时若下方是岩浆/水/洞穴，换一格继续；遇到怪先横向挖开绕过去")
    lines.append(f"- 危险等级：{info['danger']}（0 安全，2 应停止任务，3 立即脱离）")
    if info.get("threats"):
        lines.append("- 附近敌对目标（按距离）：")
        for threat in info["threats"]:
            lines.append(f"  · {threat['name']}（{threat['class']}）距离 {threat['dist']}")
        lines.append("  规则：怪进入 10 格就脱离任务逃跑，跑到 16 格外；")
        lines.append("  骷髅是远程，跑不掉，必须挖三填一（挖脚下三格再封顶）；")
        lines.append("  苦力怕后撤至少 16 格，近战怪跑开 32 格即甩脱。")
    objective = info.get("objective") or ""
    if objective.endswith("kill_a_mob"):
        lines.append("- 当前任务是击杀类：只有【32 格内正好一只】【近战类型】【自己血量健康】"
                     "三个条件同时满足才动手；出现骷髅、苦力怕或第二只怪就先避开。")
    if info.get("sword"):
        lines.append(f"- 当前武器：{info['sword']}")
    else:
        lines.append("- 当前没有武器：遇近战怪优先脱离，不要站着对拼。")
    lines.append(f"- 下一里程碑：{info['next_milestone']}")
    plan = tg.plan_next(counts)
    if plan:
        lines.append(f"- 材料计划：{tg.describe_plan(plan)}")
        if plan.get("blocked"):
            lines.append("- 缺少工具：" + ", ".join(plan["blocked"]))
    candidates = (world.get("candidates") or [])[:5]
    if candidates:
        lines.append("- 优先候选：")
        for cand in candidates:
            lines.append(f"  · {cand.get('kind')} {cand.get('name')} "
                         f"距离 {cand.get('distance')} 分数 {cand.get('score')} "
                         f"风险 {cand.get('risk')}")
    done = advancements.completed_from_world(world)
    targets = advancements.next_targets(done, limit=3)
    if targets:
        lines.append("- 值得尝试的 Advancement（按分值排序）：")
        lines.extend("  " + line for line in advancements.describe_candidates(targets))
    meta = advancements.rules_metadata()
    lines.append(f"- 计分规则：{meta['rules_version']}，难度 1/2/3/4/5 对应 "
                 f"5/15/30/60/100 分；[conditional] 表示取决于岛屿特征，"
                 f"标记不计分的条目不要追。")
    return "\n".join(lines)


class StrategyPlanner:
    """Deterministic policy: answers routine steps without touching the model.

    When an API client is attached, a stuck step is first handled by the
    emergency escape probe (``mcagent.escape``): it reads the seven blocks
    around the bot and digs the face that actually opens the trap.
    """

    def __init__(self, goal=None, api=None, goal_item=None):
        self.goal = goal
        self.api = api
        self.goal_item = goal_item

    def decide(self, observation):
        # `recent` and `known_positions` live at the top of the observation,
        # not inside `world`; the strategy needs them to notice a failed move.
        world = dict((observation or {}).get("world") or {})
        ledger = (world or {}).get("ledger")
        if ledger:
            # Restore the evidence the runtime keeps out of the model prompt so
            # rank_targets can verify candidates instead of returning nothing.
            world["observations"] = ledger
        world["recent"] = (observation or {}).get("recent") or []
        world["known_positions"] = (observation or {}).get("known_positions") or []
        world.setdefault("goal", (observation or {}).get("goal"))
        world.setdefault("step", (observation or {}).get("step"))
        trapped = (strategy._last_error_code(world) in strategy.TRAPPED_CODES
                   or strategy._stuck_moves(world))
        # Let the strategy answer first: its trap handling digs toward the
        # current goal, which is what "stuck" should resolve to.  The blind
        # rescue probe (any direction) is only a last resort -- running it
        # first is how the bot ended up digging away from its target.
        decision = strategy.decide(world, goal=self.goal,
                                   goal_item=self.goal_item)
        if decision is None and trapped and self.api is not None:
            decision, diagnosis = escape.rescue_decision(self.api, strategy._pos(world))
            if decision is not None:
                decision = dict(decision)
                decision["reason"] = "[rescue] " + str(decision.get("reason", ""))
                self.last_diagnosis = diagnosis
                decision = self._attach_evidence(decision)
                return decode_decision(json.dumps(decision, ensure_ascii=False))
        if decision is None:
            raise RuntimeError("strategy has no deterministic answer for this step")
        decision = dict(decision)
        decision["reason"] = "[strategy] " + str(decision.get("reason", ""))
        decision = self._attach_evidence(decision)
        return decode_decision(json.dumps(decision, ensure_ascii=False))

    def _attach_evidence(self, decision):
        """Ask member A to LOOK at the cell, then hand the observation back.

        The strategy computes cells (underfoot, overhead, a step sideways) that
        the periodic observation cannot cover.  Rather than invent a private
        proof format for C to validate, we do what a brain does with eyes: ask
        A for one more look and record the answer as ordinary observation data.
        The coordinate is then grounded exactly like every other target, and the
        executor needs no special case.

        The observation is attached under ``observations``; the runner records
        it into the world ledger before acting.
        """
        if self.api is None:
            return decision
        args = decision.get("args")
        if not isinstance(args, dict):
            return decision
        pos = args.get("pos")
        if not (isinstance(pos, list) and len(pos) == 3):
            return decision
        cell = [math.floor(v) for v in pos]
        try:
            result = self.api.observe("get_block", {"pos": cell})
        except (RuntimeError, OSError, ValueError):
            return decision
        if not isinstance(result, dict):
            return decision
        decision.setdefault("observations", []).append(
            {"endpoint": "get_block", "args": {"pos": cell},
             "result": result})
        return decision


class HybridPlanner:
    """Try the deterministic policy first; fall back to the model when it abstains."""

    def __init__(self, model_planner, policy=None):
        self.model_planner = model_planner
        self.policy = policy or StrategyPlanner()

    def decide(self, observation):
        try:
            return self.policy.decide(observation)
        except RuntimeError:
            return self.model_planner.decide(observation)


class OpenAIPlanner:
    def __init__(self, base_url, api_key, model, *, timeout=90, enable_thinking=False):
        if not api_key or not model:
            raise ValueError("LLM_API_KEY and LLM_MODEL are required")
        self.endpoint = (base_url.rstrip("/") if base_url.rstrip("/").endswith("/chat/completions")
                         else base_url.rstrip("/") + "/chat/completions")
        self.api_key, self.model = api_key, model
        self.timeout, self.enable_thinking = timeout, enable_thinking

    @classmethod
    def from_env(cls):
        """Build the model client from the environment.

        ``LLM_ENABLE_THINKING=1`` shows the model reasoning and gives it a much
        longer timeout, because thinking models can spend minutes before the
        first token of the answer.

        Hybrid behaviour lives in ``RuntimePlanner`` (runner side), which owns
        the model client and falls back to the deterministic skill, so this
        returns the raw client and nothing wraps it twice.
        """
        thinking = os.environ.get("LLM_ENABLE_THINKING", "0") == "1"
        return cls(os.environ.get("LLM_BASE_URL", "https://api.nju-aia.com/v1"),
                   os.environ["LLM_API_KEY"], os.environ["LLM_MODEL"],
                   timeout=600 if thinking else 90,
                   enable_thinking=thinking)

    def build_messages(self, observation):
        """System carries rules + strategy hint; the user turn is the raw observation.

        Keeping ``messages[1]`` as pure observation JSON preserves the contract the
        existing harness tests assert on.
        """
        hint = strategy_hint(observation)
        return [
            {"role": "system", "content": SYSTEM + "\n\n" + MULTI_STEP_NOTE + ON_DEMAND_NOTE + LAYER_NOTE + hint},
            {"role": "user", "content": json.dumps(observation, ensure_ascii=False)},
        ]

    def decide(self, observation, attempts=3):
        """Ask the model for one decision, retrying transient format failures.

        A small model occasionally emits prose or a truncated object; that is a
        transport-level hiccup, not a reason to abort the whole run.
        """
        last = None
        for attempt in range(attempts):
            try:
                return self._decide_once(observation)
            except RuntimeError as exc:
                last = exc
                message = str(exc)
                if "invalid LLM response" not in message and "empty completion" not in message:
                    raise
                if attempt + 1 < attempts:
                    time.sleep(1)
        raise last

    def _decide_once(self, observation):
        # Thinking models spend most of the budget inside reasoning_content, so
        # the token ceiling has to be generous or `content` comes back empty.
        # Reasoning models spend most of a small budget on hidden thinking and
        # return an empty content, which reads as an invalid response.  Keep a
        # generous ceiling for both modes.
        max_tokens = 16384 if self.enable_thinking else 8192
        payload = {
            "model": self.model, "temperature": 0.1, "max_tokens": max_tokens,
            "messages": self.build_messages(observation),
        }
        if self.enable_thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": True}
        req = Request(self.endpoint, data=json.dumps(payload, ensure_ascii=False).encode(),
                      headers={"Authorization": "Bearer " + self.api_key,
                               "Content-Type": "application/json",
                               "User-Agent": "mcagent-harness/1.0"}, method="POST")
        try:
            with urlopen(req, timeout=self.timeout) as response:
                raw = json.loads(response.read().decode())
        except HTTPError as exc:
            body = exc.read().decode(errors="replace")[:500]
            if exc.code == 429:
                raise RuntimeError(f"LLM rate limited (429): {body}") from exc
            if 500 <= exc.code < 600:
                raise RuntimeError(f"LLM server error ({exc.code}): {body}") from exc
            raise RuntimeError(f"LLM HTTP {exc.code}: {body}") from exc
        except (URLError, OSError, ValueError) as exc:
            if self.enable_thinking:
                # Thinking ran past the timeout or ate the whole budget.  Drop
                # back to a plain completion so the run still makes progress.
                print(json.dumps({"type": "thinking_fallback",
                                  "why": type(exc).__name__}, ensure_ascii=False),
                      flush=True)
                self.enable_thinking = False
                return self._decide_once(observation)
            raise RuntimeError(f"LLM API unavailable: {exc}") from exc
        try:
            message = raw["choices"][0]["message"]
            content = message.get("content") or ""
            if isinstance(content, list):
                content = "".join(x.get("text", "") for x in content if isinstance(x, dict))
            reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
            if reasoning:
                # Show the model's reasoning in the live stream; it is never
                # treated as a decision, only as commentary.
                # The terminal view only needs the gist of the reasoning.
                full = str(reasoning).strip()
                snippet = full
                for marker in ("\n\n", "。", ". "):
                    idx = full.find(marker)
                    if 40 <= idx <= 160:
                        snippet = full[:idx + len(marker)]
                        break
                if len(snippet) > 180:
                    snippet = snippet[:180] + "…"
                print(json.dumps({"type": "thinking",
                                  "chars": len(full),
                                  "text": snippet}, ensure_ascii=False), flush=True)
            if not str(content).strip():
                # Some thinking endpoints put the answer after the reasoning or
                # return an empty content when the budget ran out.
                if reasoning and "{" in str(reasoning):
                    content = str(reasoning)
                else:
                    raise ValueError("empty completion")
            return decode_decision(content)
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("invalid LLM response; check model response format") from exc
