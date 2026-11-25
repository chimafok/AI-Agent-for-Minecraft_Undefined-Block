import asyncio
import json
import time
from datetime import datetime
from pathlib import Path

from .api import GameError
from .execution import Executor
from .journal import format_decision
from .safety import HOSTILE_REASONS, RANGED_REASONS, danger
from .strategy import DIAMOND_GOALS, LABELS, RECIPES, ROUTES, Strategy, action_key, stock
from .world import cell, count_items

SCORE_TABLE = json.loads(Path(__file__).with_name("score_v2.json").read_text(encoding="utf-8"))
AUTH_ERRORS = {"invalid_credentials", "no_profile", "auth_error"}
TOKEN_ERRORS = {"unauthorized", "invalid_token"}


def timestamp(value):
    if type(value) in (int, float):
        return value / 1000 if value > 100_000_000_000 else value
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo else None


class Runtime:
    def __init__(self, api, observer, probe, journal, *, advisor=None, goal=None, advancement=None,
                 conditional=(), logger=print, from_empty=False,
                 buried_routes=False, continuous_approach=False):
        self.api = api
        self.observer = observer
        self.probe = probe
        self.journal = journal
        self.advisor = advisor
        self.goal = goal
        self.advancement = advancement
        self.from_empty = from_empty
        self.logger = logger
        self.strategy = Strategy(api, probe, allow_pickup=not from_empty, buried_routes=buried_routes,
                                 enclosed_mining=True, continuous_approach=continuous_approach)
        self.executor = Executor(api, observer, probe, journal, self.strategy)
        self.points = {name: row["点数"] for name, row in SCORE_TABLE.items()
                       if not row["条件"] or name in conditional}
        self.completed = set()
        self.last_progress = 0
        self.progress_scope = None
        self.next_reconnect = 0
        self.last_danger = 0
        self.safety_scope = None
        self.resume_after = 0
        self.wait_reason = None
        self.wait_logged_at = 0

    async def report_decision(self, objective, action, source):
        data = {"目标": objective, "来源": source, "动作": action.name, "说明": action.summary}
        if action.route:
            data["路线"] = action.route
        if route := ROUTES.get(objective):
            item = route[0]
            data["成就名称"] = LABELS.get(item, item)
        else:
            data["目标名称"] = LABELS.get(objective, objective)
        await self.journal.event("选定任务", **data)
        if self.logger is not None:
            self.logger(format_decision(data))

    async def report_wait(self, reason, snap=None, **details):
        now = time.monotonic()
        if self.journal.live_log is not None and (reason != self.wait_reason or now - self.wait_logged_at >= 5):
            self.wait_reason, self.wait_logged_at = reason, now
            await self.journal.event("等待", 原因=reason, 坐标=snap.pos if snap else None, **details)

    async def sync_progress(self, snap, start, finish):
        now = time.monotonic()
        if self.progress_scope == snap.scope and now - self.last_progress < 5:
            return
        result = await self.api.observe("advancements", {"status": "completed", "include_recipes": False})
        if not self.observer.usable(self.observer.latest) or self.observer.latest.scope != snap.scope:
            return
        if result.get("ready") is not True:
            return
        self.progress_scope = snap.scope
        self.last_progress = now
        rows = []
        for adv in result.get("advancements", ()):
            name = adv.get("id")
            if not isinstance(name, str) or adv.get("status") != "completed":
                continue
            self.completed.add(name)
            stamp = timestamp(adv.get("completed_at"))
            if stamp is not None and start <= stamp <= finish and name in self.points:
                rows.append((name, stamp, self.points[name]))
        if rows:
            awarded = await self.journal.score(rows)
            if self.logger is not None:
                for entry in awarded:
                    name = entry["进度"]
                    route = ROUTES.get(name)
                    label = LABELS.get(route[0], name) if route else name
                    self.logger(f"成就完成 {label}（{name}，{entry['点数']} 分）")

    async def run(self, start, finish):
        observer = self.observer
        executor = self.executor
        await executor.load()
        while time.time() < start:
            await asyncio.sleep(min(start - time.time(), 5))
        deadline = time.monotonic() + max(0, finish - time.time())
        tasks = [
            asyncio.create_task(observer.status_loop()),
            asyncio.create_task(observer.event_loop()),
            asyncio.create_task(observer.entity_loop()),
            asyncio.create_task(self.probe.scan_cover(observer)),
            asyncio.create_task(executor.safety_loop()),
        ]
        if self.probe.cube_batch:
            tasks.append(asyncio.create_task(self.probe.scan_cube(observer)))
        outcome = "时间到"
        checked_inventory = not self.from_empty
        noticed_diamonds = set()
        boots_diamonds_needed = RECIPES["diamond_boots"][1]["diamond"] if self.goal == "diamond_boots" else 0
        last_diamond_count = None
        cover_deadline = 0
        try:
            await self.journal.event("启动", 模式="定向" if self.goal or self.advancement else "计分")
            if self.probe.cube_batch:
                await self.journal.event("矿物扫描", 接口="get_block", 范围="25×25×25",
                                         每批上限=self.probe.cube_batch)
            while time.monotonic() < deadline:
                for task in tasks:
                    if task.done():
                        task.result()
                        raise RuntimeError("后台通道意外停止")
                try:
                    if not await self.ready():
                        await self.report_wait("等待游戏就绪", 接口状态=observer.error)
                        await asyncio.sleep(0.2)
                        continue
                    snap = observer.latest
                    self.probe.enter(snap)
                    await executor.restore_confirmed_state(snap)
                    if observer.deaths > 0:
                        changed = getattr(self, "_reported_deaths", 0)
                        if observer.deaths > changed:
                            details = snap.status.get("last_death") or {}
                            for _ in range(observer.deaths - changed):
                                await self.journal.event("死亡", 坐标=details.get("pos"), 原因=details.get("cause"))
                            self._reported_deaths = observer.deaths
                    urgent_reason = danger(snap, self.probe)
                    if urgent_reason is None and snap.scope == self.safety_scope and observer.danger != self.last_danger:
                        urgent_reason = "受伤"
                    burst = None
                    inventory = {}
                    if (checked_inventory and snap.status.get("busy") is None
                            and urgent_reason in HOSTILE_REASONS):
                        burst = self.strategy.urgent_escape(snap)
                    if checked_inventory and not burst and not executor.held_movement:
                        await executor.reconcile(snap)
                    current = observer.latest
                    if (not observer.usable(current) or current.scope != snap.scope
                            or current.status.get("busy") is not None):
                        await self.report_wait("等待空闲或刷新状态", current, 忙碌=current.status.get("busy") if current else None)
                        await asyncio.sleep(0.15)
                        continue
                    if not burst:
                        inventory = await observer.inventory(current)
                        latest = observer.latest
                        if (not observer.usable(latest) or latest.scope != current.scope
                                or latest.status.get("busy") is not None):
                            continue
                        current = latest
                    bag = count_items(inventory)
                    if not checked_inventory:
                        if (bag or inventory.get("held") or inventory.get("offhand")
                                or any((inventory.get("armor") or {}).values())):
                            outcome = "起始背包非空，请清空背包和装备后再测试"
                            break
                        checked_inventory = True
                        await self.journal.event("空背包开局")
                        await executor.reconcile(current)
                    if self.goal and not self.strategy.vein_frontier and (quantity := stock(bag, self.goal)) > 0:
                        if self.from_empty and not executor.confirmed_iron:
                            outcome = "粗铁来源未确认"
                        else:
                            outcome = "目标完成"
                            await self.journal.event("目标入包", 物品=self.goal, 数量=quantity)
                        break
                    # 生存优先于进度查询和模型。
                    serial = observer.danger
                    if self.safety_scope != current.scope:
                        self.safety_scope = current.scope
                        self.last_danger = serial
                        self.resume_after = 0
                        cover_deadline = 0
                    emergency = (urgent_reason if burst else
                                 danger(current, self.probe) or ("受伤" if serial != self.last_danger else None))
                    if emergency:
                        self.last_danger = serial
                        self.resume_after = time.monotonic() + 2
                        if emergency in RANGED_REASONS:
                            cover_deadline = time.monotonic() + 5
                        if emergency in HOSTILE_REASONS:
                            self.probe.defer("avoid_return", cell(current.pos), 35)
                        action = burst or await self.strategy.recover(current, inventory, emergency)
                        if action and not self.probe.deferred(action.name, action_key(action)):
                            if executor.can_keep_moving(action):
                                await asyncio.sleep(0.07)
                                continue
                            await self.journal.event("生存接管", 原因=emergency, 坐标=current.pos,
                                                     血量=current.status.get("health"),
                                                     敌情=[{"名称": entity.get("name"), "坐标": entity.get("pos")}
                                                           for entity in current.hostiles[:5]])
                            await self.report_decision(f"生存（{emergency}）", action, "规则")
                            if await executor.perform(action, current, inventory, deadline) != "success":
                                await asyncio.sleep(0.15)
                        else:
                            await self.report_wait("危险尚未解除，暂无可执行的撤离动作", current,
                                                   危险=emergency, 血量=current.status.get("health"))
                            cooling = self.probe.defer_remaining("defensive_hit", ())
                            await asyncio.sleep(min(0.1, cooling) if cooling else 0.35)
                        continue
                    if (time.monotonic() < cover_deadline and current.status.get("on_ground")
                            and not current.status.get("in_water")):
                        lanes = self.probe.archer_lanes(current)
                        if lanes and all(exposed is False for _, _, exposed in lanes):
                            cover_deadline = 0
                            if executor.held_movement:
                                await executor.interrupt()
                            await self.journal.event("到达掩体", 坐标=current.pos, 射手=[ident for ident, _, _ in lanes])
                    if time.monotonic() < self.resume_after:
                        await self.report_wait("确认威胁解除后再继续任务", current)
                        await asyncio.sleep(0.2)
                        continue
                    self.probe.remember_stand(current)
                    if executor.pending:
                        await self.report_wait("等待上一条动作核对", current)
                        await asyncio.sleep(0.3)
                        continue
                    try:
                        await self.sync_progress(current, start, finish)
                    except GameError as exc:
                        await self.journal.event("进度观察失败", 原因=exc.code)
                    if boots_diamonds_needed and bag["diamond"] != last_diamond_count:
                        last_diamond_count = bag["diamond"]
                        await self.journal.event("合成材料进度", 物品="diamond", 数量=last_diamond_count,
                                                 需求=boots_diamonds_needed)
                    if self.goal in DIAMOND_GOALS:
                        hits = self.probe.mineral_hits(current, {"diamond_ore", "deepslate_diamond_ore"})
                        new = [(name, point) for name, point in hits
                               if (current.scope, point) not in noticed_diamonds]
                        if new:
                            noticed_diamonds.update((current.scope, point) for _, point in new)
                            await self.journal.event("发现钻石矿", 数量=len(new), 最近坐标=new[0][1])
                    if self.advancement and self.advancement in self.completed and not self.strategy.vein_frontier:
                        outcome = "目标完成"
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    candidates = await self.strategy.candidates(
                        current, inventory, self.completed, self.points, goal=self.goal,
                        advancement=self.advancement, elapsed=time.time() - start,
                        remaining=remaining, compare_mining_targets=self.goal is not None and self.advisor is not None)
                    if not candidates:
                        await self.report_wait(self.strategy.blocked_reason or "当前没有可执行的采集或探路动作", current)
                        await asyncio.sleep(0.5)
                        continue
                    choice = None
                    if (self.advisor and len(candidates) > 1 and candidates[1].rank >= candidates[0].rank / 2
                            and observer.usable(observer.latest) and observer.latest.scope == current.scope
                            and observer.danger == serial and not danger(observer.latest, self.probe)):
                        choice = await self.advisor.choose(
                            current.status, candidates, remaining=deadline - time.monotonic(),
                            abort=lambda: observer.wait_until_unsafe(
                                current.scope, serial, lambda snap: danger(snap, self.probe)),
                        )
                        latest = observer.latest
                        if (not observer.usable(latest) or latest.scope != current.scope
                                or observer.danger != serial or danger(latest, self.probe)):
                            continue
                    selected = candidates[0 if choice is None else choice]
                    if executor.can_keep_moving(selected.action):
                        await asyncio.sleep(0.07)
                        continue
                    source = "规则" if choice is None else "模型"
                    await self.report_decision(selected.objective, selected.action, source)
                    result = await executor.perform(selected.action, current, inventory, deadline,
                                                    expected_danger=serial)
                    if result == "success":
                        self.wait_reason = None
                        item = selected.action.item
                        if (item and selected.action.verify in {"gain", "dig", "move"}
                                and any(aid not in self.completed and (item == target or stock({item: 1}, target))
                                        for aid, (target, _, _) in ROUTES.items())):
                            self.last_progress = 0
                    if (selected.objective == "探路" and result == "success"):
                        self.probe.defer("explore", selected.action.evidence, 120)
                    if result != "success":
                        await asyncio.sleep(0.2)
                except GameError as exc:
                    await self.journal.event("接口异常", 原因=exc.code)
                    if exc.code in AUTH_ERRORS:
                        outcome = "需要检查登录配置"
                        break
                    await asyncio.sleep(0.5)
            # 取最后一份进度，计分仍限于原场次时间窗。
            snap = observer.latest
            if observer.usable(snap):
                self.last_progress = 0
                try:
                    await self.sync_progress(snap, start, finish)
                except GameError:
                    pass
            return outcome
        except asyncio.CancelledError:
            outcome = "手动停止"
            raise
        except Exception:
            outcome = "运行异常"
            raise
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.api.token and (executor.active or executor.pending or executor.held_movement):
                await executor.interrupt()
            await self.journal.event("结束", 原因=outcome)
            try:
                await self.api.logout()
            except GameError:
                await self.journal.event("注销结果未知")

    async def ready(self):
        now = time.monotonic()
        snap = self.observer.latest
        if self.observer.usable(snap):
            return True
        if (now < self.next_reconnect or now < self.observer.cooldown_until
                or (snap and snap.status.get("alive") is False and snap.status.get("pos"))):
            return False
        self.next_reconnect = now + 30
        if not self.api.token or self.observer.error in TOKEN_ERRORS:
            try:
                await self.api.login()
            except GameError as error:
                retry_after = error.details.get("retry_after_s")
                if error.code == "rate_limited" and type(retry_after) is int and retry_after > 0:
                    self.next_reconnect = max(self.next_reconnect, time.monotonic() + retry_after)
                raise
        else:
            await self.api.connect()
        return False
