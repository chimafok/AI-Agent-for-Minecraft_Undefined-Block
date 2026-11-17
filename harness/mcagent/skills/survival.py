"""生命阶段与生存紧急检查；不猜测安全路线或自动使用未知食物。"""
from __future__ import annotations

from copy import deepcopy

from ..api import MinecraftError, _number
from ..exploration import rank_targets

PICKAXE_BLOCKS = {"stone", "cobblestone", "deepslate", "cobbled_deepslate", "coal_ore"}
PICKAXES = {f"{material}_pickaxe" for material in ("wooden", "stone", "iron", "golden", "diamond", "netherite")}
FOODS = {"bread", "apple", "baked_potato", "carrot", "cooked_beef", "cooked_porkchop",
         "cooked_chicken", "cooked_mutton", "cooked_rabbit", "cooked_cod", "cooked_salmon",
         "golden_carrot", "melon_slice", "sweet_berries", "dried_kelp"}


class SurvivalMonitor:
    """同一 Client 的生命阶段与紧急状态；紧急状态只在新会话中重建。"""

    def __init__(self):
        self.last_health = None
        self.last_seq = 0
        self.spawn_seen = False
        self.emergency = None

    def inspect(self, world, *, interruption=None):
        status = world.get("status", {})
        events = world.get("events", {})
        fresh = sorted((event for event in events.get("events", [])
                        if isinstance(event, dict) and isinstance(event.get("seq"), int)
                        and not isinstance(event["seq"], bool) and event["seq"] > self.last_seq),
                       key=lambda event: event["seq"])
        death, respawn, hurt = [], [], []
        for event in fresh:
            if event["seq"] <= self.last_seq:
                continue
            self.last_seq = max(self.last_seq, event["seq"])
            kind = event.get("type")
            summary = {key: deepcopy(event[key]) for key in
                       ("seq", "type", "pos", "health", "damage", "cause") if key in event}
            if kind == "death":
                death.append(summary)
            elif kind in ("spawn", "respawn"):
                if self.spawn_seen or kind == "respawn":
                    respawn.append(summary)
                self.spawn_seen = True
            elif kind == "hurt":
                hurt.append(summary)
        health = status.get("health")
        previous_health = self.last_health
        if _number(health):
            self.last_health = health
        # 即使本轮 alive=true，death→spawn 事件也证明旧生命阶段已经结束。
        hint = interruption or {}
        details = hint.get("details")
        cause = details.get("cause") if isinstance(details, dict) else None
        reported_dead = hint.get("code") == "dead" or cause in ("dead", "death")
        if status.get("alive") is False or reported_dead or death or respawn:
            code = "dead" if status.get("alive") is False or reported_dead else "death_detected" if death else "respawn_detected"
            self.emergency = {"code": code, "message": "检测到死亡或重生，停止本轮并废弃旧任务上下文",
                              "life_changed": True, "details": {"events": death + respawn}}
        elif self.emergency is None:
            reason = None
            details = {}
            if events.get("has_more"):
                reason = "safety_history_incomplete"
            elif hurt or (_number(health) and _number(previous_health) and health < previous_health - 0.01):
                reason = "hurt_emergency"
                details = {"events": hurt, "health_before": previous_health, "health": health}
            elif hint.get("interrupted_by") == "hurt" or cause == "hurt":
                reason = "hurt_emergency"
                details = {"cause": "hurt", "source": "action_result", "health": health}
            elif _number(health) and health <= 6:
                reason = "low_health"
                details = {"health": health}
            else:
                threats = rank_targets(world, ["hostile"], radius=3, max_age_seconds=5,
                                       limit=max(1, len(world.get("entities", []))))
                if threats:
                    nearest = min(threats, key=lambda target: target["distance"])
                    reason = "nearby_hostile"
                    details = {"id": nearest["id"], "name": nearest["name"], "distance": nearest["distance"]}
            if reason:
                self.emergency = {"code": reason, "message": "生存紧急分支已触发，停止普通任务并退出本轮",
                                  "life_changed": False, "details": details}
        return deepcopy(self.emergency)


def check_status(status):
    if status.get("ready") is not True:
        raise MinecraftError("not_ready", "角色尚未进入可操作世界")
    if status.get("alive") is not True:
        raise MinecraftError("dead", "角色未存活或存活状态未知")
    if status.get("busy"):
        raise MinecraftError("busy", "角色正在执行其他动作")


def check_survival(action, status, inventory, target=None):
    if action in {"dig", "move_to", "attack", "shoot"}:
        health, food = status.get("health"), status.get("food")
        if not _number(health) or not _number(food):
            raise MinecraftError("unknown_survival_state", "生命值或饥饿值未知，先重新观察")
        if health <= 6 or food <= 4:
            raise MinecraftError("survival_risk", "生命值或饥饿值过低，暂停高风险动作",
                                 {"health": health, "food": food})
        if target and target.get("risk", 0) >= 0.75:
            raise MinecraftError("survival_risk", "目标附近存在已观察到的高风险，需重新规划")
    if action == "dig" and target and target.get("name") in PICKAXE_BLOCKS:
        if not any(inventory["counts"].get(item, 0) for item in PICKAXES):
            raise MinecraftError("missing_tool", "采集该方块前需要镐，不能把破坏方块当成获得资源")


def prepare_item_action(action, args, inventory):
    item = args.get("item")
    if not isinstance(item, str) or inventory["counts"].get(item, 0) < 1:
        raise MinecraftError("missing_item", "背包中没有要使用或装备的物品")
    if action == "use_item" and item not in FOODS:
        raise MinecraftError("unsupported_skill", "当前物品使用技能只支持已知安全食物")
    slot = args.get("slot", "hand")
    if action == "equip" and (not isinstance(slot, str) or slot not in {"hand", "off-hand", "head", "torso", "legs", "feet"}):
        raise MinecraftError("bad_args", "不支持的装备槽位")
    return {"kind": "food_consumed" if action == "use_item" else "equipped",
            "item": item, "slot": args.get("slot", "hand")}
