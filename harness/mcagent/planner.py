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

from . import advancements
from . import task_graph as tg
from .api import validate_action
from .perception import utc_now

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
exhausted_targets 中的调用已用尽重试额度，请改选其他目标或路线。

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
禁用 markdown 代码块。"""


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
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        dec = json.JSONDecoder()
        first = text.find("{")
        if first < 0:
            raise ValueError("model did not return JSON")
        doc, _ = dec.raw_decode(text[first:])
    if not isinstance(doc, dict):
        raise ValueError("model response must be an object")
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


def strategy_hint(observation):
    from . import strategy

    """Compact, human-readable strategy block appended to the model input."""
    world = (observation or {}).get("world") or {}
    counts = (world.get("inventory") or {}).get("counts") or {}
    info = strategy.describe(world)
    lines = ["# 本轮策略提示（本地确定性计算，非模型推测）"]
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

    def __init__(self, goal=None, api=None, goal_item=None, goal_count=1):
        self.goal = goal
        self.api = api
        self.goal_item = goal_item
        self.goal_count = goal_count

    def decide(self, observation):
        from . import escape, strategy

        # `recent` and `known_positions` live at the top of the observation,
        # not inside `world`; the strategy needs them to notice a failed move.
        world = dict((observation or {}).get("world") or {})
        ledger = (world or {}).get("ledger")
        if ledger:
            # Restore the evidence the runtime keeps out of the model prompt so
            # rank_targets can verify candidates instead of returning nothing.
            world["observations"] = ledger
        world["recent"] = (observation or {}).get("recent") or []
        world["exhausted_targets"] = {(action, tuple(pos), reach) for action, pos, reach
                                      in (observation or {}).get("exhausted_targets", ())}
        world["known_positions"] = (observation or {}).get("known_positions") or []
        world.setdefault("goal", (observation or {}).get("goal"))
        world.setdefault("step", (observation or {}).get("step"))
        trapped = (strategy._last_error_code(world) in strategy.TRAPPED_CODES
                   or strategy._stuck_moves(world))
        # Let the strategy answer first: its trap handling digs toward the
        # current goal, which is what "stuck" should resolve to.  The blind
        # rescue probe (any direction) is only a last resort -- running it
        # first is how the bot ended up digging away from its target.
        decision = strategy.decide(world, goal=self.goal, goal_item=self.goal_item,
                                   goal_count=self.goal_count,
                                   goal_advancement=(observation or {}).get("goal_advancement"))
        if decision is None and trapped and self.api is not None and strategy.is_actually_trapped(world):
            decision, diagnosis = escape.rescue_decision(self.api, strategy._pos(world))
            if decision is not None:
                decision = dict(decision)
                decision["reason"] = "[rescue] " + str(decision.get("reason", ""))
                self.last_diagnosis = diagnosis
                decision = self._attach_evidence(decision, world)
                return decode_decision(json.dumps(decision, ensure_ascii=False))
        if decision is None:
            raise RuntimeError("strategy has no deterministic answer for this step")
        decision = dict(decision)
        decision["reason"] = "[strategy] " + str(decision.get("reason", ""))
        decision = self._attach_evidence(decision, world)
        return decode_decision(json.dumps(decision, ensure_ascii=False))

    def _attach_evidence(self, decision, world):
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
        from . import strategy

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
        if decision["action"] == "dig" and not strategy.can_dig(world, result):
            raise RuntimeError("planning probe found no diggable block for the current tools")
        decision.setdefault("observations", []).append(
            {"endpoint": "get_block", "args": {"pos": cell},
             "result": result, "observed_at": utc_now(),
             "dimension": (world.get("status") or {}).get("dimension")})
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
        world = observation.get("world", {})
        view = {**observation, "world": {key: value for key, value in world.items()
                                         if key not in {"ledger", "observations"}}}
        active = observation.get("goal_advancement")
        if active:
            hint = f"当前必须完成的服务器进度：{active}。其他进度的策略提示只作参考。\n" + hint
        return [
            {"role": "system", "content": SYSTEM + "\n\n" + hint},
            {"role": "user", "content": json.dumps(view, ensure_ascii=False)},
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
        messages = self.build_messages(observation)
        content = self._completion(messages, timeout=self.timeout, thinking=self.enable_thinking, report_thinking=True)
        try:
            return decode_decision(content)
        except ValueError as exc:
            raise RuntimeError("invalid LLM response; check model response format") from exc

    def choose_skill(self, goal, skills, *, timeout):
        """Select a locally enumerated option by ID."""
        context = goal if isinstance(goal, dict) else {"objective": goal}
        messages = [
            {"role": "system", "content": "Select one available Minecraft skill that advances the active task. "
             "When no objective is specified, select an achievable objective and its next skill. "
             "Use subtask dependencies, recent action errors and previously verified skills to choose. "
             "Return a JSON object with one integer field named id."},
            {"role": "user", "content": json.dumps({**context, "skills": skills}, ensure_ascii=False)},
        ]
        content = self._completion(messages, timeout=timeout, thinking=False, report_thinking=False)
        selection = json.loads(content)
        if not isinstance(selection, dict) or type(selection.get("id")) is not int:
            raise ValueError("skill selection requires an integer id")
        return selection["id"]

    def _completion(self, messages, *, timeout, thinking, report_thinking):
        # Thinking models spend most of the budget inside reasoning_content, so
        # the token ceiling has to be generous or `content` comes back empty.
        max_tokens = 16384 if thinking else (800 if report_thinking else 160)
        payload = {
            "model": self.model, "temperature": 0.1, "max_tokens": max_tokens,
            "messages": messages,
        }
        if thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": True}
        req = Request(self.endpoint, data=json.dumps(payload, ensure_ascii=False).encode(),
                      headers={"Authorization": "Bearer " + self.api_key,
                               "Content-Type": "application/json",
                               "User-Agent": "mcagent-harness/1.0"}, method="POST")
        try:
            with urlopen(req, timeout=timeout) as response:
                raw = json.loads(response.read().decode())
        except HTTPError as exc:
            body = exc.read().decode(errors="replace")[:500]
            if exc.code == 429:
                raise RuntimeError(f"LLM rate limited (429): {body}") from exc
            if 500 <= exc.code < 600:
                raise RuntimeError(f"LLM server error ({exc.code}): {body}") from exc
            raise RuntimeError(f"LLM HTTP {exc.code}: {body}") from exc
        except (URLError, OSError, ValueError) as exc:
            if thinking:
                # Thinking ran past the timeout or ate the whole budget.  Drop
                # back to a plain completion so the run still makes progress.
                print(json.dumps({"type": "thinking_fallback",
                                  "why": type(exc).__name__}, ensure_ascii=False),
                      flush=True)
                self.enable_thinking = False
                return self._completion(messages, timeout=timeout, thinking=False, report_thinking=report_thinking)
            raise RuntimeError(f"LLM API unavailable: {exc}") from exc
        try:
            message = raw["choices"][0]["message"]
            content = message.get("content") or ""
            if isinstance(content, list):
                content = "".join(x.get("text", "") for x in content if isinstance(x, dict))
            reasoning = message.get("reasoning_content") or message.get("reasoning") or ""
            if reasoning and report_thinking:
                # Show the model's reasoning in the live stream; it is never
                # treated as a decision, only as commentary.
                snippet = str(reasoning).strip()
                print(json.dumps({"type": "thinking",
                                  "chars": len(snippet),
                                  "text": snippet[:1200]}, ensure_ascii=False), flush=True)
            if not str(content).strip():
                # Some thinking endpoints put the answer after the reasoning or
                # return an empty content when the budget ran out.
                if reasoning and "{" in str(reasoning):
                    content = str(reasoning)
                else:
                    raise ValueError("empty completion")
            return content
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("invalid LLM response; check model response format") from exc
