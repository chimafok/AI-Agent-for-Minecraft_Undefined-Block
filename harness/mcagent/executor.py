"""成员 C 执行器：前置检查、单动作互斥、后置验证及未知结果核验。"""
from __future__ import annotations

import math
import time
from copy import deepcopy
from threading import Lock

from .api import (ACTIONS, OBSERVE, QUERY_POST, MinecraftError, TransportError,
                  valid_position, validate_action, validate_observation)
from .exploration import invalidate_target, rank_targets
from .perception import normalize_inventory, record_observation
from .recovery import sanitize
from .skills.crafting import prepare_craft
from .skills.survival import check_status, check_survival, prepare_item_action

_CONTEXT_LOCK = Lock()
_SUPPORTED = {"dig", "craft", "move_to", "place", "equip", "use_item", "window/view"}
_ADMIN = {"chat", "connect", "disconnect", "stop"}
_ARGUMENTS = {
    "craft": {"item", "count"},
    "dig": {"pos", "x", "y", "z", "collect", "timeout"},
    "move_to": {"pos", "x", "y", "z", "range", "timeout", "entity_id"},
    "place": {"item", "pos", "x", "y", "z", "timeout"},
    "equip": {"item", "slot"},
    "use_item": {"item"},
    "window/view": {"target"},
    "wait": {"seconds"},
}


class _ClientExecution:
    def __init__(self):
        self.lock = Lock()
        self.pending = None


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
                api._mcagent_execution = _ClientExecution()
            self.context = api._mcagent_execution

    @property
    def has_pending(self):
        return self.context.pending is not None

    @property
    def pending_decision(self):
        return deepcopy(self.context.pending["decision"]) if self.has_pending else None

    def _error(self, exc):
        return sanitize({"code": getattr(exc, "code", "transport_error" if isinstance(exc, TransportError)
                                         else "invalid_decision"),
                         "message": str(exc)[:500], "details": deepcopy(getattr(exc, "details", {}))},
                        (getattr(self.api, "token", None),))

    def _outcome(self, status, *, result=None, error=None, verification=None, started=None):
        return sanitize({"status": status, "result": result, "error": error,
                         "verification": verification or {},
                         "elapsed_ms": round((self.clock() - started) * 1000, 3) if started is not None else 0},
                        (getattr(self.api, "token", None),))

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
        record_observation(world, endpoint, result, args=args)
        return result

    def _targets(self, world):
        return rank_targets(world, limit=max(1, len(world.get("blocks", [])) + len(world.get("entities", []))))

    def _target(self, world, name, args):
        target_args = args.get("target", args)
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
        else:
            pos = target_args.get("pos", [target_args.get(k) for k in ("x", "y", "z")])
            matches = [target for target in candidates if target["kind"] == "block" and target["pos"] == pos]
        if not matches:
            raise MinecraftError("ungrounded_target", "目标没有当前维度中未过期的 API 观察证据")
        target = matches[0]
        if name == "dig" and "dig" not in target:
            raise MinecraftError("invalid_target", "该目标不能用于采集")
        if target["kind"] == "entity":
            # 移动物体在执行前按 ID 刷新；掉落物使用刷新后的坐标走近。
            self._observe(world, "get_entities", {"radius": 64})
            target = next((entry for entry in self._targets(world)
                           if entry["kind"] == "entity" and entry["id"] == target["id"]), None)
            if target is None:
                raise MinecraftError("no_such_entity", "实体已消失或其位置无法重新验证")
            if name == "move_to" and target.get("type") == "item":
                args.clear()
                args.update(target["move_to"])
        return target

    def _prepare(self, world, name, args):
        inventory = world["inventory"]
        target = self._target(world, name, args) if name in {"dig", "move_to", "window/view"} else None
        check_survival(name, world["status"], inventory, target)
        if name == "craft":
            spec = prepare_craft(args, inventory)
            if spec["needs_table"] and not any(target["distance"] <= 4.5
                                               for target in rank_targets(world, ["crafting_table"])):
                raise MinecraftError("need_crafting_table", "需要已观察到且在附近的工作台，背包中的工作台尚未放置")
        elif name == "dig":
            drops = {"stone": "cobblestone", "deepslate": "cobbled_deepslate", "coal_ore": "coal"}
            spec = {"kind": "inventory_gain", "item": drops.get(target["name"], target["name"]), "count": 1}
            if args.get("collect", True) is not True:
                raise MinecraftError("unsupported_skill", "当前采集技能要求 collect=true 并验证背包")
            if inventory.get("empty_slots") == 0:
                raise MinecraftError("inventory_full", "采集前需要预留背包空间")
        elif name == "move_to":
            spec = {"kind": "position", "pos": deepcopy(target["pos"]),
                    "range": args.get("range", 2),
                    "horizontal": "entity_id" not in args and "pos" not in args and "y" not in args}
            if "entity_id" in args:
                spec["range"] = max(2, spec["range"])
        elif name == "place":
            item = args.get("item")
            if not isinstance(item, str) or inventory["counts"].get(item, 0) < 1:
                raise MinecraftError("missing_item", "没有可放置的物品")
            pos = args.get("pos")
            if pos is None and any(key in args for key in ("x", "y", "z")):
                pos = [args.get(key) for key in ("x", "y", "z")]
            if pos is not None and (not valid_position(pos, block=True) or not any(
                    sum(abs(a - b) for a, b in zip(entry["pos"], pos)) == 1
                    for entry in self._targets(world) if entry["kind"] == "block")):
                raise MinecraftError("ungrounded_target", "放置坐标需要相邻的已观察支撑方块")
            spec = {"kind": "block_placed", "item": item, "pos": pos}
        elif name in {"use_item", "equip"}:
            spec = prepare_item_action(name, args, inventory)
        else:
            spec = {"kind": "window_snapshot"}
        return spec, target

    def _matches(self, world, context):
        spec, result = context["spec"], context["result"] or {}
        before, after = context["before"], world["inventory"]["counts"]
        if spec["kind"] == "inventory_gain":
            return after.get(spec["item"], 0) - before.get(spec["item"], 0) >= spec["count"]
        if spec["kind"] == "position":
            pos = world["status"].get("pos")
            if not valid_position(pos):
                return False
            axes = (0, 2) if spec["horizontal"] else (0, 1, 2)
            return math.sqrt(sum((pos[i] - spec["pos"][i]) ** 2 for i in axes)) <= spec["range"] + 0.1
        if spec["kind"] == "block_placed":
            pos = spec["pos"] or result.get("pos")
            if not valid_position(pos, block=True):
                return False
            block = self._observe(world, "get_block", {"pos": list(pos)})
            return block.get("name") == spec["item"] and after.get(spec["item"], 0) < before.get(spec["item"], 0)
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
        for attempt in range(self.attempts):
            if self.clock() >= until:
                break
            verification["attempts"] += 1
            try:
                self._observe(world, "status")
                self._observe(world, "inventory")
                verification["after"] = deepcopy(world["inventory"]["counts"])
                status = world["status"]
                if status.get("ready") is not True or status.get("alive") is not True:
                    verification["error"] = {"code": "not_ready" if status.get("ready") is not True else "dead"}
                elif status.get("dimension") != context["dimension"]:
                    verification["error"] = {"code": "dimension_changed"}
                elif status.get("busy"):
                    verification["error"] = {"code": "busy"}
                elif self._matches(world, context):
                    verification.update(verified=True, resolved_after_uncertainty=context["uncertain"])
                    return self._outcome("success", result=context["result"], verification=verification)
                else:
                    verification["error"] = {"code": "postcondition_failed"}
            except (MinecraftError, TransportError, ValueError) as exc:
                verification["error"] = self._error(exc)
            if attempt + 1 < self.attempts and self.clock() + self.interval < until:
                self.sleep(self.interval)
        code = verification.get("error", {}).get("code", "verification_timeout")
        # 响应丢失、验证请求失败或角色未恢复时，仍不能断言动作没有发生。
        unknown = context["uncertain"] or code != "postcondition_failed"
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
                if name == "get_block":
                    self._target(world, name, args)
                result = self._observe(world, name, args or None)
                return self._outcome("success", result=result, verification={"kind": "observation", "verified": True}, started=started)
            if self.has_pending:
                return self._outcome("unknown", error={"code": "pending_action", "message": "先核验上一个未知动作"})
            if name not in _SUPPORTED:
                raise MinecraftError("unsupported_skill", "当前执行技能尚未覆盖该动作", {"action": name})
            self._observe(world, "status")
            check_status(world["status"])
            self._observe(world, "inventory")
            spec, target = self._prepare(world, name, args)
            context = {"decision": {**deepcopy(decision), "args": args}, "spec": spec,
                       "before": deepcopy(world["inventory"]["counts"]), "target": target,
                       "dimension": world["status"].get("dimension"), "result": None, "uncertain": False}
            if deadline is not None and self.clock() >= deadline:
                raise MinecraftError("time_budget", "前置检查后时间预算已耗尽")
            try:
                context["result"] = (self.api.observe(name, args) if name == "window/view"
                                     else self.api.act(name, args))
                if not isinstance(context["result"], dict):
                    raise TransportError("动作响应缺少结果对象")
                if name == "place":
                    record_observation(world, "place", context["result"], args=args)
            except TransportError as exc:
                context["uncertain"] = True
                context["uncertainty"] = self._error(exc)
            except MinecraftError as exc:
                http_status = exc.details.get("http_status", 0)
                if exc.code in {"timeout", "interrupted"} or (isinstance(http_status, int) and http_status >= 500):
                    context["uncertain"] = True
                    context["uncertainty"] = self._error(exc)
                else:
                    if target and exc.code in {"path_not_found", "no_such_entity", "not_loaded"}:
                        invalidate_target(world, target, exc.code)
                    raise
            outcome = self._verify(world, context, deadline)
            outcome["elapsed_ms"] = round((self.clock() - started) * 1000, 3)
            outcome["executed_args"] = args
            if outcome["status"] == "unknown":
                self.context.pending = context
            elif target and (name == "dig" or outcome["status"] == "failed"):
                invalidate_target(world, target, "consumed" if outcome["status"] == "success" else "verification_failed")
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
            outcome = self._verify(world, context, deadline)
            if outcome["status"] == "success":
                self.context.pending = None
                if context["target"] and context["decision"]["action"] == "dig":
                    invalidate_target(world, context["target"], "consumed")
            return outcome
        finally:
            self.context.lock.release()
