"""成员 C 执行器：前置检查、单动作互斥、后置验证及未知结果核验。"""
from __future__ import annotations


import math
import time
from collections import Counter
from copy import deepcopy
from threading import Lock

from .api import (ACTIONS, OBSERVE, QUERY_POST, MinecraftError, TransportError,
                  valid_position, validate_action, validate_observation)
from .exploration import invalidate_target, rank_targets
from .perception import normalize_inventory, parse_time, record_observation, utc_now
from .recovery import sanitize
from .skills.crafting import prepare_craft
from .skills.survival import (PASSABLE, SOLID_FLOORS, SurvivalMonitor, check_status,
                             check_survival, prepare_item_action)
from .state import normalize_event_window
from .strategy import RETREAT_DISTANCE_GAIN, dropped_item_name, plan_retreat
from .task_graph import CRAFTING_TABLE_REACH

_CONTEXT_LOCK = Lock()


_SERVER_ACK_ACTIONS = {"attack", "shoot", "interact", "posture", "drop", "dismount"}
_SUPPORTED = {"dig", "craft", "move_to", "place", "equip", "use_item", "window/view", "window/act"} | _SERVER_ACK_ACTIONS
_ADMIN = {"chat", "connect", "disconnect", "stop"}
_ARGUMENTS = {
    "craft": {"item", "count"},
    "dig": {"pos", "x", "y", "z", "collect", "timeout", "expected_item"},
    "move_to": {"pos", "x", "y", "z", "range", "timeout", "entity_id"},
    "place": {"item", "pos", "x", "y", "z", "timeout"},
    "equip": {"item", "slot"},
    "use_item": {"item"},
    "window/view": {"target"},
    "window/act": {"target", "ops"},
    "wait": {"seconds"},
}


class _ClientExecution:
    def __init__(self, clock):
        self.lock = Lock()
        self.pending = None
        self.survival = SurvivalMonitor(clock=clock)


class Executor:
    def __init__(self, api, *, sleep=time.sleep, clock=time.monotonic,
                 verification_attempts=3, verification_interval=0.25,
                 verification_seconds=5):
        if (not isinstance(verification_attempts, int) or isinstance(verification_attempts, bool)
                or verification_attempts < 1):
            raise ValueError("verification_attempts 必须是正整数")
        if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v)
               or v < 0 for v in (verification_interval, verification_seconds)) or verification_seconds == 0:
            raise ValueError("验证间隔和时间上限必须是有限有效数值")
        self.api, self.sleep, self.clock = api, sleep, clock
        self.attempts, self.interval, self.seconds = verification_attempts, verification_interval, verification_seconds
        # 同一 Client 的多个 Executor 共享锁和未知动作，避免绕过恢复状态。
        with _CONTEXT_LOCK:
            if not hasattr(api, "_mcagent_execution"):
                api._mcagent_execution = _ClientExecution(clock)
            self.context = api._mcagent_execution

    @property
    def has_pending(self):
        return self.context.pending is not None

    @property
    def pending_decision(self):
        return deepcopy(self.context.pending["decision"]) if self.has_pending else None

    def inspect_safety(self, world, *, interruption=None):
        return self.context.survival.inspect(world, interruption=interruption)

    @property
    def emergency(self):
        return deepcopy(self.context.survival.emergency)

    def invalidate_life_context(self):
        """已确认生命阶段改变；终止状态仍阻止同 Client 的后续写入。"""
        if not (self.emergency or {}).get("life_changed"):
            raise ValueError("只有确认死亡或重生后才可废弃旧动作")
        self.context.pending = None

    def _error(self, exc):
        return sanitize({"code": getattr(exc, "code", "transport_error" if isinstance(exc, TransportError)
                                         else "invalid_decision"),
                         "message": str(exc)[:500], "details": deepcopy(getattr(exc, "details", {}))},
                        (getattr(self.api, "token", None),))

    def _outcome(self, status, *, result=None, error=None, verification=None, started=None, emergency=None):
        row = {"status": status, "result": result, "error": error,
                         "verification": verification or {},
                         "elapsed_ms": round((self.clock() - started) * 1000, 3) if started is not None else 0}
        if emergency:
            row["emergency"] = emergency
        return sanitize(row, (getattr(self.api, "token", None),))

    def _observe(self, world, endpoint, args=None):
        result = self.api.observe(endpoint, args)
        if not isinstance(result, dict):
            raise TransportError(f"{endpoint}: API result 必须是对象")
        if endpoint == "status":
            previous = world.get("status", {}).get("dimension")
            world["status"] = deepcopy(result)
            if previous and result.get("dimension") != previous:
                world.update(blocks=[], entities=[], observations={}, candidates=[])
        elif endpoint == "inventory":
            issues = []
            inventory = normalize_inventory(result, issues)
            if issues:
                raise TransportError("inventory: 背包数据缺失或畸形，不能验证动作")
            world["inventory"] = inventory
        elif endpoint == "events":
            world["events"] = normalize_event_window(result, (args or {}).get("since", 0))
        record_observation(world, endpoint, result, args=args)
        return result

    def _probe_block(self, world, args):
        pos = args.get("pos", [args.get(key) for key in ("x", "y", "z")])
        status = self._observe(world, "status")
        dimension = status.get("dimension")
        if status.get("ready") is not True or not dimension:
            raise MinecraftError("not_ready", "查询方块前需要确认当前维度")
        result = self.api.observe("get_block", args)
        if (not isinstance(result, dict) or result.get("pos") != pos
                or not isinstance(result.get("name"), str) or not result["name"]):
            raise TransportError("get_block: 方块名称或坐标与请求不符")
        if self._observe(world, "status").get("dimension") != dimension:
            raise MinecraftError("ungrounded_target", "查询方块期间维度已改变")
        record_observation(world, "get_block", result, args=args)
        return result

    def _refresh_safety(self, world):
        self._observe(world, "events", {"since": world.get("events", {}).get("last_seq", 0), "limit": 50})
        emergency = self.inspect_safety(world)
        if emergency:
            return emergency
        self._observe(world, "get_entities", {"radius": 8, "types": ["hostile"]})
        return self.inspect_safety(world)

    def poll_safety(self, world):
        """等待模型时只读轮询状态、事件和威胁，不执行模型决策或原未知动作。"""
        if not self.context.lock.acquire(blocking=False):
            raise MinecraftError("safety_unavailable", "执行器正忙，无法取得安全状态")
        try:
            self._observe(world, "status")
            emergency = self.inspect_safety(world)
            if emergency:
                return emergency
            return self._refresh_safety(world)
        finally:
            self.context.lock.release()

    def recovery_snapshot(self, world, *, deadline, resolve_pending=False, allow_stop=False):
        """恢复控制器取得最新事实；只在恢复写入前核验一次原未知动作。"""
        if not self.context.lock.acquire(blocking=False):
            raise MinecraftError("busy", "执行器正忙")
        try:
            if self.clock() >= deadline:
                raise MinecraftError("time_budget", "恢复预算耗尽")
            self._observe(world, "status")
            emergency = self.inspect_safety(world)
            stopped = None
            if allow_stop and not (emergency or {}).get("life_changed") and world["status"].get("busy"):
                stopped = self.api.act("stop", {})
                if not isinstance(stopped, dict) or stopped.get("released") is not True:
                    raise MinecraftError("survival_busy", "停止动作后未确认释放动作锁")
                self._observe(world, "status")
            if (emergency or {}).get("life_changed"):
                return {"emergency": emergency}
            check_status(world["status"])
            for endpoint, args in (("inventory", None),
                                   ("events", {"since": world.get("events", {}).get("last_seq", 0), "limit": 50}),
                                   ("get_entities", {"radius": 16, "types": ["hostile"]})):
                if self.clock() >= deadline:
                    raise MinecraftError("time_budget", "恢复观察预算耗尽")
                result = self._observe(world, endpoint, args)
                if endpoint == "get_entities" and not isinstance(result.get("entities"), list):
                    raise TransportError("get_entities: 无法确认附近的威胁")
            emergency = self.inspect_safety(world)
            if not (emergency or {}).get("life_changed") and world["events"].get("has_more"):
                raise MinecraftError("safety_history_incomplete", "安全事件尚有积压，不能恢复游戏动作")
            resolved = None
            pending = self.context.pending
            if (resolve_pending and pending and not pending.get("retreat_started")
                    and not (emergency or {}).get("life_changed")
                    and world["status"].get("dimension") == pending["dimension"] and self._matches(world, pending)):
                resolved = deepcopy(pending["decision"])
                self.context.pending = None
            return {"emergency": emergency, "pending_resolved": resolved, "stopped": stopped}
        finally:
            self.context.lock.release()

    def _validate_retreat(self, world, target, deadline):
        origin = world.get("status", {}).get("pos")
        if not valid_position(origin) or not valid_position(target):
            return False
        x, y, z = (math.floor(value) for value in origin)
        tx, ty, tz = (math.floor(value) for value in target)
        dx, dz = tx - x, tz - z
        if ty != y or (dx and dz) or abs(dx) + abs(dz) > 2:
            return False
        distance = abs(dx) + abs(dz)
        cells = [(x, y, z)] if distance == 0 else [
            (x + (1 if dx > 0 else -1 if dx < 0 else 0) * step, y,
             z + (1 if dz > 0 else -1 if dz < 0 else 0) * step) for step in range(1, distance + 1)]
        for cx, cy, cz in cells:
            for height, accepted in ((cy - 1, SOLID_FLOORS), (cy, PASSABLE), (cy + 1, PASSABLE)):
                if self.clock() >= deadline:
                    raise MinecraftError("time_budget", "撤退路线检查预算耗尽")
                try:
                    block = self._observe(world, "get_block", {"pos": [cx, height, cz]})
                except MinecraftError as exc:
                    if exc.code in {"not_loaded", "out_of_reach", "not_visible"}:
                        return False
                    raise
                if block.get("pos") != [cx, height, cz] or block.get("name") not in accepted:
                    return False
        return True

    def validate_retreat(self, world, target, *, deadline):
        if not self.context.lock.acquire(blocking=False):
            raise MinecraftError("busy", "执行器正忙")
        try:
            return self._validate_retreat(world, target, deadline)
        finally:
            self.context.lock.release()

    def _check_retreat_path(self, world, path, deadline, blocks):
        origin = world["status"].get("pos")
        if not valid_position(origin) or not 1 <= len(path) <= 2:
            return {"reason": "invalid_retreat_path"}
        previous = tuple(map(math.floor, origin))
        for target in path:
            if not valid_position(target):
                return {"reason": "invalid_retreat_path"}
            x, y, z = cell = tuple(map(math.floor, target))
            ox, oy, oz = previous
            if abs(x - ox) + abs(z - oz) != 1 or abs(y - oy) > 1:
                return {"reason": "invalid_retreat_step", "pos": target}
            checks = [((x, y - 1, z), SOLID_FLOORS, "unsafe_floor"),
                      (cell, PASSABLE, "blocked_feet"),
                      ((x, y + 1, z), PASSABLE, "blocked_head")]
            if y > oy:
                checks.extend([((ox, oy - 1, oz), SOLID_FLOORS, "unsafe_takeoff"),
                               ((ox, oy + 2, oz), PASSABLE, "blocked_jump")])
            elif y < oy:
                checks.append(((x, oy + 1, z), PASSABLE, "blocked_descent"))
            for pos, allowed, reason in checks:
                if self.clock() >= deadline:
                    raise MinecraftError("time_budget", "撤退路线检查预算耗尽")
                if pos not in blocks:
                    try:
                        blocks[pos] = self._observe(world, "get_block", {"pos": list(pos)})
                    except MinecraftError as exc:
                        if exc.code not in {"not_loaded", "out_of_reach", "not_visible"}:
                            raise
                        blocks[pos] = {"error": exc.code}
                block = blocks[pos]
                if block.get("pos") != list(pos) or block.get("name") not in allowed:
                    return {"pos": list(pos), "block": block.get("name"),
                            "reason": block.get("error", reason)}
            previous = cell
        return None

    def plan_survival_retreat(self, world, hazards, failed_targets, *, deadline, one_step=False):
        """让成员 B 选路线，并向规划器提供当前地形的只读检查。"""
        if not self.context.lock.acquire(blocking=False):
            raise MinecraftError("busy", "执行器正忙")
        try:
            origin = world["status"].get("pos")
            if not valid_position(origin) or world["status"].get("in_vehicle"):
                return None, [{"reason": "invalid_retreat_origin"}]
            blocks = {}

            def check_path(path):
                return self._check_retreat_path(world, path, deadline, blocks)

            return plan_retreat(origin, hazards, failed_targets, check_path, one_step=one_step)
        finally:
            self.context.lock.release()

    def execute_survival(self, decision, world, *, deadline):
        """执行并验证本地撤退，沿用动作互斥与生命阶段检查。"""
        started, sent = self.clock(), False
        if not self.context.lock.acquire(blocking=False):
            return self._outcome("failed", error={"code": "busy"})
        result, uncertain = None, False
        try:
            name, args = decision.get("action"), deepcopy(decision.get("args", {}))
            if name != "move_to" or not isinstance(args, dict) or set(args) - {"pos", "range", "timeout"}:
                raise ValueError("紧急分支只接受撤退移动")
            validate_action(name, args)
            if (self.emergency or {}).get("code") != "hurt_emergency":
                raise MinecraftError("survival_not_recoverable", "当前状态不允许撤退")
            for endpoint, params in (("status", None),
                                     ("events", {"since": world.get("events", {}).get("last_seq", 0), "limit": 50}),
                                     ("get_entities", {"radius": 16, "types": ["hostile"]})):
                if self.clock() >= deadline:
                    raise MinecraftError("time_budget", "撤退动作预算耗尽")
                observed = self._observe(world, endpoint, params)
                if endpoint == "get_entities" and not isinstance(observed.get("entities"), list):
                    raise TransportError("get_entities: 无法确认撤退路线附近的威胁")
            emergency = self.inspect_safety(world)
            if emergency["life_changed"]:
                return self._outcome("failed", error=emergency, emergency=emergency)
            if world["events"].get("has_more"):
                raise MinecraftError("safety_history_incomplete", "安全事件尚有积压")
            status = world["status"]
            check_status(status)
            path, target = decision.get("retreat_path"), args.get("pos")
            if not isinstance(path, list) or not path or path[-1] != target or status.get("in_vehicle"):
                raise MinecraftError("no_verified_retreat", "撤退路径参数或角色状态无效")
            hazards = self.context.survival.retreat_hazards(world)
            if not hazards:
                outcome = self._outcome("success", result={"already_safe": True}, started=started)
                outcome["action_sent"] = False
                return outcome
            issue = self._check_retreat_path(world, path, deadline, {})
            if issue is not None:
                raise MinecraftError("no_verified_retreat", "撤退路径缺少地面或空间证据", issue)
            origin = status["pos"]
            distances = [min(math.dist(pos, hazard) for hazard in hazards) for pos in [origin, *path]]
            if any(after < before + RETREAT_DISTANCE_GAIN for before, after in zip(distances, distances[1:])):
                raise MinecraftError("no_verified_retreat", "撤退路径未远离危险位置",
                                     {"reason": "insufficient_threat_distance"})
            if self.clock() >= deadline:
                raise MinecraftError("time_budget", "撤退动作前预算耗尽")
            args["timeout"] = min(args.get("timeout", 2000), max(1, int((deadline - self.clock()) * 1000)))
            if self.context.pending is not None:
                self.context.pending["retreat_started"] = True
            sent = True
            try:
                result = self.api.act(name, args)
                if not isinstance(result, dict):
                    raise TransportError("撤退动作响应无效")
            except TransportError:
                uncertain = True
            except MinecraftError as exc:
                self.inspect_safety(world, interruption=self._error(exc))
                if exc.code in {"timeout", "interrupted", "dead"} or exc.details.get("http_status", 0) >= 500:
                    uncertain = True
                else:
                    raise
        except (MinecraftError, TransportError, ValueError) as exc:
            outcome = self._outcome("failed", error=self._error(exc), emergency=self.emergency, started=started)
            outcome["action_sent"] = sent
            return outcome
        finally:
            self.context.lock.release()
        try:
            snapshot = self.recovery_snapshot(world, deadline=deadline)
            emergency = snapshot["emergency"]
            life_changed = (emergency or {}).get("life_changed")
            landed = world["status"].get("pos")
            verified = (not life_changed and world["status"].get("dimension") == status.get("dimension")
                        and valid_position(landed)
                        and tuple(map(math.floor, landed)) == tuple(map(math.floor, target)))
            outcome = self._outcome("success" if verified else "unknown" if uncertain else "failed",
                                    result=result, error=None if verified else {"code": "postcondition_failed"},
                                    verification={"verified": bool(verified), "before_pos": origin, "after_pos": landed},
                                    emergency=emergency if life_changed else None, started=started)
        except (MinecraftError, TransportError, ValueError) as exc:
            outcome = self._outcome("unknown", result=result, error=self._error(exc),
                                    emergency=self.emergency, started=started)
        outcome["action_sent"] = sent
        return outcome

    def complete_survival_recovery(self, world, *, quiet_since, deadline, life_sync=False):
        if self.has_pending:
            raise MinecraftError("survival_recovered_pending", "原动作仍未确认，不能恢复普通任务")
        if (self.emergency or {}).get("code") == "hurt_emergency" and not self.validate_retreat(
                world, world["status"].get("pos"), deadline=deadline):
            raise MinecraftError("unsafe_recovery_position", "无法确认角色已在安全地面")
        return self.context.survival.complete_recovery(world, quiet_since=quiet_since, life_sync=life_sync)

    def _targets(self, world):
        return rank_targets(world, limit=max(1, len(world.get("blocks", [])) + len(world.get("entities", []))))

    @staticmethod
    def _is_drop(target):
        return target.get("name") == "item" or target.get("type") == "item"

    def _pickup_reference(self, world, args):
        """按原观测辨识过期掉落物的 ID，由调用方使用新观察核验位置。"""
        entity_id = args.get("entity_id")
        pos = args.get("pos", [args.get(key) for key in ("x", "y", "z")])
        if entity_id is None and not valid_position(pos):
            return None
        references = []
        for record in world.get("entities", []):
            if not self._is_drop(record):
                continue
            if entity_id is not None and record.get("id") != entity_id:
                continue
            if entity_id is None and record.get("pos") != pos:
                continue
            stamp = (record.get("source") or {}).get("observed_at")
            if not stamp:
                continue
            # 使用记录当时的证据核验来源与维度。实际位置由本次 get_entities 返回。
            evidence = {**world, "blocks": [], "entities": [record]}
            references.extend(rank_targets(evidence, ["item"], now=stamp, limit=1))
        return references[0] if len(references) == 1 else None

    def _refresh_dig_target(self, world, pos):
        """过期证据只用于定位一次只读重查，不能直接用于挖掘。"""
        if not valid_position(pos, block=True):
            return None
        block = next((entry for entry in world.get("blocks", [])
                      if isinstance(entry, dict) and entry.get("pos") == pos), None)
        if block is None or not isinstance(block.get("source"), dict):
            return None
        now = parse_time(utc_now())
        try:
            age = (now - parse_time(block["source"].get("observed_at"))).total_seconds()
        except (ValueError, TypeError):
            return None
        if age < 0:
            return None
        # 只对该方块放宽证据时效，仍检查原始响应、维度和失效标记。
        evidence = {**world, "blocks": [block], "entities": []}
        previous = rank_targets(evidence, now=now, max_age_seconds=age, limit=1)
        if not previous or "dig" not in previous[0]:
            return None
        dimension = previous[0]["source"]["dimension"]
        expected = previous[0]["name"]
        current = self._observe(world, "get_block", {"pos": pos})
        # get_block 不附维度，重新查状态确认查询期间没有切换世界。
        status = self._observe(world, "status")
        if status.get("dimension") != dimension:
            raise MinecraftError("ungrounded_target", "重查目标方块时维度已改变")
        check_status(status)
        if not valid_position(current.get("pos"), block=True) or current["pos"] != pos:
            raise TransportError("get_block: 返回位置与重查目标不符")
        if current.get("name") != expected:
            raise MinecraftError("invalid_target", "重查发现目标方块已改变，请重新规划",
                                 {"pos": pos, "expected": expected, "actual": current.get("name")})
        return next((target for target in self._targets(world)
                     if target["kind"] == "block" and target["pos"] == pos), None)

    def _target(self, world, name, args):
        target_args = args.get("target", args)
        if not isinstance(target_args, dict):
            raise ValueError("target 必须是对象")
        block_pos = target_args.get("pos", [target_args.get(k) for k in ("x", "y", "z")])
        candidates = self._targets(world)
        if "entity_id" in target_args:
            matches = [target for target in candidates if target["kind"] == "entity"
                       and target["id"] == target_args["entity_id"]]
        elif name == "move_to":
            pos = target_args.get("pos")
            x, z = (pos[0], pos[2]) if pos is not None else (target_args.get("x"), target_args.get("z"))
            matches = [target for target in candidates if target["pos"][0] == x and target["pos"][2] == z
                       and (pos is None or target["pos"][1] == pos[1])
                       and ("y" not in target_args or target["pos"][1] == target_args["y"])]
        elif name in {"window/view", "window/act"} and isinstance(target_args.get("block"), str):
            matches = [target for target in candidates if target["kind"] == "block"
                       and target["name"] == target_args["block"]]
        else:
            matches = [target for target in candidates if target["kind"] == "block" and target["pos"] == block_pos]
        target = matches[0] if matches else None
        if target is None and name == "move_to":
            target = self._pickup_reference(world, target_args)
            if target is None and valid_position(block_pos, block=True):
                open_cells = rank_targets(world, ["air", "cave_air"], include_open_cells=True,
                                          limit=max(1, len(world.get("blocks", []))))
                target = next((cell for cell in open_cells if cell["pos"] == block_pos), None)
        if target is None and name == "dig":
            target = self._refresh_dig_target(world, block_pos)
        if target is None:
            raise MinecraftError("ungrounded_target", "目标没有当前维度中未过期的 API 观察证据")
        if name == "dig" and "dig" not in target:
            raise MinecraftError("invalid_target", "该目标不能用于采集")
        if target["kind"] == "entity":
            entity_id = target["id"]
            pickup = name == "move_to" and self._is_drop(target)
            item = dropped_item_name(target) if pickup else None
            if pickup and item is None:
                raise MinecraftError("invalid_target", "掉落物缺少可核验的物品名称")
            entities = self._observe(world, "get_entities", {"radius": 64}).get("entities")
            if not isinstance(entities, list):
                raise TransportError("get_entities: 实体列表无效")
            if not any(isinstance(entry, dict) and entry.get("id") == entity_id for entry in entities):
                raise MinecraftError("no_such_entity", "本次观察未找到该实体")
            target = next((entry for entry in self._targets(world)
                           if entry["kind"] == "entity" and entry["id"] == entity_id), None)
            if target is None:
                raise MinecraftError("no_such_entity", "实体已消失或其位置无法重新验证")
            if name == "move_to" and (self._is_drop(target) != pickup or (pickup and dropped_item_name(target) != item)):
                raise MinecraftError("no_such_entity", "刷新后实体与原移动目标不一致")
            if pickup:
                target["pickup_item"] = item
                timeout = args.get("timeout")
                args.clear()
                args.update(target["move_to"])
                if timeout is not None:
                    args["timeout"] = timeout
        return target

    def _prepare(self, world, name, args):
        inventory = world["inventory"]
        target = (self._target(world, name, args)
                  if name in {"dig", "move_to", "window/view", "window/act"} else None)
        check_survival(name, world["status"], inventory, target)
        if name == "craft":
            spec = prepare_craft(args, inventory)
            if spec["needs_table"] and not rank_targets(world, ["crafting_table"], radius=CRAFTING_TABLE_REACH):
                raise MinecraftError("need_crafting_table", "需要已观察到且在附近的工作台，背包中的工作台尚未放置")
        elif name == "dig":
            expected_item = args.pop("expected_item", None)
            if expected_item is not None and (not isinstance(expected_item, str) or not expected_item.strip()):
                raise ValueError("expected_item 必须为非空物品名称")
            spec = {"kind": "dig", "block": target["name"], "expected_item": expected_item}
            if args.get("collect", True) is not True:
                raise MinecraftError("unsupported_skill", "当前采集技能要求 collect=true 并验证背包")
            if inventory.get("empty_slots") == 0:
                raise MinecraftError("inventory_full", "采集前需要预留背包空间")
        elif name == "move_to" and target.get("pickup_item"):
            spec = {"kind": "inventory_gain", "item": target["pickup_item"], "count": 1}
        elif name == "move_to":
            walk = not world["status"].get("in_vehicle")
            spec = {"kind": "position", "pos": deepcopy(target["pos"]),
                    "range": args.get("range", 1 if walk else 2),
                    "horizontal": "entity_id" not in args and "pos" not in args and "y" not in args,
                    "walk": walk}
            if "entity_id" in args:
                spec["range"] = max(2, spec["range"])
        elif name == "place":
            item = args.get("item")
            if not isinstance(item, str) or inventory["counts"].get(item, 0) < 1:
                raise MinecraftError("missing_item", "没有可放置的物品")
            pos = args.get("pos")
            if pos is None and any(key in args for key in ("x", "y", "z")):
                pos = [args.get(key) for key in ("x", "y", "z")]
            if pos is not None and (
                    not valid_position(pos, block=True) or not any(
                    sum(abs(a - b) for a, b in zip(entry["pos"], pos)) == 1
                    for entry in self._targets(world) if entry["kind"] == "block")):
                raise MinecraftError("ungrounded_target", "放置坐标需要相邻的已观察支撑方块")
            spec = {"kind": "block_placed", "item": item, "pos": pos}
        elif name in {"use_item", "equip"}:
            spec = prepare_item_action(name, args, inventory)
        elif name in {"window/view", "window/act"}:
            if target["kind"] == "block":
                args["target"] = {"pos": target["pos"]}
            if name == "window/act":
                ops = args["ops"]
                if not ops or any(not isinstance(op, dict) or op.get("op") not in ("put", "take", "select", "text")
                                  for op in ops):
                    raise ValueError("window/act 需要有效的窗口操作")
                spec = {"kind": "window_ops", "ops": ops}
            else:
                spec = {"kind": "window_snapshot"}
        else:
            spec = {"kind": "server_ack"}
        return spec, target

    @staticmethod
    def _window_effects_match(ops, done, before, after):
        if not isinstance(done, list) or len(done) != len(ops):
            return False
        changes = Counter()
        for planned, applied in zip(ops, done):
            action = planned["op"]
            if not isinstance(applied, dict) or applied.get("op") != action:
                return False
            if action == "put":
                item, amount = applied.get("put"), applied.get("count")
                if (not isinstance(item, str) or item != planned.get("item")
                        or applied.get("to") != planned.get("to")
                        or type(amount) is not int or amount < 1):
                    return False
                changes[item] -= amount
            if action == "take":
                taken = applied.get("took")
                if applied.get("from") != planned.get("from") or not isinstance(taken, dict) or not taken:
                    return False
                for item, amount in taken.items():
                    if (not isinstance(item, str) or planned.get("item", item) != item
                            or type(amount) is not int or amount < 1):
                        return False
                    changes[item] += amount
        return all((after.get(item, 0) - before.get(item, 0)) * (1 if amount > 0 else -1) >= abs(amount)
                   for item, amount in changes.items() if amount)

    def _window_failure(self, context, verification):
        """服务端报告失败位置和窗口时，核对已完成的那部分操作。"""
        if context["spec"]["kind"] != "window_ops":
            return None
        uncertainty = context.get("uncertainty") or {}
        details = uncertainty.get("details") or {}
        index, done, window = details.get("failed_op"), details.get("done"), details.get("window")
        ops = context["spec"]["ops"]
        if (type(index) is not int or not 0 <= index < len(ops)
                or not isinstance(window, dict) or not isinstance(window.get("sections"), dict)
                or not self._window_effects_match(ops[:index], done, context["before"], verification["after"])):
            return None
        verification.update(resolved_after_uncertainty=True, verified_ops=index)
        error = {"code": "window_partial" if index else "window_rejected",
                 "message": "窗口操作已停止，请按当前窗口状态重新规划",
                 "details": {"failed_op": index, "cause": uncertainty["code"]}}
        return self._outcome("partial" if index else "failed", result={"done": done, "window": window},
                             error=error, verification=verification)

    def _matches(self, world, context, verification=None):
        spec, result = context["spec"], context["result"] or {}
        before, after = context["before"], world["inventory"]["counts"]
        if spec["kind"] == "dig":
            dug = result.get("dug")
            block_verified = dug == spec["block"]
            gained = result.get("gained")
            expected = spec["expected_item"]
            # 旧响应或丢失响应时，仍可依据原任务的已知产物核验背包。
            if "gained" not in result:
                legacy = {"stone": "cobblestone", "deepslate": "cobbled_deepslate", "coal_ore": "coal",
                          "grass_block": "dirt"}
                gained = {expected or legacy.get(spec["block"], spec["block"]): 1}
            collected = {}
            if isinstance(gained, dict):
                for item, reported in gained.items():
                    if isinstance(item, str) and item and type(reported) is int and reported > 0:
                        confirmed = min(reported, after.get(item, 0) - before.get(item, 0))
                        if confirmed > 0:
                            collected[item] = confirmed
            if verification is not None:
                verification.update(dug=dug, block_verified=block_verified, collected=collected,
                                    expected_item=expected)
            task_item_collected = expected in collected if expected else bool(collected)
            return task_item_collected and (block_verified or context["result"] is None)
        if spec["kind"] == "inventory_gain":
            return after.get(spec["item"], 0) - before.get(spec["item"], 0) >= spec["count"]
        if spec["kind"] == "window_ops":
            return self._window_effects_match(spec["ops"], result.get("done"), before, after)
        if spec["kind"] == "server_ack":
            return context["result"] is not None
        if spec["kind"] == "position":
            pos = world["status"].get("pos")
            if not valid_position(pos):
                return False
            axes = (0, 2) if spec["horizontal"] else (0, 1, 2)
            target = spec["pos"]
            distance = math.dist([pos[i] for i in axes], [target[i] for i in axes])
            if not spec.get("walk"):
                return distance <= spec["range"] + 0.1
            # goNear 可在三维近距离内直接返回；寻路终点则按脚下方块格判定。
            if not spec["horizontal"] and distance <= spec["range"] + 0.5:
                return True
            return math.dist([math.floor(pos[i]) for i in axes],
                             [math.floor(target[i]) for i in axes]) <= spec["range"]
        if spec["kind"] == "block_placed":
            # The planner may omit the cell and let the game pick one; the
            # response then carries where it actually landed.  Prefer that over
            # a placeholder spec position.
            pos = result.get("pos") or spec["pos"]
            if not valid_position(pos, block=True):
                return False
            block = self._observe(world, "get_block", {"pos": list(pos)})
            item = spec["item"]
            placed = block.get("name")
            matches = placed == item or (item == "torch" and placed == "wall_torch")
            return matches and after.get(item, 0) < before.get(item, 0)
        if spec["kind"] == "food_consumed":
            return after.get(spec["item"], 0) < before.get(spec["item"], 0)
        if spec["kind"] == "equipped":
            slot = spec["slot"]
            inventory = world["inventory"]
            item = (world["status"].get("held") or inventory.get("held")) if slot == "hand" else (
                world["status"].get("offhand") or inventory.get("offhand")) if slot == "off-hand" else (
                    inventory.get("armor") or {}).get({"torso": "chest"}.get(slot, slot))
            return isinstance(item, dict) and item.get("name") == spec["item"]
        return context["result"] is not None and isinstance(result.get("sections"), dict)

    def _verify(self, world, context, deadline):
        until = min(deadline if deadline is not None else float("inf"), self.clock() + self.seconds)
        verification = {"kind": context["spec"]["kind"], "before": deepcopy(context["before"]),
                        "attempts": 0, "verified": False}
        if context.get("uncertainty"):
            verification["uncertainty"] = deepcopy(context["uncertainty"])
        interruption = context.get("uncertainty") or {}
        interrupted_move = context["spec"]["kind"] == "position" and interruption.get("code") == "interrupted"
        for attempt in range(self.attempts):
            if self.clock() >= until:
                break
            verification["attempts"] += 1
            try:
                self._observe(world, "status")
                self._observe(world, "inventory")
                verification["after"] = deepcopy(world["inventory"]["counts"])
                status = world["status"]
                hint = context["result"] or context.get("uncertainty")
                emergency = self.inspect_safety(world, interruption=hint)
                if not (emergency or {}).get("life_changed"):
                    emergency = self._refresh_safety(world)
                if (interrupted_move and (not emergency or emergency["code"] == "hurt_emergency")
                        and status.get("ready") is True and status.get("alive") is True and not status.get("busy")
                        and status.get("dimension") == context["dimension"] and valid_position(status.get("pos"))
                        and not world["events"].get("has_more")):
                    # 服务端明确终止了移动，角色已空闲，可按实际落点结束核验。
                    verified = self._matches(world, context, verification)
                    verification.update(verified=verified, resolved_after_uncertainty=True)
                    if emergency:
                        verification["emergency_code"] = emergency["code"]
                    return self._outcome("success" if verified else "failed", result=context["result"],
                                         error=None if verified else emergency or interruption,
                                         verification=verification, emergency=emergency)
                if emergency:
                    # 获得物品与受伤可以同时发生；保留效果证据，但立即暂停普通动作。
                    verified = (not emergency["life_changed"] and status.get("ready") is True
                                and status.get("alive") is True and not status.get("busy")
                                and status.get("dimension") == context["dimension"]
                                and self._matches(world, context, verification))
                    verification["verified"] = verified
                    verification["emergency_code"] = emergency["code"]
                    return self._outcome("success" if verified else "unknown" if context["uncertain"]
                                         or emergency["life_changed"] else "failed",
                                         result=context["result"], error=None if verified else emergency,
                                         verification=verification, emergency=emergency)
                if status.get("ready") is not True or status.get("alive") is not True:
                    verification["error"] = {"code": "not_ready" if status.get("ready") is not True else "dead"}
                elif status.get("dimension") != context["dimension"]:
                    verification["error"] = {"code": "dimension_changed"}
                elif status.get("busy"):
                    verification["error"] = {"code": "busy"}
                elif self._matches(world, context, verification):
                    verification.update(verified=True, resolved_after_uncertainty=context["uncertain"])
                    return self._outcome("success", result=context["result"], verification=verification)
                else:
                    if window_failure := self._window_failure(context, verification):
                        return window_failure
                    verification["error"] = {"code": "postcondition_failed"}
            except (MinecraftError, TransportError, ValueError) as exc:
                verification["error"] = self._error(exc)
                emergency = self.inspect_safety(world, interruption=context["result"] or context.get("uncertainty"))
                if emergency:
                    return self._outcome("unknown", result=context["result"], error=emergency,
                                         verification=verification, emergency=emergency)
            if attempt + 1 < self.attempts and self.clock() + self.interval < until:
                self.sleep(self.interval)
        code = verification.get("error", {}).get("code", "verification_timeout")
        if code == "postcondition_failed" and verification.get("block_verified") and not context["uncertain"]:
            error = {"code": "expected_item_not_collected" if verification["collected"] else "pickup_pending",
                     "message": "方块已挖掉，目标物品尚未确认入袋，请检查掉落物",
                     "details": {key: verification[key] for key in ("dug", "collected", "expected_item")}}
            verification["error"] = error
            return self._outcome("partial", result=context["result"], error=error, verification=verification)
        # 响应丢失、验证请求失败或角色未恢复时，仍不能断言动作没有发生。
        unknown = context["uncertain"] or code != "postcondition_failed" or context["spec"]["kind"] == "window_ops"
        error = {"code": "uncertain_action" if unknown else "postcondition_failed",
                 "message": "动作结果尚未确认" if unknown else "重新观察未满足动作后置条件",
                 "details": verification.get("error", {})}
        return self._outcome("unknown" if unknown else "failed", result=context["result"],
                             error=error, verification=verification)

    def execute(self, decision, world, *, deadline=None):
        started = self.clock()
        try:
            if not isinstance(decision, dict):
                raise ValueError("decision 必须是对象")
            name, args = decision.get("action"), deepcopy(decision.get("args", {}))
            if not isinstance(name, str):
                raise ValueError("decision.action 必须是字符串")
            validate_action(name, args)
            if name in _ARGUMENTS and set(args) - _ARGUMENTS[name]:
                raise ValueError("动作包含当前技能未允许的参数")
            if name in _ADMIN:
                raise ValueError("管理操作不交给模型执行")
            if deadline is not None and self.clock() >= deadline:
                raise MinecraftError("time_budget", "时间预算已耗尽")
        except (ValueError, MinecraftError) as exc:
            return self._outcome("failed", error=self._error(exc), started=started)
        if not self.context.lock.acquire(blocking=False):
            return self._outcome("failed", error={"code": "busy", "message": "同一 Client 正在执行动作"})
        try:
            if name == "wait":
                delay = args.get("seconds", 1)
                if deadline is not None:
                    delay = min(delay, max(0, deadline - self.clock()))
                self.sleep(delay)
                return self._outcome("success", result={"waited": delay}, started=started)
            if name in (OBSERVE | QUERY_POST) - {"window/view"}:
                validate_observation(name, args)
                result = (self._probe_block(world, args) if name == "get_block"
                          else self._observe(world, name, args or None))
                return self._outcome("success", result=result, verification={"kind": "observation", "verified": True}, started=started)
            emergency = self.inspect_safety(world)
            if emergency:
                return self._outcome("failed", error=emergency, emergency=emergency, started=started)
            if self.has_pending:
                return self._outcome("unknown", error={"code": "pending_action", "message": "先核验上一个未知动作"})
            if name not in _SUPPORTED:
                raise MinecraftError("unsupported_skill", "当前执行技能尚未覆盖该动作", {"action": name})
            self._observe(world, "status")
            emergency = self.inspect_safety(world)
            if emergency:
                return self._outcome("failed", error=emergency, emergency=emergency, started=started)
            check_status(world["status"])
            self._observe(world, "inventory")
            # 先按已有证据绑定动态目标身份，再刷新威胁，避免移动坐标更新后丢失原实体。
            spec, target = self._prepare(world, name, args)
            emergency = self._refresh_safety(world)
            if emergency:
                return self._outcome("failed", error=emergency, emergency=emergency, started=started)
            context = {"decision": {**deepcopy(decision), "args": args}, "spec": spec,
                       "before": deepcopy(world["inventory"]["counts"]), "target": target,
                       "dimension": world["status"].get("dimension"), "result": None, "uncertain": False}
            if spec["kind"] == "dig" and spec["expected_item"] is not None:
                context["decision"]["args"] = {**args, "expected_item": spec["expected_item"]}
            if deadline is not None and self.clock() >= deadline:
                raise MinecraftError("time_budget", "前置检查后时间预算已耗尽")
            try:
                context["result"] = (self.api.observe(name, args) if name == "window/view"
                                     else self.api.act(name, args))
                if not isinstance(context["result"], dict):
                    context["result"] = None
                    raise TransportError("动作响应缺少结果对象")
                if name == "place":
                    record_observation(world, "place", context["result"], args=args)
            except TransportError as exc:
                context["uncertain"] = True
                context["uncertainty"] = self._error(exc)
            except MinecraftError as exc:
                http_status = exc.details.get("http_status", 0)
                if (exc.code in {"timeout", "interrupted", "dead"}
                        or (name == "window/act" and ("failed_op" in exc.details or exc.details.get("done")))
                        or (isinstance(http_status, int) and http_status >= 500)):
                    context["uncertain"] = True
                    context["uncertainty"] = self._error(exc)
                else:
                    if target and exc.code in {"path_not_found", "no_such_entity", "not_loaded"}:
                        invalidate_target(world, target, exc.code)
                    raise
            outcome = self._verify(world, context, deadline)
            outcome["elapsed_ms"] = round((self.clock() - started) * 1000, 3)
            outcome["executed_args"] = args
            if (outcome.get("emergency") or {}).get("life_changed"):
                self.context.pending = None
            elif outcome["status"] == "unknown":
                context["last_verification"] = deepcopy(outcome["verification"])
                self.context.pending = context
            elif target and (name == "dig" or outcome["status"] == "failed"):
                consumed = outcome["status"] == "success" or outcome["verification"].get("block_verified")
                invalidate_target(world, target, "consumed" if consumed else "verification_failed")
            return outcome
        except (MinecraftError, TransportError, ValueError) as exc:
            return self._outcome("failed", error=self._error(exc), started=started)
        finally:
            self.context.lock.release()

    def reconcile(self, world, *, deadline=None):
        """只重新观察，不重发未知动作；未确认时保留整个 Client 的动作屏障。"""
        if not self.context.lock.acquire(blocking=False):
            return self._outcome("unknown", error={"code": "busy", "message": "执行器忙碌"})
        try:
            context = self.context.pending
            if context is None:
                raise ValueError("没有待核验动作")
            emergency = self.inspect_safety(world)
            if emergency:
                if emergency["life_changed"]:
                    self.context.pending = None
                return self._outcome("unknown", result=context["result"], error=emergency,
                                     verification=context.get("last_verification"), emergency=emergency)
            started = self.clock()
            outcome = self._verify(world, context, deadline)
            outcome["elapsed_ms"] = round((self.clock() - started) * 1000, 3)
            if (outcome.get("emergency") or {}).get("life_changed"):
                self.context.pending = None
            if outcome["status"] in {"success", "partial"}:
                self.context.pending = None
                if context["target"] and context["decision"]["action"] == "dig":
                    invalidate_target(world, context["target"], "consumed")
            elif outcome["status"] == "failed" and outcome["verification"].get("resolved_after_uncertainty"):
                self.context.pending = None
            return outcome
        finally:
            self.context.lock.release()
