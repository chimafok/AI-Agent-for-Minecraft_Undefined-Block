"""Execute one official game action at a time and verify its effects."""
from __future__ import annotations

import math
import time
from collections import Counter, deque
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Lock

from .api import (ACTIONS, OBSERVE, QUERY_POST, MinecraftError, TransportError,
                  valid_position, validate_action, validate_observation)
from .exploration import invalidate_target, rank_targets
from .perception import normalize_inventory, parse_time, record_observation, utc_now
from .recovery import sanitize
from .skills.combat import PROJECTILE_RANGE, RETREAT_DISTANCE, attacker_ids, nearby_hostiles, within_defense_reach
from .skills.crafting import prepare_craft
from .skills.mining import MINED_MATERIALS, drop_item
from .skills.navigation import (ESCAPE_RUN_LENGTH, MAX_LOCAL_DROP, OPEN, SCOUT_RETURN_RADIUS, WAYPOINT_RADIUS,
                                chunk_at, dry_support, enemy_gap, escape_runs, has_cover, local_control, scout_destinations,
                                passed_escape_waypoint, step_clearance)
from .skills.swimming import in_water, swim_progress
from .skills.survival import check_status, prepare_item_action
from .task_graph import TOOL_FOR_BLOCK, has_tool
from .skills.workstations import stations, within_reach
from .state import normalize_event_window

_CONTEXT_LOCK = Lock()


_ACK_ACTIONS = {"attack", "shoot", "interact", "posture", "drop", "dismount"}
_SUPPORTED = {"dig", "craft", "move_to", "place", "equip", "use_item",
              "window/view", "window/act", "pillar", "control"} | _ACK_ACTIONS
_ADMIN = {"chat", "connect", "disconnect", "stop"}
_INTERRUPTIBLE_WORK = {"move_to", "dig", "place", "craft", "window/view", "window/act"}
_ARGUMENTS = {
    "craft": {"item", "count", "station_pos"},
    "dig": {"pos", "x", "y", "z", "collect", "timeout", "expected_item"},
    "move_to": {"pos", "x", "y", "z", "range", "timeout", "entity_id", "arrive_within", "scout",
                "land_on_block", "retreat", "escape_from", "waypoint"},
    "control": {"forward", "jump", "sprint", "yaw", "ms", "land_at", "shore_at", "swim_search",
                "check_landing", "escape_from", "escape_route"},
    "place": {"item", "pos", "x", "y", "z", "timeout"},
    "equip": {"item", "slot"},
    "use_item": {"item"},
    "pillar": {"item"},
    "window/view": {"target"},
    "window/act": {"target", "ops"},
    "wait": {"seconds"},
}


class _ClientExecution:
    def __init__(self):
        self.lock = Lock()
        self.pending = None


class ActionManager:
    def __init__(self, api, *, sleep=time.sleep, clock=time.monotonic,
                 verification_attempts=3, verification_interval=0.25,
                 verification_seconds=5, defend_while_working=False):
        if (not isinstance(verification_attempts, int) or isinstance(verification_attempts, bool)
                or verification_attempts < 1):
            raise ValueError("verification_attempts 必须是正整数")
        if any(not isinstance(v, (int, float)) or isinstance(v, bool) or not math.isfinite(v)
               or v < 0 for v in (verification_interval, verification_seconds)) or verification_seconds == 0:
            raise ValueError("验证间隔和时间上限必须是有限有效数值")
        self.api, self.sleep, self.clock = api, sleep, clock
        self.attempts, self.interval, self.seconds = verification_attempts, verification_interval, verification_seconds
        self.defend_while_working = defend_while_working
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

    def reset_session(self):
        """Discard a pending action once the server confirms a new character life."""
        with self.context.lock:
            self.context.pending = None

    def _error(self, exc):
        return sanitize({"code": getattr(exc, "code", "transport_error" if isinstance(exc, TransportError)
                                         else "invalid_decision"),
                         "message": str(exc)[:500], "details": deepcopy(getattr(exc, "details", {}))},
                        (getattr(self.api, "token", None),))

    def _outcome(self, status, *, result=None, error=None, verification=None, started=None):
        row = {"status": status, "result": result, "error": error,
                         "verification": verification or {},
                         "elapsed_ms": round((self.clock() - started) * 1000, 3) if started is not None else 0}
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

    def _targets(self, world):
        return rank_targets(world, limit=max(1, len(world.get("blocks", [])) + len(world.get("entities", []))))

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
            item = drop_item(target) if pickup else None
            entities = self._observe(world, "get_entities", {"radius": 64}).get("entities")
            if not isinstance(entities, list):
                raise TransportError("get_entities: 实体列表无效")
            if not any(isinstance(entry, dict) and entry.get("id") == entity_id for entry in entities):
                raise MinecraftError("no_such_entity", "本次观察未找到该实体")
            target = next((entry for entry in self._targets(world)
                           if entry["kind"] == "entity" and entry["id"] == entity_id), None)
            if target is None:
                raise MinecraftError("no_such_entity", "实体已消失或其位置无法重新验证")
            if name == "move_to" and (self._is_drop(target) != pickup or (pickup and drop_item(target) != item)):
                raise MinecraftError("no_such_entity", "刷新后实体与原移动目标不一致")
            if pickup:
                if item is not None:
                    target["pickup_item"] = item
                timeout = args.get("timeout")
                args.clear()
                args.update(target["move_to"])
                if timeout is not None:
                    args["timeout"] = timeout
        return target

    def _check_local_landing(self, world, origin, landing, stride, *, known, parallel=False):
        x, y, z = origin
        sx, sy, sz = landing
        dx, dz = (sx - x) // stride, (sz - z) // stride
        floors, clearance = [], []
        for step in range(1, stride + 1):
            bx, bz = x + step * dx, z + step * dz
            floors.append((bx, sy - 1, bz))
            clearance.extend(step_clearance(origin, (bx, sy, bz)))
        self._check_footing(world, floors, clearance, known=known, parallel=parallel)

    def _check_footing(self, world, floors, clearance, *, known, parallel=False):
        def block_at(cell):
            if cell not in known:
                known[cell] = self._observe(world, "get_block", {"pos": list(cell)})
            return known[cell]

        missing = [cell for cell in dict.fromkeys(floors + clearance) if cell not in known]
        if parallel and len(missing) > 1:
            requests = [{"pos": list(cell)} for cell in missing]
            with ThreadPoolExecutor(max_workers=len(requests)) as pool:
                replies = list(pool.map(lambda args: self.api.observe("get_block", args), requests))
            for cell, args, block in zip(missing, requests, replies):
                if not isinstance(block, dict):
                    raise TransportError("get_block: API result 必须是对象")
                record_observation(world, "get_block", block, args=args)
                known[cell] = block
        if any(not dry_support(block_at(cell)) for cell in floors):
            raise MinecraftError("path_not_found", "路線缺少乾燥的落腳支撐")
        if any(block_at(cell).get("name") not in OPEN for cell in clearance):
            raise MinecraftError("path_not_found", "落腳處沒有足夠的空間")

    def _escape_landing(self, world, wanted, enemies, *, linked=False):
        pos = world["status"]["pos"]
        origin = tuple(map(math.floor, pos))
        if in_water(world["status"]):
            raise MinecraftError("water_state_changed", "撤退時進入水域")
        evidence = rank_targets(world, radius=5, limit=256, max_age_seconds=5, include_open_cells=True)
        blocks = {tuple(block["pos"]): block for block in evidence if block["kind"] == "block"}
        alternatives = [tuple(args["land_at"]) for args in escape_runs(pos, blocks, enemies)]
        blocked = None
        for landing in dict.fromkeys((tuple(wanted), *alternatives)):
            dx, dy, dz = (target - start for target, start in zip(landing, origin))
            stride = abs(dx) + abs(dz)
            gain = enemy_gap((landing[0] + 0.5, landing[1], landing[2] + 0.5), enemies) - enemy_gap(pos, enemies)
            if (dx and dz or not -MAX_LOCAL_DROP <= dy <= 1 or not 1 <= stride <= (1 if dy else ESCAPE_RUN_LENGTH)
                    or (dy and world["status"].get("on_ground") is False)
                    or gain < (-0.2 if linked and landing == tuple(wanted) else 0.01)):
                continue
            try:
                self._check_local_landing(world, origin, landing, stride, known=blocks, parallel=True)
            except MinecraftError as exc:
                if exc.code not in {"path_not_found", "not_loaded"}:
                    raise
                blocked = exc
            else:
                return list(landing)
        if blocked:
            raise blocked
        raise MinecraftError("local_step_changed", "目前位置找不到可遠離敵怪的乾燥路段")

    def _hold_escape(self, world, args, spec, deadline):
        """Keep steering along verified waypoints while the API holds forward."""
        first_result = None
        following = deque(spec.get("escape_route", ()))
        planned_segments = 1 + len(following)
        holds = []
        for _ in range(planned_segments):
            target = spec["pos"]
            start = world["status"]["pos"]
            across = 2 if math.floor(start[0]) != target[0] else 0
            expires = self.clock() + args["ms"] / 1000
            result = self.api.act("control", args)
            if first_result is None:
                first_result = result
            if not isinstance(result, dict) or not result.get("held"):
                return result
            holds.append({"target": target, "ms": args["ms"]})
            reached = False
            for _ in range(1 + math.ceil(args["ms"] / 50)):
                if deadline is not None and self.clock() >= deadline:
                    break
                status = self._observe(world, "status")
                pos = status.get("pos")
                if (status.get("alive") is not True or status.get("ready") is not True
                        or status.get("dimension") != spec["dimension"]
                        or in_water(status) or not valid_position(pos)
                        or math.floor(pos[across]) != target[across] or pos[1] < target[1] - 0.75):
                    break
                reached = passed_escape_waypoint(start, target, pos, status.get("on_ground"))
                remaining = expires - self.clock()
                if reached or remaining <= 0 or not status.get("held_controls"):
                    break
                self.sleep(min(0.05, remaining))
            status = world["status"]
            if reached:
                while following and tuple(following[0]) == tuple(map(math.floor, pos)):
                    following.popleft()
            if reached and following and (deadline is None or self.clock() < deadline):
                direction = following.popleft()
                # Use the already observed pursuers during hand-off. A fresh
                # entity request for the outcome runs after the held segments.
                enemies = [mob["pos"] for mob in nearby_hostiles(world)] or spec["escape_from"]
                try:
                    landing = self._escape_landing(world, direction, enemies, linked=True)
                except MinecraftError as exc:
                    if exc.code not in {"path_not_found", "local_step_changed", "not_loaded", "water_state_changed"}:
                        raise
                else:
                    if landing != direction:
                        following.clear()
                    sprint = (status.get("food") or 0) > 6 and landing[1] <= math.floor(pos[1])
                    args = local_control(pos, landing, sprint=sprint)
                    args.pop("land_at")
                    args.update(wait=False, stop_on=["death"])
                    spec["pos"] = landing
                    continue
            if status.get("held_controls") and status.get("alive") is True and status.get("ready") is True:
                self.api.act("control", {"wait": False})
            break
        return {**first_result, "holds": holds}

    def _verify_pursuit(self, world, spec, verification):
        self._observe(world, "get_entities", {"radius": PROJECTILE_RANGE, "types": ["hostile"]})
        fresh = rank_targets(world, ["hostile"], radius=PROJECTILE_RANGE, limit=40)
        before = spec["pursuers"]
        gains = [target["distance"] - before[target["id"]] for target in fresh if target["id"] in before]
        health = world["status"].get("health")
        took_damage = (type(health) in (int, float) and type(spec["escape_health"]) in (int, float)
                       and health < spec["escape_health"])
        closest = min((target["distance"] for target in fresh), default=None)
        exposed = [target for target in fresh if before.get(target["id"], 0) > RETREAT_DISTANCE]
        if exposed:
            blocks = {tuple(entry["pos"]): entry for entry in rank_targets(
                world, radius=PROJECTILE_RANGE, limit=800) if entry["kind"] == "block"}
            exposed = [target for target in exposed if not has_cover(world["status"]["pos"], target["pos"], blocks)]
        verification.update(pursuer_gain=min(gains, default=None), nearest_hostile_distance=closest,
                            escape_took_damage=took_damage,
                            escape_clear=not took_damage and not exposed
                            and (closest is None or closest >= RETREAT_DISTANCE))

    def _prepare(self, world, name, args):
        inventory = world["inventory"]
        enemies = args.pop("escape_from", None) if name in {"control", "move_to"} else None
        if enemies is not None and (not isinstance(enemies, list) or not enemies or len(enemies) > 16
                                    or not all(valid_position(pos) for pos in enemies)):
            raise ValueError("escape_from 要求附近敌怪的有效坐标")
        if name == "control":
            status = world["status"]
            shore = args.pop("shore_at", None)
            args.pop("swim_search", None)
            check_landing = args.pop("check_landing", False)
            landing = args.pop("land_at", None)
            following = args.pop("escape_route", [])
            if (not isinstance(following, list) or len(following) > 4
                    or not all(valid_position(point, block=True) for point in following)
                    or following and not enemies):
                raise ValueError("撤退路线需要附近的有效落腳座標")
            following = [list(map(int, point)) for point in following]
            if landing is not None:
                if not valid_position(landing, block=True) or not valid_position(status.get("pos")):
                    raise ValueError("局部跳跃需要有效的位置")
                landing = list(map(int, landing))
                if enemies:
                    checked = self._escape_landing(world, landing, enemies, linked=bool(following))
                    if checked != landing:
                        following = []
                    landing = checked
                x, y, z = map(math.floor, status["pos"])
                sx, sy, sz = landing
                sprintable_escape = enemies is not None and sy <= y
                dx, dz = sx - x, sz - z
                stride = abs(dx) + abs(dz)
                if not enemies and (in_water(status) or status.get("on_ground") is False
                        or stride != 1 or (dx and dz)
                        or sy not in (y - 1, y, y + 1)):
                    raise MinecraftError("local_step_changed", "局部跳跃的起点已改变，请重新规划")
                if not enemies:
                    evidence = [] if check_landing else rank_targets(
                        world, radius=5, limit=256, max_age_seconds=5, include_open_cells=True)
                    known = {tuple(block["pos"]): block for block in evidence if block["kind"] == "block"}
                    self._check_local_landing(world, (x, y, z), landing, stride, known=known, parallel=True)
                food = status.get("food")
                sprint = sprintable_escape and (food is None or food > 6)
                controls = local_control(status["pos"], landing, sprint=sprint)
                controls.pop("land_at")
                args.pop("sprint", None)
                args.update(controls)
                if enemies:
                    args["stop_on"] = ["death"]
                if (sprint and stride >= 2 or following) and "held_controls" in status:
                    args["wait"] = False
                return {"kind": "position", "pos": landing, "horizontal": False,
                        "arrive_within": 0.9, "land_on_block": True, "escape_from": enemies,
                        "dimension": status.get("dimension"), "escape_route": following}, None
            if enemies:
                raise ValueError("撤退控制需要落腳座標")
            if not in_water(status) and (status.get("on_ground") is not False or status.get("in_vehicle")):
                raise MinecraftError("water_state_changed", "角色已离开水域，请重新规划")
            if args.get("jump") is not True or not valid_position(status.get("pos")):
                raise ValueError("游泳控制需要跳跃键和当前坐标")
            before = {"pos": status["pos"], "submerged": status.get("submerged")}
            return {"kind": "swim", "status": before, "yaw": args.get("yaw"), "shore": shore}, None
        scout = args.pop("scout", False) if name == "move_to" else False
        waypoint = args.pop("waypoint", False) if name == "move_to" else False
        retreat = args.pop("retreat", False) if name == "move_to" else False
        arrive_within = args.pop("arrive_within", None) if name == "move_to" else None
        land_on_block = args.pop("land_on_block", False) if name == "move_to" else False
        if waypoint:
            landing, status = args.get("pos"), world["status"]
            current = status.get("pos")
            if (waypoint is not True or retreat or enemies or not land_on_block or arrive_within != 0.9
                    or not valid_position(landing, block=True) or not valid_position(current)
                    or in_water(status) or status.get("in_vehicle") or {"x", "y", "z", "entity_id"} & args.keys()):
                raise MinecraftError("local_step_changed", "目前無法步行到指定站位")
            x, y, z = landing
            if scout:
                neighbors = {chunk_at((cx, 0, cz)) for cx, cz in scout_destinations(current)}
                if scout is not True or chunk_at(landing) not in neighbors:
                    raise MinecraftError("exploration_origin_changed", "回程站位需位於相鄰區塊")
            radius = SCOUT_RETURN_RADIUS if scout else WAYPOINT_RADIUS
            if math.dist(current, (x + 0.5, y, z + 0.5)) > radius:
                raise MinecraftError("local_step_changed", "站位已超出短程尋路範圍")
            self._check_footing(world, [(x, y - 1, z)], [(x, y, z), (x, y + 1, z)], known={}, parallel=True)
            return {"kind": "position", "pos": landing, "horizontal": False, "arrive_within": arrive_within,
                    "dry_arrival": True, "land_on_block": True}, None
        if land_on_block and valid_position(args.get("pos"), block=True) and valid_position(world["status"].get("pos")):
            origin = tuple(map(math.floor, world["status"]["pos"]))
            landing = args["pos"]
            if origin[1] - landing[1] > 1:
                if (origin[1] - landing[1] > MAX_LOCAL_DROP or in_water(world["status"])
                        or abs(origin[0] - landing[0]) + abs(origin[2] - landing[2]) != 1):
                    raise MinecraftError("local_step_changed", "已不在預定下階位置")
                self._check_local_landing(world, origin, landing, 1, known={}, parallel=True)
        if retreat:
            anchor = [args.get(axis) for axis in ("x", "y", "z")]
            current = world["status"].get("pos")
            if (anchor != world.get("dry_retreat") or not valid_position(anchor) or not valid_position(current)
                    or math.dist(current, anchor) > 4 or in_water(world["status"])
                    or {"pos", "entity_id"} & args.keys()):
                raise MinecraftError("local_step_changed", "撤退落脚点已改变，请重新规划")
            return {"kind": "position", "pos": anchor, "horizontal": False, "arrive_within": 0.75,
                    "escape_from": enemies}, None
        if enemies:
            raise ValueError("只有撤退移動可以指定敵怪座標")
        if arrive_within is not None and (
                type(arrive_within) not in (int, float) or not math.isfinite(arrive_within)
                or arrive_within <= 0 or ("pos" not in args and not scout)):
            raise ValueError("arrive_within 要求目标和有限的正数距离")
        if scout:
            pos = world["status"].get("pos")
            destination = (args.get("x"), args.get("z"))
            if (scout is not True or arrive_within is None or {"pos", "y", "entity_id"} & args.keys()
                    or not valid_position(pos) or destination not in scout_destinations(pos)):
                raise MinecraftError("exploration_origin_changed", "探索目标需由当前所在区块生成")
            return {"kind": "position", "pos": [destination[0], pos[1], destination[1]],
                    "horizontal": True, "arrive_within": arrive_within}, None
        positioned_action = name in {"attack", "shoot", "interact"} and any(
            key in args for key in ("pos", "x", "y", "z", "entity_id"))
        target = (self._target(world, name, args) if positioned_action or
                  name in {"dig", "move_to", "window/view", "window/act"} else None)
        if name == "attack" and args.pop("self_defense", False):
            if not target or not within_defense_reach(target, attacker_ids(world)):
                raise MinecraftError("threat_changed", "敌对生物已离开防御距离")
            spec = {"kind": "melee"}
        elif name == "craft":
            station_pos = args.pop("station_pos", None)
            spec = prepare_craft(args, inventory)
            if station_pos is not None and (not spec["needs_table"] or not valid_position(station_pos, block=True)):
                raise ValueError("station_pos 要求需要工作台的配方和有效坐标")
            if spec["needs_table"]:
                tables = stations(world, "crafting_table")
                nearest = tables[0] if tables and within_reach(tables[0]) else None
                if station_pos is not None and (nearest is None or list(station_pos) != list(nearest["pos"])):
                    raise MinecraftError("station_changed", "最近的可用工作台已改变，请重新规划")
                if nearest is None:
                    raise MinecraftError("need_crafting_table", "需要在合成距离内的工作台")
        elif name == "dig":
            tool = TOOL_FOR_BLOCK.get(target["name"])
            if not has_tool(inventory["counts"], tool):
                raise MinecraftError("missing_tool", "采集该方块需要符合等级的镐", {"required": tool})
            expected_item = args.pop("expected_item", None)
            if expected_item is not None and (not isinstance(expected_item, str) or not expected_item.strip()):
                raise ValueError("expected_item 必须为非空物品名称")
            if args.get("collect") is False:
                if expected_item is not None:
                    raise ValueError("collect=false 不接受 expected_item")
                return {"kind": "block_cleared", "pos": target["pos"], "block": target["name"]}, target
            if expected_item and self.defend_while_working and in_water(world["status"]):
                raise MinecraftError("wet_route", "目标需要在陆地落脚后采集")
            spec = {"kind": "dig", "block": target["name"], "pos": target["pos"], "expected_item": expected_item}
            if inventory.get("empty_slots") == 0:
                raise MinecraftError("inventory_full", "采集前需要预留背包空间")
        elif name == "move_to" and target.get("pickup_item"):
            spec = {"kind": "inventory_gain", "item": target["pickup_item"], "count": 1,
                    "pickup_pos": target["pos"], "start_pos": world["status"].get("pos")}
        elif name == "move_to":
            walk = target.get("type") != "item" and not world["status"].get("in_vehicle")
            spec = {"kind": "position", "pos": deepcopy(target["pos"]),
                    "range": args.get("range", 1 if walk else 2),
                    "arrive_within": arrive_within,
                    "land_on_block": land_on_block,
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
            if pos is not None and (
                    not valid_position(pos, block=True) or not any(
                    sum(abs(a - b) for a, b in zip(entry["pos"], pos)) == 1
                    for entry in self._targets(world) if entry["kind"] == "block")):
                raise MinecraftError("ungrounded_target", "放置坐标需要相邻的已观察支撑方块")
            spec = {"kind": "block_placed", "item": item, "pos": pos}
        elif name in {"window/view", "window/act"}:
            if target["kind"] == "block":
                args["target"] = {"pos": target["pos"]}
            if name == "window/view":
                spec = {"kind": "window_snapshot"}
            else:
                ops = args["ops"]
                if not ops or any(not isinstance(op, dict) or op.get("op") not in {"put", "take", "select", "text"}
                                  for op in ops):
                    raise ValueError("window/act 需要有效的窗口操作")
                spec = {"kind": "window_ops", "ops": ops}
        elif name in {"use_item", "equip"}:
            spec = prepare_item_action(name, args, inventory)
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

    def _matches(self, world, context, verification=None):
        spec, result = context["spec"], context["result"] or {}
        before, after = context["before"], world["inventory"]["counts"]
        if spec["kind"] == "block_cleared":
            if context["result"] is None:
                block = self._observe(world, "get_block", {"pos": spec["pos"]})
                return block.get("pos") == spec["pos"] and block.get("name") in OPEN
            return result.get("dug") == spec["block"]
        if spec["kind"] == "dig":
            dug = result.get("dug")
            block_verified = dug == spec["block"]
            gained = result.get("gained")
            expected = spec["expected_item"]
            if (not block_verified and expected in MINED_MATERIALS
                    and (context.get("interruption") or {}).get("code") == "interrupted"):
                try:
                    block = self._observe(world, "get_block", {"pos": spec["pos"]})
                    block_verified = block.get("pos") == spec["pos"] and block.get("name") in OPEN
                except (MinecraftError, TransportError):
                    pass
            # 旧响应或丢失响应时，仍可依据原任务的已知产物核验背包。
            if "gained" not in result:
                legacy = {"stone": "cobblestone", "deepslate": "cobbled_deepslate", "coal_ore": "coal",
                          "grass_block": "dirt", "iron_ore": "raw_iron", "deepslate_iron_ore": "raw_iron"}
                gained = {expected or legacy.get(spec["block"], spec["block"]): 1}
            collected = {}
            if isinstance(gained, dict):
                for item, reported in gained.items():
                    if isinstance(item, str) and item and type(reported) is int and reported > 0:
                        confirmed = min(reported, after.get(item, 0) - before.get(item, 0))
                        if confirmed > 0:
                            collected[item] = confirmed
            if block_verified and expected and expected not in collected:
                delta = after.get(expected, 0) - before.get(expected, 0)
                if delta > 0:
                    collected[expected] = delta
            if verification is not None:
                verification.update(dug=dug, block_verified=block_verified, collected=collected,
                                    expected_item=expected)
            task_item_collected = expected in collected if expected else bool(collected)
            return task_item_collected and (block_verified or context["result"] is None)
        if spec["kind"] == "inventory_gain":
            if verification is not None and "pickup_pos" in spec:
                start, actual = spec["start_pos"], world["status"].get("pos")
                verification.update(target_pos=spec["pickup_pos"], actual_pos=actual, start_pos=start)
                if valid_position(start) and valid_position(actual):
                    verification["displacement"] = math.dist(start, actual)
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
            if verification is not None:
                verification.update(actual_pos=pos, target_pos=target, start_pos=spec["start_pos"],
                                    dimension=context["dimension"])
            if (reach := spec.get("arrive_within")) is not None:
                if verification is not None:
                    verification.update(distance=distance, required_distance=reach)
                if enemies := spec.get("escape_from"):
                    start = spec["start_pos"]
                    gain = enemy_gap(pos, enemies) - enemy_gap(start, enemies)
                    wet = in_water(world["status"])
                    if verification is not None:
                        verification.update(escape_gain=gain, arrived_in_water=wet)
                    moved = math.dist((start[0], start[2]), (pos[0], pos[2])) >= 0.35
                    return not wet and moved and gain >= 0.25 and pos[1] >= min(start[1], target[1]) - 0.75
                if spec.get("dry_arrival") and in_water(world["status"]):
                    if verification is not None:
                        verification["arrived_in_water"] = True
                    return False
                if spec.get("dry_arrival") and world["status"].get("on_ground") is False:
                    return False
                if spec.get("land_on_block"):
                    on_ground = world["status"].get("on_ground")
                    actual_block = list(map(math.floor, pos))
                    if verification is not None:
                        verification.update(actual_block=actual_block, on_ground=on_ground)
                    return on_ground is True and actual_block == target
                return distance <= reach
            if not spec.get("walk"):
                return distance <= spec["range"] + 0.1
            # goNear 可在三维近距离内直接返回；寻路终点则按脚下方块格判定。
            if not spec["horizontal"] and distance <= spec["range"] + 0.5:
                return True
            return math.dist([math.floor(pos[i]) for i in axes],
                             [math.floor(target[i]) for i in axes]) <= spec["range"]
        if spec["kind"] == "swim":
            progress = swim_progress(spec["status"], world["status"], spec["yaw"], spec["shore"])
            if progress is None:
                return False
            if verification is not None:
                verification.update(progress)
            return progress["progressed"]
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
            return self._window_effects_match(spec["ops"], result.get("done"), before, after)
        if spec["kind"] == "server_ack":
            return context["result"] is not None
        if spec["kind"] == "melee":
            hits = result.get("hits")
            return result.get("killed") is True or (type(hits) is int and hits > 0)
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
        server_move_timeout = context.get("server_move_timeout")
        if server_move_timeout:
            verification["server_move_timeout"] = deepcopy(server_move_timeout)
        interruption = context.get("interruption")
        if interruption and interruption["code"] == "dead":
            return self._outcome("failed", result=context["result"], error=interruption, verification=verification)
        for attempt in range(self.attempts):
            if self.clock() >= until:
                break
            verification["attempts"] += 1
            try:
                self._observe(world, "status")
                if not context["spec"].get("escape_from"):
                    self._observe(world, "inventory")
                verification["after"] = deepcopy(world["inventory"]["counts"])
                status = world["status"]
                if status.get("alive") is False:
                    return self._outcome("failed", result=context["result"],
                                         error={"code": "dead", "message": "角色已死亡"}, verification=verification)
                if status.get("ready") is not True or status.get("alive") is not True:
                    verification["error"] = {"code": "not_ready"}
                elif status.get("dimension") != context["dimension"]:
                    verification["error"] = {"code": "dimension_changed"}
                elif status.get("busy"):
                    verification["error"] = {"code": "busy"}
                elif server_move_timeout and ("busy" not in status or not valid_position(status.get("pos"))):
                    verification["error"] = {"code": "missing_movement_status"}
                elif self._matches(world, context, verification):
                    if context["spec"].get("escape_from"):
                        try:
                            self._verify_pursuit(world, context["spec"], verification)
                        except (MinecraftError, TransportError):
                            pass
                    verification.update(verified=True, resolved_after_uncertainty=context["uncertain"])
                    return self._outcome("success", result=context["result"], verification=verification)
                else:
                    verification["error"] = {"code": "postcondition_failed"}
            except (MinecraftError, TransportError, ValueError) as exc:
                verification["error"] = self._error(exc)
            if attempt + 1 < self.attempts and self.clock() + self.interval < until:
                self.sleep(self.interval)
        code = verification.get("error", {}).get("code", "verification_timeout")
        if server_move_timeout and code == "postcondition_failed":
            error = deepcopy(server_move_timeout)
            error["details"].update({key: verification[key] for key in
                                     ("distance", "required_distance", "actual_pos", "target_pos")
                                     if key in verification})
            return self._outcome("failed", error=error, verification=verification)
        if interruption and code == "postcondition_failed":
            return self._outcome("failed", result=context["result"], error=interruption, verification=verification)
        # 响应丢失、验证请求失败或角色未恢复时，仍不能断言动作没有发生。
        unknown = context["uncertain"] or code != "postcondition_failed" or context["spec"]["kind"] == "window_ops"
        error = {"code": "uncertain_action" if unknown else "postcondition_failed",
                 "message": "动作结果尚未确认" if unknown else "重新观察未满足动作后置条件",
                 "details": verification.get("error", {})}
        if not unknown and verification.get("arrived_in_water"):
            error.update(code="wet_route", message="移动后角色在水中，未到达可站立的陆地")
        elif not unknown and "actual_block" in verification:
            error["message"] = "重新观察后未站稳在目标方块"
            error["details"] = {key: verification[key] for key in ("actual_block", "target_pos", "on_ground")}
        elif not unknown and "required_distance" in verification:
            distance, required = verification["distance"], verification["required_distance"]
            error["message"] = f"重新观察后移动未到位：距目标 {distance:.2f} 格，要求最多 {required:g} 格"
            error["details"] = {key: verification[key]
                                for key in ("distance", "required_distance", "actual_pos", "target_pos")}
        elif not unknown and verification.get("block_verified"):
            item = verification.get("expected_item")
            error["message"] = f"方块已挖掉，未确认 {item or '掉落物'} 进入背包"
            error["details"] = {"block_verified": True, "expected_item": item}
        elif not unknown and context["spec"].get("pickup_pos") is not None:
            error["message"] = ("尋路回覆後位置未變，掉落物未進背包" if verification.get("displacement", 1) < 0.05
                                else "移動後掉落物未進背包")
            error["details"] = {key: verification.get(key) for key in ("target_pos", "actual_pos", "displacement")}
        elif not unknown and verification["kind"] == "swim":
            error["message"] = "游泳后未观察到上浮或朝岸边移动"
            error["details"] = {key: verification.get(key)
                                for key in ("actual_pos", "in_water", "submerged", "rise", "forward_progress")}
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
                result = self._observe(world, name, args or None)
                return self._outcome("success", result=result, verification={"kind": "observation", "verified": True}, started=started)
            if self.has_pending:
                return self._outcome("unknown", error={"code": "pending_action", "message": "先核验上一个未知动作"})
            if name not in _SUPPORTED:
                raise MinecraftError("unsupported_skill", "当前执行技能尚未覆盖该动作", {"action": name})
            self._observe(world, "status")
            check_status(world["status"])
            leaving_hazard = (decision.get("reason", "").startswith("leave_hazard ")
                              and (name == "control" and args.get("land_at") or name == "move_to" and args.get("waypoint")))
            cover_waypoint = (name == "move_to" and args.get("waypoint")
                              and decision["reason"].startswith("evade "))
            if not args.get("escape_from") and not leaving_hazard:
                self._observe(world, "inventory")
            spec, target = self._prepare(world, name, args)
            if self.defend_while_working and name == "move_to":
                if spec["kind"] == "position" and not world["status"].get("in_vehicle"):
                    spec["dry_arrival"] = True
                args.setdefault("timeout", 8000)
            if leaving_hazard or cover_waypoint:
                args["stop_on"] = ["death"]
                if leaving_hazard and name == "move_to":
                    args["timeout"] = 2000
            elif (self.defend_while_working and name in _INTERRUPTIBLE_WORK and not in_water(world["status"])
                    and not decision.get("reason", "").startswith("evade ")):
                args["stop_on"] = ["hurt", "death"]
            if spec["kind"] == "position":
                spec["start_pos"] = deepcopy(world["status"].get("pos"))
                if spec.get("escape_from"):
                    spec["pursuers"] = {mob["id"]: mob["distance"] for mob in rank_targets(
                        world, ["hostile"], radius=PROJECTILE_RANGE, limit=40)
                        if any(math.dist(mob["pos"], point) <= 1 for point in spec["escape_from"])}
                    spec["escape_health"] = world["status"].get("health")
            context = {"decision": deepcopy(decision), "spec": spec,
                       "before": deepcopy(world["inventory"]["counts"]), "target": target,
                       "dimension": world["status"].get("dimension"), "result": None, "uncertain": False}
            if deadline is not None and self.clock() >= deadline:
                raise MinecraftError("time_budget", "前置检查后时间预算已耗尽")
            try:
                if name == "control" and args.get("wait") is False:
                    context["result"] = self._hold_escape(world, args, spec, deadline)
                elif name == "window/view":
                    context["result"] = self.api.observe(name, args)
                else:
                    context["result"] = self.api.act(name, args)
                if not isinstance(context["result"], dict):
                    context["result"] = None
                    raise TransportError("动作响应缺少结果对象")
                if cause := context["result"].get("interrupted_by"):
                    code = "dead" if cause == "death" else "interrupted"
                    context["interruption"] = {"code": code, "message": f"Action interrupted by {cause}",
                                               "details": {"cause": cause}}
                if name == "place":
                    record_observation(world, "place", context["result"], args=args)
            except TransportError as exc:
                context["uncertain"] = True
                context["uncertainty"] = self._error(exc)
            except MinecraftError as exc:
                http_status = exc.details.get("http_status", 0)
                if exc.code == "interrupted" and exc.details.get("cause"):
                    context["interruption"] = self._error(exc)
                elif exc.code == "timeout" and spec["kind"] == "melee" and http_status == 200:
                    context["interruption"] = self._error(exc)
                elif exc.code == "timeout" and name == "move_to" and http_status == 200:
                    # The server returned a pathfinder result. Check that the action slot is idle
                    # and compare the actual position before accepting the route as finished.
                    context["server_move_timeout"] = self._error(exc)
                elif (exc.code in {"timeout", "interrupted"}
                        or (name == "window/act" and exc.details.get("done"))
                        or (isinstance(http_status, int) and http_status >= 500)):
                    context["uncertain"] = True
                    context["uncertainty"] = self._error(exc)
                else:
                    if target and exc.code in {"path_not_found", "no_such_entity", "not_loaded", "nothing_to_dig"}:
                        invalidate_target(world, target, exc.code)
                    raise
            outcome = self._verify(world, context, deadline)
            outcome["elapsed_ms"] = round((self.clock() - started) * 1000, 3)
            outcome["executed_args"] = args
            if outcome["status"] == "unknown":
                context["last_verification"] = deepcopy(outcome["verification"])
                self.context.pending = context
            elif target and (name == "dig" or outcome["status"] == "failed"):
                invalidate_target(world, target, "consumed" if outcome["status"] == "success" else "verification_failed")
            return outcome
        except (MinecraftError, TransportError, ValueError) as exc:
            return self._outcome("failed", error=self._error(exc), started=started)
        finally:
            self.context.lock.release()

    def reconcile(self, world, *, deadline=None, cancel_busy=False):
        """核验待确认动作。需要取消时须先确认服务端已释放动作锁。"""
        if not self.context.lock.acquire(blocking=False):
            return self._outcome("unknown", error={"code": "busy", "message": "执行器忙碌"})
        try:
            context = self.context.pending
            if context is None:
                raise ValueError("没有待核验动作")
            started = self.clock()
            stopped = None
            if cancel_busy and world["status"].get("busy") and (deadline is None or started < deadline):
                try:
                    stopped = self.api.act("stop", {})
                    if not isinstance(stopped, dict) or stopped.get("released") is not True:
                        raise MinecraftError("busy", "取消后动作锁尚未释放")
                except (MinecraftError, TransportError) as exc:
                    return self._outcome("unknown", result=context["result"], error=self._error(exc),
                                         verification=context.get("last_verification"), started=started)
            outcome = self._verify(world, context, deadline)
            if stopped is not None:
                outcome["stopped"] = stopped
            outcome["elapsed_ms"] = round((self.clock() - started) * 1000, 3)
            if outcome["status"] != "unknown":
                self.context.pending = None
            if outcome["status"] == "success":
                if context["target"] and context["decision"]["action"] == "dig":
                    invalidate_target(world, context["target"], "consumed")
            return outcome
        finally:
            self.context.lock.release()


Executor = ActionManager
