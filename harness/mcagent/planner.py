"""LLM planner: JSON-only tool decisions, bounded context and no code execution."""
from __future__ import annotations
import json, os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from .api import validate_action

SYSTEM = """你是 Minecraft Java 1.21.11 自主 Agent 的决策模块。目标由用户提供。
仅通过赛事公开 API 观察世界；禁止地图透视、服务器命令、人工代打或猜测坐标。
每轮只返回一个严格 JSON 对象：{"reason":"简短理由","action":"动作名","args":{}}。
输入观察的世界数据在 world 中：world.status、world.inventory（items 为槽位明细、counts 为物品总数、empty_slots 为空格数）、world.events、world.advancements；goal、step、recent、known_positions 在外层。
观察：status {}, inventory {}, find_blocks {"types":["oak_log"],"radius":32,"limit":5},
get_block {"pos":[x,y,z]}, get_entities {"radius":24}, advancements {"status":"completed"},
events {}，window/view {"target":{"pos":[x,y,z]}}。
动作：move_to {"pos":[x,y,z],"range":2}, dig {"pos":[x,y,z],"collect":true},
craft {"item":"crafting_table","count":1}, place {"item":"crafting_table"},
interact {"pos":[x,y,z]}, use_item {"item":"bread"}, equip {"item":"wooden_pickaxe","slot":"hand"},
window/act {"target":{"pos":[x,y,z]},"ops":[{"op":"take","from":"output","count":1}]},
attack {"entity_id":123}, shoot {"entity_id":123,"weapon":"bow"},
posture {"sneak":true}, wait {"seconds":1}（wait 是本地 harness 操作）。
先考虑健康、饥饿、危险地形、虚空边界、背包容量。遇到失败先看返回 error。
一个时刻只能执行一个状态改变动作。坐标和实体 id 只能从工具观察取得。
优先可达的基础 advancement，保持逐步前进；不能把推测当成已完成进度。
若计划多次失败，先观察新的世界状态，不要反复重复相同动作。
禁用 markdown 代码块。"""

def decode_decision(text):
    text = text.strip()
    fence = chr(96) * 3
    if text.startswith(fence):
        parts = text.splitlines()
        if parts and parts[0].startswith(fence): parts = parts[1:]
        if parts and parts[-1].strip() == fence: parts = parts[:-1]
        text = "\n".join(parts)
    try:
        doc = json.loads(text)
    except json.JSONDecodeError:
        dec = json.JSONDecoder()
        first = text.find("{")
        if first < 0: raise ValueError("model did not return JSON")
        doc, _ = dec.raw_decode(text[first:])
    if not isinstance(doc, dict): raise ValueError("model response must be an object")
    action, args = doc.get("action"), doc.get("args", {})
    if not isinstance(action, str): raise ValueError("missing action")
    validate_action(action, args)
    if action in {"connect", "disconnect", "chat", "stop"}:
        raise ValueError("administrative commands are not delegated to the LLM")
    return {"reason": str(doc.get("reason", ""))[:400], "action": action, "args": args}

class OpenAIPlanner:
    def __init__(self, base_url, api_key, model, *, timeout=90, enable_thinking=False):
        if not api_key or not model: raise ValueError("LLM_API_KEY and LLM_MODEL are required")
        self.endpoint = (base_url.rstrip("/") if base_url.rstrip("/").endswith("/chat/completions")
                         else base_url.rstrip("/") + "/chat/completions")
        self.api_key, self.model = api_key, model
        self.timeout, self.enable_thinking = timeout, enable_thinking

    @classmethod
    def from_env(cls):
        return cls(os.environ.get("LLM_BASE_URL", "https://api.nju-aia.com/v1"),
                   os.environ["LLM_API_KEY"], os.environ["LLM_MODEL"],
                   enable_thinking=os.environ.get("LLM_ENABLE_THINKING", "0") == "1")

    def decide(self, observation):
        payload = {
            "model": self.model, "temperature": 0.1, "max_tokens": 800,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": json.dumps(observation, ensure_ascii=False)}
            ]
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
            raise RuntimeError(f"LLM HTTP {exc.code}: " + exc.read().decode(errors="replace")[:500]) from exc
        except (URLError, OSError, ValueError) as exc:
            raise RuntimeError(f"LLM API unavailable: {exc}") from exc
        try:
            content = raw["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(x.get("text", "") for x in content if isinstance(x, dict))
            return decode_decision(content)
        except (IndexError, KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("invalid LLM response; check model response format") from exc
