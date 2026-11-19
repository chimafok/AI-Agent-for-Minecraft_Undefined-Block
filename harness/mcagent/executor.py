"""成员 C 执行器：前置检查、单动作互斥、后置验证及未知结果核验。"""
from __future__ import annotations

import os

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
from .skills.survival import (PASSABLE, SOLID_FLOORS, SurvivalMonitor, check_status,
                             check_survival, prepare_item_action)
from .state import normalize_event_window

_CONTEXT_LOCK = Lock()


def _free_targets():
    """Allow targets that were not observed (member B override)."""
    return os.environ.get("MC_AGENT_FREE_TARGETS", "0") == "1"

# Actions the server acknowledges: success is the call returning, not a
# verified world state.  Attack is the common one here.
_SERVER_ACK_ACTIONS = {"attack", "shoot", "interact", "posture", "drop", "dismount"}
_SUPPORTED = {"dig", "craft", "move_to", "place", "equip", "use_item",
              "window/view", "window/act", "pillar"} | _SERVER_ACK_ACTIONS
_ADMIN = {"chat", "connect", "disconnect", "stop"}
# `evidence` is a local grounding proof (a get_block result the planner
# attached).  It never goes over the wire -- it is stripped just before the
# action is issued -- but it must be accepted as an argument here.
_ARGUMENTS = {
    "craft": {"item", "count"},
    "dig": {"pos", "x", "y", "z", "collect", "timeout", "evidence"},
    "move_to": {"pos", "x", "y", "z", "range", "timeout", "entity_id", "evidence"},
    "place": {"item", "pos", "x", "y", "z", "timeout", "evidence"},
    "equip": {"item", "slot"},
    "use_item": {"item"},
    "pillar": {"item"},
    "window/view": {"target"},
    "window/act": {"target", "ops"},
    "attack": {"entity_id"},
    "posture": {"sneak"},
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
                self._observe(world, endpoint, args)
            emergency = self.inspect_safety(world)
            if not (emergency or {}).get("life_changed") and world["events"].get("has_more"):
                raise MinecraftError("safety_history_incomplete", "安全事件尚有积压，不能恢复游戏动作")
            resolved = None
            pending = self.context.pending
            if (resolve_pending and pending and not (emergency or {}).get("life_changed")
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

    def execute_survival(self, decision, world, *, deadline):
        """只允许恢复控制器吃已有食物或走已验证撤退路径；不重放原未知动作。"""
        started, sent = self.clock(), False
        if not self.context.lock.acquire(blocking=False):
            return self._outcome("failed", error={"code": "busy"})
        result, uncertain = None, False
        try:
            name, args = decision.get("action"), deepcopy(decision.get("args", {}))
            allowed = {"use_item": {"item", "timeout"}, "move_to": {"pos", "range", "timeout"}}
            if name not in allowed or not isinstance(args, dict) or set(args) - allowed[name]:
                raise ValueError("恢复只允许指定食物或撤退坐标")
            validate_action(name, args)
            if (self.emergency or {}).get("code") not in {"hurt_emergency", "low_health", "nearby_hostile"}:
                raise MinecraftError("survival_not_recoverable", "当前状态不允许恢复动作")
            for endpoint, params in (("status", None), ("inventory", None),
                                     ("events", {"since": world.get("events", {}).get("last_seq", 0), "limit": 50}),
                                     ("get_entities", {"radius": 16, "types": ["hostile"]})):
                if self.clock() >= deadline:
                    raise MinecraftError("time_budget", "恢复动作预算耗尽")
                self._observe(world, endpoint, params)
            emergency = self.inspect_safety(world)
            if emergency["life_changed"]:
                return self._outcome("failed", error=emergency, emergency=emergency)
            if world["events"].get("has_more"):
                raise MinecraftError("safety_history_incomplete", "安全事件尚有积压，不能发送恢复动作")
            check_status(world["status"])
            before = deepcopy(world["inventory"]["counts"])
            if name == "use_item":
                spec = prepare_item_action(name, args, world["inventory"])
                if not self._validate_retreat(world, world["status"]["pos"], deadline):
                    raise MinecraftError("unsafe_recovery_position", "无法确认当前地面安全")
                if rank_targets(world, ["hostile"], radius=6, max_age_seconds=5,
                                limit=max(1, len(world.get("entities", [])))):
                    raise MinecraftError("retreat_required", "先撤离近身威胁再进食")
            else:
                target = args.get("pos")
                if not self._validate_retreat(world, target, deadline):
                    raise MinecraftError("no_verified_retreat", "撤退路径缺少地面或空间证据")
                threats = rank_targets(world, ["hostile"], radius=6, max_age_seconds=5,
                                       limit=max(1, len(world.get("entities", []))))
                if not threats:
                    outcome = self._outcome("success", result={"already_safe": True}, started=started)
                    outcome["action_sent"] = False
                    return outcome
                origin = world["status"]["pos"]
                if min(math.dist(target, t["pos"]) for t in threats) < min(math.dist(origin, t["pos"]) for t in threats) + 0.5:
                    raise MinecraftError("no_verified_retreat", "撤退位置没有增加威胁距离")
                spec = {"kind": "position", "pos": target, "range": 0.75, "horizontal": False}
            if self.clock() >= deadline:
                raise MinecraftError("time_budget", "恢复动作前预算耗尽")
            args["timeout"] = min(args.get("timeout", 5000 if name == "use_item" else 2000),
                                  max(1, int((deadline - self.clock()) * 1000)))
            sent = True
            try:
                result = self.api.act(name, args)
                if not isinstance(result, dict):
                    raise TransportError("恢复动作响应无效")
            except TransportError:
                uncertain = True
            except MinecraftError as exc:
                self.inspect_safety(world, interruption=self._error(exc))
                if exc.code in {"timeout", "interrupted", "dead"} or exc.details.get("http_status", 0) >= 500:
                    uncertain = True
                else:
                    raise
            context = {"before": before, "spec": spec, "result": result}
        except (MinecraftError, TransportError, ValueError) as exc:
            outcome = self._outcome("unknown" if sent and isinstance(exc, TransportError) else "failed",
                                    error=self._error(exc), emergency=self.emergency, started=started)
            outcome["action_sent"] = sent
            return outcome
        finally:
            self.context.lock.release()
        try:
            snapshot = self.recovery_snapshot(world, deadline=deadline)
            emergency = snapshot["emergency"]
            verified = not emergency["life_changed"] and self._matches(world, context)
            outcome = self._outcome("success" if verified else "unknown" if uncertain else "failed",
                                    result=result, error=None if verified else {"code": "postcondition_failed"},
                                    verification={"verified": verified, "before": before,
                                                  "after": deepcopy(world["inventory"]["counts"])},
                                    emergency=emergency if emergency["life_changed"] else None, started=started)
        except (MinecraftError, TransportError, ValueError) as exc:
            outcome = self._outcome("unknown", result=result, error=self._error(exc), started=started)
        outcome["action_sent"] = sent
        return outcome

    def drop_pending(self):
        """Give up on an unconfirmed action instead of parking the whole run.

        An action whose result cannot be verified is treated as failed: the
        bot re-observes and tries the next step.  Parking here is what made the
        agent quit after a single uncertain placement.
        """
        self.context.pending = None
        return True

    def complete_survival_recovery(self, world, *, quiet_since, life_sync=False):
        if self.has_pending:
            raise MinecraftError("survival_recovered_pending", "原动作仍未确认，不能恢复普通任务")
        self.context.survival.complete_recovery(world, quiet_since=quiet_since, life_sync=life_sync)

    @staticmethod
    def _ledger_evidence(world, target_args):
        """Find A's get_block record for this cell in the observation ledger."""
        pos = target_args.get("pos")
        if pos is None:
            pos = [target_args.get("x"), target_args.get("y"), target_args.get("z")]
        if not (isinstance(pos, list) and len(pos) == 3
                and all(isinstance(v, (int, float)) for v in pos)):
            return None
        cell = [int(math.floor(v)) for v in pos]
        for entry in (world.get("observations") or {}).values():
            if entry.get("endpoint") != "get_block":
                continue
            args = entry.get("args") or {}
            args_pos = args.get("pos")
            if not (isinstance(args_pos, list) and len(args_pos) == 3):
                continue
            if [int(math.floor(v)) for v in args_pos] != cell:
                continue
            result = entry.get("result") or {}
            return {"endpoint": "get_block", "name": result.get("name"),
                    "pos": cell}
        return None

    @staticmethod
    def _evidence_target(world, name, target_args, evidence):
        """Build a target from a live get_block proof, or None if invalid."""
        if not isinstance(evidence, dict):
            # B asks A for one more look and records the answer as ordinary
            # observation data; that record grounds the cell just as well.
            evidence = Executor._ledger_evidence(world, target_args)
        if not isinstance(evidence, dict):
            return None
        if evidence.get("endpoint") != "get_block":
            return None
        block_name = evidence.get("name")
        proof_pos = evidence.get("pos")
        if not (isinstance(block_name, str) and block_name):
            return None
        is_air = block_name in {"air", "cave_air", "void_air"}
        # Walking into open air is legitimate (and is how wandering works);
        # digging it never is.
        if is_air and name != "move_to":
            return None
        if not (isinstance(proof_pos, list) and len(proof_pos) == 3):
            return None
        pos = target_args.get("pos")
        if pos is None:
            pos = [target_args.get("x"), target_args.get("y"), target_args.get("z")]
        if not (isinstance(pos, list) and len(pos) == 3
                and all(isinstance(v, (int, float)) for v in pos)):
            return None
        if [math.floor(v) for v in pos] != [math.floor(v) for v in proof_pos]:
            return None
        cell = [int(math.floor(v)) for v in pos]
        return {"kind": "block", "name": block_name, "pos": cell, "distance": 0,
                "dig": {"pos": cell, "collect": True},
                "move_to": {"pos": cell, "range": 2}}

    def _targets(self, world):
        return rank_targets(world, limit=max(1, len(world.get("blocks", [])) + len(world.get("entities", []))))

    def _target(self, world, name, args, evidence=None):
        target_args = args.get("target", args)
        if evidence is None:
            evidence = target_args.get("evidence")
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
            # The strategy may compute a cell itself, but only after verifying
            # it live with get_block and shipping the proof: that keeps the
            # grounding guarantee while allowing computed targets.
            proof = self._evidence_target(world, name, target_args, evidence)
            if proof is not None:
                return proof
            if _free_targets():
                if "entity_id" in target_args:
                    return {"kind": "entity", "name": "free",
                            "id": target_args["entity_id"], "pos": [], "distance": 0,
                            "move_to": {"entity_id": target_args["entity_id"], "range": 2}}
                point = None
                if pos is not None:
                    point = list(pos)
                elif "x" in target_args and "z" in target_args:
                    here = (world.get("status") or {}).get("pos") or [0, 64, 0]
                    point = [target_args["x"], target_args.get("y", here[1]), target_args["z"]]
                if point is not None:
                    return {"kind": "block", "name": "free", "pos": point, "distance": 0,
                            "dig": {"pos": point, "collect": True},
                            "move_to": {"pos": point, "range": 2}}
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
        target = (self._target(world, name, args, evidence=args.get("evidence"))
                  if name in {"dig", "move_to", "window/view"} else None)
        check_survival(name, world["status"], inventory, target)
        if name == "craft":
            spec = prepare_craft(args, inventory)
            if spec["needs_table"] and not any(target["distance"] <= 4.5
                                               for target in rank_targets(world, ["crafting_table"])):
                raise MinecraftError("need_crafting_table", "需要已观察到且在附近的工作台，背包中的工作台尚未放置")
        elif name == "dig":
            drops = {"stone": "cobblestone", "deepslate": "cobbled_deepslate", "coal_ore": "coal",
                     "grass_block": "dirt"}
            if _free_targets() and target.get("name") == "free":
                spec = {"kind": "free"}
            else:
                spec = {"kind": "inventory_gain", "item": drops.get(target["name"], target["name"]), "count": 1}
            if args.get("collect", True) is not True:
                raise MinecraftError("unsupported_skill", "当前采集技能要求 collect=true 并验证背包")
            if inventory.get("empty_slots") == 0:
                raise MinecraftError("inventory_full", "采集前需要预留背包空间")
        elif name == "move_to":
            walk = target.get("type") != "item" and not world["status"].get("in_vehicle")
            spec = {"kind": "position", "pos": deepcopy(target["pos"]),
                    "range": args.get("range", 1 if walk else 2),
                    "horizontal": "entity_id" not in args and "pos" not in args and "y" not in args,
                    "walk": walk}
            if "entity_id" in args:
                spec["range"] = max(2, spec["range"])
        elif name == "pillar":
            item = args.get("item")
            if not isinstance(item, str) or inventory["counts"].get(item, 0) < 1:
                raise MinecraftError("missing_item", "叠方块需要背包里有该方块")
            spec = {"kind": "inventory_spend", "item": item, "count": 1}
        elif name == "place":
            item = args.get("item")
            if not isinstance(item, str) or inventory["counts"].get(item, 0) < 1:
                raise MinecraftError("missing_item", "没有可放置的物品")
            pos = args.get("pos")
            if pos is None and any(key in args for key in ("x", "y", "z")):
                pos = [args.get(key) for key in ("x", "y", "z")]
            if pos is not None and not _free_targets() and (
                    not valid_position(pos, block=True) or not any(
                    sum(abs(a - b) for a, b in zip(entry["pos"], pos)) == 1
                    for entry in self._targets(world) if entry["kind"] == "block")):
                raise MinecraftError("ungrounded_target", "放置坐标需要相邻的已观察支撑方块")
            spec = {"kind": "block_placed", "item": item, "pos": pos}
        elif name in _SERVER_ACK_ACTIONS:
            spec = {"kind": "server_ack", "action": name}
        elif name == "window/act":
            # Smelting: put input and fuel, take the output.  Verification is
            # the inventory delta, which is the honest signal here.
            ops = args.get("ops")
            if not isinstance(ops, list) or not ops:
                raise ValueError("window/act 需要有效的窗口操作")
            if any(not isinstance(op, dict) or op.get("op") not in ("put", "take", "select", "text")
                   for op in ops):
                raise ValueError("window/act 操作不合法")
            spec = {"kind": "window_ops", "ops": ops}
        elif name in {"use_item", "equip"}:
            spec = prepare_item_action(name, args, inventory)
        else:
            spec = {"kind": "window_snapshot"}
        return spec, target

    def _matches(self, world, context):
        spec, result = context["spec"], context["result"] or {}
        before, after = context["before"], world["inventory"]["counts"]
        if spec["kind"] in ("free", "server_ack"):
            return True
        if spec["kind"] == "inventory_gain":
            return after.get(spec["item"], 0) - before.get(spec["item"], 0) >= spec["count"]
        if spec["kind"] == "inventory_spend":
            return before.get(spec["item"], 0) - after.get(spec["item"], 0) >= spec["count"]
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
            return block.get("name") == spec["item"] and after.get(spec["item"], 0) < before.get(spec["item"], 0)
        if spec["kind"] == "window_ops":
            # Smelting takes a while; success is the output appearing in the
            # bag, not the window call returning.
            for op in spec.get("ops") or []:
                if op.get("op") != "take" or not op.get("item"):
                    continue
                item = op["item"]
                if after.get(item, 0) > before.get(item, 0):
                    return True
                if item.endswith("_ingot"):
                    # raw input consumed and output pending still counts as
                    # progress; the furnace window reports the rest.
                    pass
            return False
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
                hint = context["result"] or context.get("uncertainty")
                emergency = self.inspect_safety(world, interruption=hint)
                if not (emergency or {}).get("life_changed"):
                    emergency = self._refresh_safety(world)
                if emergency:
                    # 获得物品与受伤可以同时发生；保留效果证据，但立即暂停普通动作。
                    verified = (not emergency["life_changed"] and status.get("ready") is True
                                and status.get("alive") is True and not status.get("busy")
                                and status.get("dimension") == context["dimension"]
                                and self._matches(world, context))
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
                elif self._matches(world, context):
                    verification.update(verified=True, resolved_after_uncertainty=context["uncertain"])
                    return self._outcome("success", result=context["result"], verification=verification)
                else:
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
            if deadline is not None and self.clock() >= deadline:
                raise MinecraftError("time_budget", "前置检查后时间预算已耗尽")
            try:
                # Strip the local proof before it reaches the game API.
                wire_args = {key: value for key, value in args.items()
                             if key != "evidence"}
                context["result"] = (self.api.observe(name, wire_args) if name == "window/view"
                                     else self.api.act(name, wire_args))
                if not isinstance(context["result"], dict):
                    raise TransportError("动作响应缺少结果对象")
                if name == "place":
                    record_observation(world, "place", context["result"], args=args)
            except TransportError as exc:
                context["uncertain"] = True
                context["uncertainty"] = self._error(exc)
            except MinecraftError as exc:
                http_status = exc.details.get("http_status", 0)
                if exc.code in {"timeout", "interrupted", "dead"} or (isinstance(http_status, int) and http_status >= 500):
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
            if outcome["status"] == "success":
                self.context.pending = None
                if context["target"] and context["decision"]["action"] == "dig":
                    invalidate_target(world, context["target"], "consumed")
            return outcome
        finally:
            self.context.lock.release()
