import asyncio
import json
import time
from datetime import datetime
from pathlib import Path

from .api import GameError
from .execution import Executor
from .safety import danger
from .strategy import Strategy, action_key, stock
from .world import count_items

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
                 conditional=(), logger=print, from_empty=False):
        self.api = api
        self.observer = observer
        self.probe = probe
        self.journal = journal
        self.advisor = advisor
        self.goal = goal
        self.advancement = advancement
        self.from_empty = from_empty
        self.logger = logger
        self.strategy = Strategy(api, probe, allow_pickup=not from_empty)
        self.executor = Executor(api, observer, probe, journal, self.strategy)
        self.points = {name: row["点数"] for name, row in SCORE_TABLE.items()
                       if not row["条件"] or name in conditional}
        self.completed = set()
        self.last_progress = 0
        self.progress_scope = None
        self.next_reconnect = 0
        self.last_danger = 0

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
        await self.journal.score(rows)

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
            asyncio.create_task(executor.safety_loop()),
        ]
        outcome = "时间到"
        checked_inventory = not self.from_empty
        try:
            await self.journal.event("启动", 模式="定向" if self.goal or self.advancement else "计分")
            while time.monotonic() < deadline:
                for task in tasks:
                    if task.done():
                        task.result()
                        raise RuntimeError("后台通道意外停止")
                try:
                    if not await self.ready():
                        await asyncio.sleep(0.2)
                        continue
                    snap = observer.latest
                    self.probe.enter(snap)
                    if observer.deaths > 0:
                        changed = getattr(self, "_reported_deaths", 0)
                        if observer.deaths > changed:
                            for _ in range(observer.deaths - changed):
                                await self.journal.event("死亡")
                            self._reported_deaths = observer.deaths
                    if checked_inventory:
                        await executor.reconcile(snap)
                    inventory = await self.api.observe("inventory")
                    current = observer.latest
                    if (not observer.usable(current) or current.scope != snap.scope
                            or current.status.get("busy") is not None):
                        await asyncio.sleep(0.15)
                        continue
                    bag = count_items(inventory)
                    if not checked_inventory:
                        if (bag or inventory.get("held") or inventory.get("offhand")
                                or any((inventory.get("armor") or {}).values())):
                            outcome = "起始背包非空，请清空背包和装备后再测试"
                            break
                        checked_inventory = True
                        await self.journal.event("空背包开局")
                        await executor.reconcile(current)
                    # 生存优先于进度查询和模型。
                    serial = observer.danger
                    emergency = danger(current, self.probe) or ("受伤" if serial != self.last_danger else None)
                    if emergency:
                        self.last_danger = serial
                        action = await self.strategy.recover(current, inventory, emergency)
                        if action and not self.probe.deferred(action.name, action_key(action)):
                            await self.journal.event("生存接管", 原因=emergency)
                            await executor.perform(action, current, inventory, deadline)
                        else:
                            await asyncio.sleep(0.35)
                        continue
                    if executor.pending:
                        await asyncio.sleep(0.3)
                        continue
                    try:
                        await self.sync_progress(current, start, finish)
                    except GameError as exc:
                        await self.journal.event("进度观察失败", 原因=exc.code)
                    if ((self.goal and stock(bag, self.goal) > 0)
                            or (self.advancement and self.advancement in self.completed)):
                        outcome = ("粗铁来源未确认" if self.from_empty and not executor.confirmed_iron
                                   else "目标完成")
                        break
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    candidates = await self.strategy.candidates(
                        current, inventory, self.completed, self.points, goal=self.goal,
                        advancement=self.advancement, elapsed=time.time() - start,
                        remaining=remaining, compare_mining_targets=self.from_empty and self.advisor is not None)
                    if not candidates:
                        await asyncio.sleep(0.5)
                        continue
                    choice = None
                    if (self.advisor and len(candidates) > 1 and candidates[1].rank >= candidates[0].rank / 2
                            and observer.usable(observer.latest) and observer.latest.scope == current.scope
                            and observer.danger == serial and not danger(observer.latest, self.probe)):
                        choice = await self.advisor.choose(current.status, candidates,
                                                           remaining=deadline - time.monotonic())
                    selected = candidates[0 if choice is None else choice]
                    source = "规则" if choice is None else "模型"
                    await self.journal.event("选定任务", 目标=selected.objective, 来源=source, 动作=selected.action.name)
                    self.logger(f"[{source}] {selected.objective} · {selected.action.summary}")
                    result = await executor.perform(selected.action, current, inventory, deadline,
                                                    expected_danger=serial)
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
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if self.api.token and (executor.active or executor.pending):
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
            await self.api.login()
        else:
            await self.api.connect()
        return False
