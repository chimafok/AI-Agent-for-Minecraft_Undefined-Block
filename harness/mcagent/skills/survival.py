"""生命阶段、受伤检查与紧急撤退。"""
from __future__ import annotations

from copy import deepcopy
import math
import time

from ..api import MinecraftError, TransportError, _number, valid_position
from ..exploration import rank_targets

PICKAXE_BLOCKS = {"stone", "cobblestone", "deepslate", "cobbled_deepslate", "coal_ore"}
PICKAXES = {f"{material}_pickaxe" for material in ("wooden", "stone", "iron", "golden", "diamond", "netherite")}
FOODS = {"bread", "apple", "baked_potato", "carrot", "cooked_beef", "cooked_porkchop",
         "cooked_chicken", "cooked_mutton", "cooked_rabbit", "cooked_cod", "cooked_salmon",
         "golden_carrot", "melon_slice", "sweet_berries", "dried_kelp", "golden_apple", "enchanted_golden_apple"}
EMERGENCY_HEALTH = 10
QUIET_SECONDS = 2
PASSABLE = {"air", "cave_air", "void_air", "short_grass", "tall_grass", "fern", "large_fern",
            "dandelion", "poppy", "blue_orchid", "allium", "azure_bluet", "oxeye_daisy", "cornflower"}
SOLID_FLOORS = {"stone", "cobblestone", "deepslate", "cobbled_deepslate", "grass_block", "dirt",
                "coarse_dirt", "rooted_dirt", "podzol", "granite", "diorite", "andesite", "stone_bricks",
                "mossy_cobblestone", "sandstone", "red_sandstone", "netherrack", "end_stone"}
SOLID_FLOORS |= {f"{wood}_{suffix}" for wood in ("oak", "birch", "spruce", "jungle", "acacia", "dark_oak",
                                                "mangrove", "cherry", "pale_oak") for suffix in ("planks", "log", "wood")}


class SurvivalMonitor:
    """同一 Client 的生命阶段与紧急状态；只有已验证恢复可以解除非致命警报。"""

    def __init__(self, *, clock=time.monotonic):
        self.last_health = None
        self.last_seq = 0
        self.spawn_seen = False
        self.emergency = None
        self.clock = clock
        self.last_damage_at = None
        self.last_damage_pos = None
        self.last_life_change_at = None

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
        damaged = (bool(hurt) or (_number(health) and _number(previous_health) and health < previous_health - 0.01)
                   or hint.get("interrupted_by") == "hurt" or cause == "hurt")
        if damaged:
            self.last_damage_at = self.clock()
            self.last_damage_pos = deepcopy(status.get("pos"))
        if status.get("alive") is False or reported_dead or death or respawn:
            self.last_life_change_at = self.clock()
            self.last_damage_pos = None
            code = "dead" if status.get("alive") is False or reported_dead else "death_detected" if death else "respawn_detected"
            self.emergency = {"code": code, "message": "检测到死亡或重生，停止本轮并废弃旧任务上下文",
                              "life_changed": True, "details": {"events": death + respawn}}
        elif self.emergency is None:
            reason = None
            details = {}
            if events.get("has_more"):
                reason = "safety_history_incomplete"
            elif damaged and _number(health) and health <= EMERGENCY_HEALTH:
                reason = "hurt_emergency"
                details = {"events": hurt, "health_before": previous_health, "health": health}
            if reason:
                self.emergency = {"code": reason, "message": "生存紧急分支已触发，暂停普通任务并进入恢复处理",
                                  "life_changed": False, "details": details}
        return deepcopy(self.emergency)

    def retreat_hazards(self, world):
        threats = rank_targets(world, ["hostile"], radius=6, max_age_seconds=5,
                               limit=max(1, len(world.get("entities", []))))
        if threats:
            return [target["pos"] for target in threats]
        pos = world.get("status", {}).get("pos")
        # 未辨识攻击来源时，先离开本次受伤所在的方块。再次受伤会更新位置。
        if (self.last_damage_at is not None and self.clock() - self.last_damage_at < QUIET_SECONDS
                and valid_position(pos) and valid_position(self.last_damage_pos)
                and tuple(map(math.floor, pos)) == tuple(map(math.floor, self.last_damage_pos))):
            return [self.last_damage_pos]
        return []

    def is_quiet(self, since):
        last_damage = since if self.last_damage_at is None else self.last_damage_at
        return self.clock() - max(since, last_damage) >= QUIET_SECONDS

    def complete_recovery(self, world, *, quiet_since, life_sync=False):
        status = world.get("status", {})
        if (not self.emergency or self.emergency["life_changed"] != life_sync
                or (not life_sync and self.emergency["code"] not in {
                    "hurt_emergency", "safety_history_incomplete"})):
            raise MinecraftError("survival_not_recoverable", "当前状态不能自动解除紧急处理")
        if life_sync and any(key in world.get("errors", {}) for key in ("status", "inventory", "advancements", "events")):
            raise MinecraftError("life_sync_incomplete", "生命阶段改变后尚未取得完整新状态")
        check_status(status)
        health = status.get("health")
        if (life_sync and _number(health) and health <= EMERGENCY_HEALTH
                and self.last_damage_at is not None and self.last_life_change_at is not None
                and self.last_damage_at > self.last_life_change_at and not world.get("events", {}).get("has_more")):
            self.emergency = {"code": "hurt_emergency", "message": "重生同步后再次受伤且生命值过低",
                              "life_changed": False, "details": {"health": health}}
            return deepcopy(self.emergency)
        if (not _number(health) or world.get("events", {}).get("has_more")
                or not self.is_quiet(quiet_since)
                or (life_sync and self.last_life_change_at is not None
                    and self.clock() - self.last_life_change_at < QUIET_SECONDS)
                or self.retreat_hazards(world)):
            raise MinecraftError("survival_not_recovered", "安全距离或无伤观察期尚未满足")
        self.emergency = None
        self.last_health = status["health"]


class SurvivalRecovery:
    """本地验证撤退路线，安全后将任务交回规划器。"""

    def __init__(self, executor, *, clock=time.monotonic, sleep=time.sleep, max_seconds=30):
        self.executor, self.clock, self.sleep, self.max_seconds = executor, clock, sleep, max_seconds

    def run(self, world, *, deadline, max_actions=6, uncertain_moves=None, record=lambda row: None):
        started = self.clock()
        until = min(deadline, started + self.max_seconds)
        if uncertain_moves is None:
            uncertain_moves = set()
        actions, failed_targets = 0, set(uncertain_moves)
        initial_health = world.get("status", {}).get("health")
        first_snapshot = True
        monitor = self.executor.context.survival

        def finish(status, reason):
            return {"status": status, "reason": reason, "actions": actions,
                    "health_before": initial_health, "health_after": world.get("status", {}).get("health"),
                    "elapsed_ms": round((self.clock() - started) * 1000, 3), "quiet_since": started}

        try:
            while self.clock() < until:
                snapshot = self.executor.recovery_snapshot(world, deadline=until, resolve_pending=first_snapshot,
                                                           allow_stop=first_snapshot and actions < max_actions)
                first_snapshot = False
                if snapshot.get("stopped") is not None:
                    actions += 1
                    record({"type": "survival_stop", "result": snapshot["stopped"]})
                emergency = snapshot["emergency"]
                if (emergency or {}).get("life_changed"):
                    return finish("life_changed", emergency["code"])
                if snapshot.get("pending_resolved"):
                    record({"type": "survival_pending_resolved", "decision": snapshot["pending_resolved"]})
                status = world["status"]
                check_status(status)
                health = status.get("health")
                if not _number(health):
                    return finish("failed", "unknown_survival_state")
                hazards = monitor.retreat_hazards(world)
                if hazards:
                    if actions >= max_actions:
                        return finish("failed", "survival_step_budget")
                    path, rejected = self.executor.find_retreat_path(world, hazards, failed_targets, deadline=until)
                    if rejected:
                        record({"type": "survival_retreat_checks", "result": {"path": path, "rejected": rejected}})
                    if not path:
                        return finish("failed", "no_verified_retreat")
                    # 有高低差时逐格下发移动，用下一轮实际脚部位置重新选路。
                    origin_y = math.floor(status["pos"][1])
                    segments = path[:1] if any(pos[1] != origin_y for pos in path) else path
                    action = {"action": "move_to", "args": {"pos": segments[-1], "range": 0.5, "timeout": 2000},
                              "retreat_path": segments, "reason": "生存恢复：沿已检查的相邻地面撤离危险位置"}
                else:
                    if not self.executor.validate_retreat(world, status.get("pos"), deadline=until):
                        return finish("failed", "unsafe_recovery_position")
                    if monitor.is_quiet(started):
                        return finish("recovered", "survival_recovered")
                    record({"type": "survival_wait", "health": health, "food": status.get("food")})
                    self.sleep(min(1, max(0, until - self.clock())))
                    continue
                outcome = self.executor.execute_survival(action, world, deadline=until)
                actions += int(outcome.get("action_sent", False))
                record({"type": "survival_action", "decision": action, "result": outcome.get("result"),
                        "error": outcome.get("error"), "execution": outcome})
                if (outcome.get("emergency") or {}).get("life_changed"):
                    return finish("life_changed", outcome["emergency"]["code"])
                if outcome["status"] == "unknown":
                    uncertain_moves.add(tuple(action["args"]["pos"]))
                    return finish("unknown", "survival_action_unknown")
                if outcome["status"] != "success":
                    if (outcome.get("error") or {}).get("code") in {
                            "path_not_found", "stalled", "out_of_reach", "postcondition_failed"}:
                        failed_targets.add(tuple(action["args"]["pos"]))
                    else:
                        return finish("failed", (outcome.get("error") or {}).get("code", "survival_action_failed"))
            return finish("failed", "survival_time_budget")
        except (MinecraftError, TransportError, ValueError) as exc:
            emergency = self.executor.inspect_safety(world, interruption={"code": getattr(exc, "code", None)})
            return finish("life_changed" if (emergency or {}).get("life_changed") else "failed",
                          getattr(exc, "code", "survival_observation_failed"))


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
        if food <= 4:
            raise MinecraftError("survival_risk", "饥饿值过低，暂停高风险动作",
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
