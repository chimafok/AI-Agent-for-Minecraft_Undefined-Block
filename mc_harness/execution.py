import asyncio
import math
import time

from .api import GameError
from .probe import AIR, HAZARDS, WATER
from .safety import danger, unsafe_destination
from .strategy import MINE_ORES, Action, action_key, eye_distance, stock, worn_pick
from .world import cell, count_items, position, stand_position


class Executor:
    def __init__(self, api, observer, probe, journal, strategy):
        self.api = api
        self.observer = observer
        self.probe = probe
        self.journal = journal
        self.strategy = strategy
        self.active = None
        self._interrupted = False
        self._stop_lock = asyncio.Lock()
        self._next_stop = 0
        self.pending = {}
        self.recovery_started = {}
        self.confirmed_iron = False

    async def load(self):
        self.pending = dict(await self.journal.pending_actions())

    async def interrupt(self):
        if self._stop_lock.locked() or time.monotonic() < self._next_stop:
            return False
        async with self._stop_lock:
            self._interrupted = True
            try:
                result = await self.api.stop()
                released = result.get("released") is True or (
                    result.get("stopped") is True and result.get("action") is None)
            except GameError:
                released = False
            self._next_stop = time.monotonic() + 0.5
            await self.journal.event("中断", 已释放=released)
            return released

    async def safety_loop(self):
        while True:
            await self.observer.changed.wait()
            self.observer.changed.clear()
            snap, active = self.observer.latest, self.active
            if not active or not snap:
                continue
            action, scope, serial = active
            if snap.scope != scope or not self.observer.usable(snap):
                await self.interrupt()
            elif not action.emergency and (self.observer.danger != serial or danger(snap, self.probe)
                                           or (action.verify == "move" and action.evidence
                                               and unsafe_destination(snap, action.evidence))):
                await self.interrupt()

    def can_send(self, action, snap, serial):
        latest = self.observer.latest
        return (self.observer.usable(latest) and latest.scope == snap.scope
                and latest.status.get("busy") is None and not self._stop_lock.locked()
                and cell(latest.pos) == cell(snap.pos)
                and (action.emergency or (self.observer.danger == serial and not danger(latest, self.probe)
                                         and not (action.verify == "move" and action.evidence
                                                  and unsafe_destination(latest, action.evidence)))))

    async def precheck(self, action, snap):
        point = tuple(action.evidence)
        if point and not self.probe.inside(snap, point):
            return False
        if action.name == "move_to":
            return (bool(point) and (action.emergency or not unsafe_destination(snap, point))
                    and (await self.probe.floor_check(snap, point)).safe)
        if action.name == "control" and action.verify == "move":
            if point and cell(snap.pos)[1] - point[1] == 4:
                return (not unsafe_destination(snap, point)
                        and point == await self.probe.canopy_descent(snap, max_drop=4))
            return (bool(point) and (await self.probe.floor_check(snap, point)).safe
                    and await self.probe.step_up_clearance(snap, point))
        if action.name == "place":
            return (bool(point) and eye_distance(snap, point) <= 4.1
                    and await self.probe.place_check(snap, point, renewed=True))
        if action.name == "dig":
            home = cell(snap.pos)
            if point == (home[0], home[1] - 1, home[2]) or not snap.status.get("on_ground"):
                return False
            if not point or eye_distance(snap, point) > 4.1:
                return False
            block = await self.probe.block(snap, point, renewed=True)
            if (block.get("name") != action.block or block.get("diggable") is False
                    or block.get("harvest_tool_ok") is False):
                return False
            if action.block in MINE_ORES or (self.probe.cube_batch and action.item == "@stone"):
                return await self.strategy.safe_ore_face(snap, point)
            above = await self.probe.block(snap, (point[0], point[1] + 1, point[2]))
            return bool(above) and above.get("name") not in HAZARDS | WATER | {"sand", "red_sand", "gravel"}
        if action.name.startswith("window/"):
            block = await self.probe.block(snap, point, renewed=True)
            return block.get("name") == "furnace" and eye_distance(snap, point) <= 4
        return True

    async def perform(self, action, snap, inventory, deadline, *, expected_danger=None):
        serial = self.observer.danger if expected_danger is None else expected_danger
        independent_escape = action.emergency and action.name in {"move_to", "control"}
        if (self.active or (self.pending and not independent_escape)
                or not self.can_send(action, snap, serial)):
            return "skipped"
        before = {
            "count": stock(count_items(inventory), action.item), "food": snap.status.get("food"),
            "pos": snap.pos, "submerged": snap.status.get("submerged"),
            "dimension": snap.scope[2], "death": snap.scope[3],
        }
        if not await self.precheck(action, snap):
            self.probe.defer(action.name, action_key(action), 1 if action.emergency else 25)
            await self.journal.event("前置检查未通过", 动作=action.name, 说明=action.summary, 坐标=action.evidence)
            return "blocked"
        entry = {"action": action.serialize(), "before": before}
        ident = await self.journal.start_action(entry)
        if deadline <= time.monotonic() or not self.can_send(action, snap, serial):
            await self.journal.finish_action(ident, {"状态": "派发前取消"})
            return "skipped"
        self.pending[ident] = entry
        self.active = action, snap.scope, serial
        self._interrupted = False
        response = None
        error = None
        start = time.monotonic()
        try:
            self.journal.trace("动作执行", 编号=ident, 动作=entry["action"])
            try:
                response = await asyncio.wait_for(
                    self.api.act(action.name, action.args), min(20, max(0.01, deadline - time.monotonic())))
            except TimeoutError:
                error = GameError("action_timeout", unknown=True)
            except GameError as exc:
                error = exc
            observed_after = self.observer.clock()
            self.observer.invalidate_inventory()
            if action.name in {"dig", "place"}:
                self.probe.invalidate(tuple(action.evidence))
            if action.name == "window/act" and action.evidence:
                point = tuple(action.evidence)
                view = (response or {}).get("window")
                if isinstance(view, dict) and isinstance(view.get("sections"), dict):
                    self.strategy.furnaces[point] = time.monotonic(), view
                else:
                    self.strategy.furnaces.pop(point, None)
            if error and (error.unknown or error.code in {"interrupted", "dead", "not_connected", "timeout",
                                                         "inventory_full"} or error.details.get("done")):
                await self.journal.event("待核对动作", id=ident, 原因=error.code)
                return "pending"
            if error:
                await self.finish(ident, action, "未完成", reason=error.code)
                return "failed"
            if response.get("interrupted_by") or self._interrupted:
                self.journal.trace("待核对动作", 编号=ident, 原因="动作中断")
                return "pending"
            for attempt in range(2):
                if time.monotonic() >= deadline:
                    return "pending"
                verdict = await self.verify(action, before, response, snap, observed_after)
                if verdict is True:
                    await self.finish(ident, action, "已确认", elapsed=time.monotonic() - start)
                    return "success"
                if verdict is None:
                    self.journal.trace("待核对动作", 编号=ident, 原因="暂缺核对证据")
                    return "pending"
                if attempt == 0:
                    await asyncio.sleep(0.15)
                    observed_after = self.observer.clock()
                    self.observer.invalidate_inventory()
            reason = "位置未确认变化" if action.verify == "move" else None
            await self.finish(ident, action, "未确认效果", reason=reason)
            return "failed"
        finally:
            self.active = None

    async def verify(self, action, before, receipt, snap, observed_after=None):
        kind = action.verify
        try:
            if kind == "window":
                if isinstance(receipt.get("sections"), dict):
                    self.strategy.furnaces[tuple(action.evidence)] = time.monotonic(), receipt
                    return True
                return False
            if kind == "dig" and not action.item:
                block = await self.probe.block(snap, tuple(action.evidence), renewed=True)
                return block.get("name") in AIR if block else None
            if kind in {"gain", "spend", "held", "dig", "armor", "park_pick", "fresh_pick"}:
                inventory = await self.observer.inventory(snap)
                after = stock(count_items(inventory), action.item)
                if kind == "held":
                    return (inventory.get("held") or {}).get("name") == action.item
                if kind == "park_pick":
                    pick = inventory.get("offhand") or {}
                    return pick.get("name") == action.item and worn_pick(pick)
                if kind == "fresh_pick":
                    pick = inventory.get("held") or {}
                    return pick.get("name") == action.item and not worn_pick(pick)
                if kind == "armor":
                    return (inventory.get("armor", {}).get("feet") or {}).get("name") == action.item
                if kind == "spend":
                    return before["count"] - after >= action.amount
                if kind == "dig" and action.item == "raw_iron":
                    if after - before["count"] < action.amount:
                        return False
                    block = await self.probe.block(snap, tuple(action.evidence), renewed=True)
                    return block.get("name") != action.block if block.get("name") else None
                if after - before["count"] >= action.amount:
                    return True
                if kind != "dig":
                    return False
                block = await self.probe.block(snap, tuple(action.evidence), renewed=True)
                # 方块已消失但物品未入包，交回规划器查询掉落物。
                return False if block else None
            if kind == "place":
                block = await self.probe.block(snap, tuple(action.evidence), renewed=True)
                return block.get("name") == action.item if block else None
            if kind == "combat":
                return receipt.get("killed") is True or bool(receipt.get("hits"))
            if kind == "shield":
                return receipt.get("blocked_ms", 0) > 0
            if kind in {"move", "food", "control"}:
                if observed_after is None:
                    observed_after = self.observer.clock()
                status = await self.observer.status_after(snap.scope, observed_after)
                if not status:
                    return None
                if kind == "move":
                    pos = position(status.get("pos"))
                    point = stand_position(action.evidence)
                    if action.name == "control":
                        return bool(pos and status.get("on_ground") and cell(pos) == tuple(action.evidence))
                    return (bool(pos and before["pos"]) and math.dist(point, pos) <= 1.0
                            and math.dist(point, before["pos"]) - math.dist(point, pos) >= 0.12)
                if kind == "food":
                    return (type(before["food"]) is int and status.get("food", 0) > before["food"])
                pos = position(status.get("pos"))
                return (before["submerged"] and status.get("submerged") is False
                        or bool(pos and before["pos"] and math.dist(pos, before["pos"]) > 0.15))
        except GameError:
            return None
        return None

    async def finish(self, ident, action, status, *, reason=None, elapsed=None):
        await self.journal.finish_action(ident, {"状态": status, "原因": reason, "耗时": elapsed})
        if status == "已确认":
            self.strategy.record_station_action(action)
            if action.verify in {"park_pick", "fresh_pick"}:
                self.strategy.pickaxe_swap = action.item if action.verify == "park_pick" else None
        if status == "已确认" and action.verify == "dig" and action.item == "raw_iron":
            self.confirmed_iron = True
        self.pending.pop(ident, None)
        self.recovery_started.pop(ident, None)
        if status != "已确认":
            self.probe.defer(action.name, action_key(action), 1 if action.emergency else 30)

    async def reconcile(self, snap):
        if not self.pending:
            return
        known_idle = snap.status.get("busy") is None
        if not known_idle:
            await self.interrupt()
            return
        for ident, entry in list(self.pending.items()):
            action = Action(**entry["action"])
            if entry["before"]["dimension"] != snap.scope[2] or entry["before"]["death"] != snap.scope[3]:
                await self.finish(ident, action, "世界变化后重新规划")
                continue
            if ident not in self.recovery_started:
                if not await self.interrupt():
                    return
                self.recovery_started[ident] = time.monotonic()
            self.observer.invalidate_inventory()
            verdict = await self.verify(action, entry["before"], {}, snap)
            if verdict is True:
                await self.finish(ident, action, "已确认")
            elif verdict is False and time.monotonic() - self.recovery_started[ident] >= 1.2:
                await self.finish(ident, action, "中断后未确认效果", reason="重新规划")
