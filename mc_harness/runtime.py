import asyncio
import json
import math
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from .achievement_route import AchievementRoute
from .api import GameError
from .combat import BlazeGuard, Combat, RETREAT_MOVEMENT
from .execution import Executor, same_world
from .inventory import count_items, stock
from .console import format_decision
from .planning import HybridPlanner
from .probe import MINING_SHELTER_STAND_STEPS, MINING_SHELTER_TIMEOUT
from .safety import (
    HOSTILE_REASONS, IMMEDIATE_THREAT_RADIUS, INCOMING_ARROW, PURSUIT_DANGER, RANGED_DANGER,
    danger, immediate_danger, nearby_archers, needs_air, threat_reach,
)
from .mine_exit import MINE_EXIT_FLOOR_REPAIR, MINE_SUPPLY_RETURN, at_mine_entrance
from .strategy import DIAMOND_GOALS, LABELS, RECIPES, ROUTES, STAIR_BLOCKS, Strategy, action_key, retreat_edge
from .world import stand_cell

SCORE_TABLE = json.loads(Path(__file__).with_name("score_v2.json").read_text(encoding="utf-8"))
AUTH_ERRORS = {"invalid_credentials", "no_profile", "auth_error"}
TOKEN_ERRORS = {"unauthorized", "invalid_token"}
WAIT_RECHECK_AFTER = 15.0
WAIT_EXIT_AFTER = 60.0


class WaitTimedOut(Exception):
    pass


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
    def __init__(self, api, observer, probe, journal, *, advisor=None, goal=None, advancement=None, goal_mob=None,
                 conditional=(), logger=print, from_empty=False,
                 buried_routes=True, continuous_approach=True, competition_route=False, unavailable_achievements=None):
        self.api = api
        self.observer = observer
        observer.hostile_radius = max(observer.hostile_radius, IMMEDIATE_THREAT_RADIUS + MINING_SHELTER_STAND_STEPS)
        self.probe = probe
        self.journal = journal
        self.advisor = advisor
        self.goal = goal
        self.advancement = advancement
        self.goal_mob = goal_mob
        self.probe.mining_shelter_enabled = True
        self.from_empty = from_empty
        self.logger = logger
        self.strategy = Strategy(api, probe, allow_pickup=not from_empty, buried_routes=buried_routes,
                                 enclosed_mining=True, continuous_approach=continuous_approach, journal=journal)
        self.combat = Combat(probe, self.strategy, goal_mob)
        self.route = (AchievementRoute(self.strategy, journal, unavailable=unavailable_achievements)
                      if competition_route else None)
        if self.route:
            self.probe.shared_dimensions.add("end")
        self.executor = Executor(api, observer, probe, journal, self.strategy, combat=self.combat,
                                 achievement_route=self.route)
        self.points = {name: row["点数"] for name, row in SCORE_TABLE.items()
                       if not row["条件"] or name in conditional}
        self.completed = set()
        self.last_progress = 0
        self.progress_scope = None
        self.next_reconnect = 0
        self.wait_reason = None
        self.wait_logged_at = 0
        self.wait_started = None
        self.wait_progress = None
        self.wait_rechecked = False
        self.reconnect_requested = False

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

    at_mine_entrance = staticmethod(at_mine_entrance)

    async def begin_mine_return(self, snap, outcome):
        entrance = self.strategy.mine_exit.entrance
        if entrance is None or self.at_mine_entrance(snap, entrance):
            return None
        record = dict(zip(("server", "dimension", "death"), snap.scope[1:]))
        record.update(entrance=entrance, outcome=outcome)
        await self.journal.event("矿洞返程开始", **record)
        return record

    async def report_wait(self, reason, snap=None, **details):
        now = self.observer.clock()
        route_state = self.route.state if self.route else {}
        scout_rounds = route_state.get("overworld_work", {}).get("rounds", 0)
        progress = (self.executor.confirmed_actions, len(self.completed), route_state.get("stage"), scout_rounds)
        if self.wait_started is None or progress != self.wait_progress:
            self.wait_started = now
            self.wait_progress = progress
            self.wait_rechecked = False
            self.wait_reason = None
        location = snap.pos if snap else None
        elapsed = now - self.wait_started
        if elapsed >= WAIT_EXIT_AFTER:
            await self.journal.event("等待超时", 原因=reason, 坐标=location, 等待秒=round(elapsed, 1))
            raise WaitTimedOut(reason)
        if self.journal.live_log is not None and (reason != self.wait_reason or now - self.wait_logged_at >= 5):
            self.wait_reason, self.wait_logged_at = reason, now
            await self.journal.event("等待", 原因=reason, 坐标=location, **details)
        if elapsed < WAIT_RECHECK_AFTER or self.wait_rechecked:
            return
        self.wait_rechecked = True
        self.observer.wake_status.set()
        self.observer.invalidate_inventory()
        self.probe.invalidate()
        self.last_progress = 0
        self.strategy.mining_route = None
        self.strategy.mining_targets.clear()
        self.strategy.climb_target = None
        if self.route:
            self.route.expire_idle_overworld_round()
        await self.journal.event("等待恢复", 原因=reason, 坐标=location, 等待秒=round(elapsed, 1))
        current = self.observer.latest
        if (self.observer.usable(current) and current.status.get("busy") is not None
                and not current.status.get("using_item") and not self.executor.pending):
            await self.executor.interrupt()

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

    async def perform_retreat(self, action, snap, inventory, deadline, *, reuse=False):
        combat = self.combat
        if reuse:
            self.observer.wake_status.set()
            try:
                async with asyncio.timeout(0.15):
                    status = await self.observer.status_after(snap.scope, self.observer.clock() + 0.07)
            except TimeoutError:
                return
            after = self.observer.latest if status else None
            result = "success"
        else:
            result = await self.executor.perform(action, snap, inventory, deadline)
            after = self.executor.retreat_sample
            snap = self.executor.retreat_origin or snap
        if result in {"blocked", "skipped"}:
            return
        if action.purpose == "retreat_guard":
            combat.retreat_guarded = action.target_entity
        if action.verify == "burst":
            combat.tried_unchecked = True
        if action.verify not in RETREAT_MOVEMENT or not action.evidence:
            return
        if not self.observer.usable(after) or after.scope != snap.scope:
            return
        progress = combat.retreat_progress(snap, after, action)
        if progress is None:
            return
        moved, separation, switched = progress
        if moved >= 0.25:
            combat.retreat_guarded = None
        await self.journal.event("撤离进度", 起点=snap.pos, 坐标=after.pos, 目标=action.evidence, 位移=moved,
                                 威胁距离变化=separation, 改道=switched, 续跑=reuse,
                                 速度=after.status.get("velocity"), 血量=after.status.get("health"))

    async def scan_retreat_turns(self):
        while True:
            held, snap = self.executor.held_movement, self.observer.latest
            active = self.executor.active
            points = ()
            if (active and active[0].purpose == "retreat_walk" and self.observer.usable(snap)
                    and snap.scope == active[1]):
                route = active[0].route
                x, y, z = route["landing"]
                dx, _, dz = retreat_edge(route["origin"], route["landing"])[1]
                if abs(dx) + abs(dz) == 1 and 0 <= (x - snap.pos[0]) * dx + (z - snap.pos[2]) * dz <= 6:
                    points = [(x + dx * step, y, z + dz * step) for step in (1, 2, 3)]
                    if self.probe.escape_floor_hint(snap, points[0]) is False:
                        points = [(x - dx * step + dz * side, y, z - dz * step - dx * side)
                                  for step in (0, 1) for side in (1, -1, 2, -2)]
            elif (held and held.action.retreat_press and self.observer.usable(snap) and snap.scope == held.scope
                    and held.expires - time.monotonic() > 0.15):
                end = held.action.evidence
                dx, dy, dz = retreat_edge(held.origin, end)[1]
                x, y, z = stand_cell(snap)
                ahead = (end[0] - x) * dx + (end[2] - z) * dz
                if (not dy and y == end[1] and abs(dx) + abs(dz) == 1 and 0 <= ahead <= 5
                        and (x - end[0]) * dz == (z - end[2]) * dx
                        and self.probe.escape_floor_hint(snap, (end[0] + dx, y, end[2] + dz)) is False):
                    steps = range(min(ahead, 1), min(ahead, 3) + 1)
                    points = [(x + dx * step + dz * side, y, z + dz * step - dx * side)
                              for side in (1, -1, 2, -2) for step in steps]
            if points:
                try:
                    async with asyncio.timeout(0.20):
                        await asyncio.gather(*(self.probe.floor_check(snap, point) for point in points
                                               if self.probe.escape_floor_hint(snap, point) is None))
                except TimeoutError:
                    pass
            await asyncio.sleep(0.08)

    async def plan_while_safe(self, snap, serial, work, *, unsafe_check=None):
        if unsafe_check is None:
            def unsafe_check(latest):
                return danger(latest, self.probe) or self.combat.incoming_shulker_bullet(latest)
        planning = asyncio.create_task(work)
        unsafe = asyncio.create_task(self.observer.wait_until_unsafe(snap.scope, serial, unsafe_check))
        try:
            done, _ = await asyncio.wait((planning, unsafe), return_when=asyncio.FIRST_COMPLETED)
            if unsafe in done:
                unsafe.result()
                return None
            return planning.result()
        finally:
            for task in (planning, unsafe):
                if not task.done():
                    task.cancel()
            await asyncio.gather(planning, unsafe, return_exceptions=True)

    async def assess_hostile_threats(self, snap):
        combat, probe, observer = self.combat, self.probe, self.observer
        threats = combat.threats(snap)
        if combat.retreating:
            return snap, threats
        near_mobs = any(math.dist(snap.pos, coord) <= threat_reach(snap, name, coord)
                        for _, coord, name in probe.shelter_mobs(snap))
        if not near_mobs and not nearby_archers(snap):
            return snap, threats

        def urgent(latest):
            return immediate_danger(latest, probe, combat)

        if urgent(snap):
            return snap, threats
        try:
            async with asyncio.timeout(MINING_SHELTER_TIMEOUT):
                await self.plan_while_safe(snap, observer.danger, probe.refresh_hostile_cover(snap),
                                           unsafe_check=urgent)
        except TimeoutError:
            pass
        latest = observer.latest
        if not observer.usable(latest) or latest.scope != snap.scope or latest.status.get("busy") is not None:
            return None, ()
        return latest, combat.threats(latest)

    async def wait_for_equipped_weapon(self, snap, weapon, serial, deadline):
        observer, combat = self.observer, self.combat
        equipped_at = observer.clock()

        def ready_or_unsafe(latest):
            status = latest.status
            held = (status.get("held") or {}).get("name")
            if latest.at >= equipped_at and (held == weapon or "held" not in status):
                return True
            return (immediate_danger(latest, self.probe, combat)
                    or combat.must_retreat(latest, combat.threats(latest), weapon=weapon))

        was_polling = observer.combat_polling
        observer.poll_combat(True)
        observer.wake_status.set()
        try:
            async with asyncio.timeout(min(0.3, deadline - time.monotonic())):
                await observer.wait_until_unsafe(snap.scope, serial, ready_or_unsafe)
        except TimeoutError:
            pass
        finally:
            observer.poll_combat(was_polling)

    async def perform_bow_defense(self, shot, snap, inventory, deadline):
        combat, executor = self.combat, self.executor
        action = await combat.defend_bow(snap, inventory, shot)
        if not action:
            combat.bow_handled[shot.shooter] = shot
            return
        remaining = round((shot.release_at - self.observer.clock()) * 1000)
        result = await executor.perform(action, snap, inventory, deadline)
        if result == "skipped":
            await asyncio.sleep(0.02)
            return
        if action.verify == "shield" and result in {"failed", "blocked"}:
            fresh = self.observer.latest
            if (self.observer.usable(fresh) and fresh.scope == snap.scope and combat.bow_shot(fresh, shooter=shot.shooter)
                    and not combat.interrupted_by(fresh)
                    and (fallback := await combat.dodge_bow(fresh, shot))):
                snap, action = fresh, fallback
                remaining = round((shot.release_at - self.observer.clock()) * 1000)
                result = await executor.perform(action, snap, inventory, deadline)
        combat.bow_handled[shot.shooter] = shot
        held = executor.held_movement
        if held and held.action is action:
            combat.bow_moving_until = held.expires
        guarding = action.verify == "shield"
        after = self.observer.latest if guarding else executor.retreat_sample
        if not self.observer.usable(after) or after.scope != snap.scope:
            after = None
        await self.journal.event("放箭前举盾" if guarding else "放箭前横移",
                                 射手=shot.shooter, 来源=shot.source, 预计毫秒=remaining,
                                 发射间隔毫秒=round(shot.interval * 1000) if shot.interval is not None else None,
                                 动作毫秒=action.args["ms"], 目标=action.evidence, 起点=snap.pos,
                                 坐标=after.pos if after else None, 动作确认=result == "success",
                                 血量=snap.status.get("health"), 动作后血量=after.status.get("health") if after else None)

    async def perform_blaze_guard(self, guard, snap, inventory, deadline):
        combat = self.combat
        action = combat.defend_blaze(inventory, guard)
        if action is None:
            action = await combat.dodge_blaze(snap, guard)
        if action is None:
            combat.blaze_guarded_until[guard.shooter] = guard.until
            return
        remaining = round((guard.release_at - self.observer.clock()) * 1000)
        result = await self.executor.perform(action, snap, inventory, deadline)
        if result == "skipped":
            await asyncio.sleep(0.02)
            return
        after = self.observer.latest
        observed = after.blazes.get(guard.shooter) if self.observer.usable(after) and after.scope == snap.scope else None
        await self.journal.event("烈焰人挡火球" if action.verify == "shield" else "横移躲避烈焰人火球",
                                 目标=guard.shooter, 预计首发毫秒=remaining,
                                 动作毫秒=action.args["ms"], 已发火球=observed.shots if observed else guard.shots,
                                 动作确认=result == "success", 血量=snap.status.get("health"),
                                 动作后血量=after.status.get("health") if observed else None)
        combat.blaze_guarded_until[guard.shooter] = guard.until

    async def run(self, start, finish, *, route_finished=None):
        observer = self.observer
        executor = self.executor
        combat = self.combat
        observer.poll_combat(self.goal_mob is not None)
        if self.goal_mob == "ghast":
            observer.hostile_radius = max(observer.hostile_radius, 24)
        await executor.load()
        if self.route:
            await self.route.load()
        mine_return = await self.journal.pending_mine_return()
        checked_inventory = not self.from_empty or await self.journal.empty_start_verified()
        while time.time() < start:
            await asyncio.sleep(min(start - time.time(), 5))
        deadline = time.monotonic() + max(0, finish - time.time())
        tasks = [
            asyncio.create_task(observer.status_loop()),
            asyncio.create_task(observer.event_loop()),
            asyncio.create_task(observer.entity_loop()),
            asyncio.create_task(self.probe.scan_archer_lanes(observer)),
            asyncio.create_task(self.probe.scan_mining_shelter(observer)),
            asyncio.create_task(executor.safety_loop()),
            asyncio.create_task(self.scan_retreat_turns()),
        ]
        if self.probe.cube_batch and not self.goal_mob:
            tasks.append(asyncio.create_task(self.probe.scan_cube(observer)))
        outcome = "时间到"
        inventory = {}
        food_supply_in_progress = False
        prepared_weapon_scope = None
        noticed_diamonds = set()
        boots_diamonds_needed = RECIPES["diamond_boots"][1]["diamond"] if self.goal == "diamond_boots" else 0
        last_diamond_count = None
        planner = None
        if self.advisor and not self.goal_mob:
            planner = HybridPlanner(self.advisor, self.strategy, observer, self.journal, self.points,
                                    goal=self.goal, logger=self.logger)
            if self.route:
                async def advise_overworld(snap, options, bag, needed, work):
                    prompt = (f"主世界第 8 步卡住。未完成：{', '.join(sorted(needed))}。"
                              f"当前位置：{stand_cell(snap)}，白天：{snap.status.get('is_day')}。"
                              f"已查位置：{work['visited'][-12:]}。卡住原因：{work['blocked_reason']}。"
                              f"上一动作结果：{work.get('last_result')}。本轮已尝试：{work['round']['attempted'][-8:]}。"
                              "选择下一次安全侦察的方向。")
                    seconds = work["round"]["until"] - time.time()
                    round_deadline = time.monotonic() + (seconds if seconds > 0 else 3)
                    choice = await planner.ask(snap, observer.danger, min(deadline, round_deadline), options,
                                               bag=bag, prompt=prompt)
                    return choice[0] if choice and choice[1] == "模型" else None

                self.route.overworld_advisor = advise_overworld
        try:
            await self.journal.event("启动", 模式="定向" if self.goal or self.advancement or self.goal_mob else "计分")
            if self.probe.cube_batch and not self.goal_mob:
                await self.journal.event("矿物扫描", 接口="get_block", 范围="25×25×25",
                                         模式="按需", 每批上限=self.probe.cube_batch)
            while time.monotonic() < deadline or food_supply_in_progress:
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
                    retreating = combat.retreating and combat.scope == snap.scope
                    if checked_inventory and not executor.held_movement and not retreating:
                        await executor.reconcile(snap)
                    current = observer.latest
                    if (not observer.usable(current) or current.scope != snap.scope
                            or current.status.get("busy") is not None):
                        await self.report_wait("等待空闲或刷新状态", current, 忙碌=current.status.get("busy") if current else None)
                        await asyncio.sleep(0.15)
                        continue
                    if retreating:
                        inventory = {**inventory, **{slot: current.status[slot] for slot in ("held", "offhand")
                                                     if slot in current.status}}
                    else:
                        inventory = await observer.inventory(current)
                    latest = observer.latest
                    if (not observer.usable(latest) or latest.scope != current.scope
                            or latest.status.get("busy") is not None):
                        continue
                    current = latest
                    nearest = current.status.get("nearest_hostile") or {}
                    distance = nearest.get("dist")
                    if (not retreating and type(nearest.get("id")) is int and type(distance) in (int, float)
                            and distance <= IMMEDIATE_THREAT_RADIUS
                            and all(mob.get("id") != nearest["id"] for mob in current.hostiles)):
                        try:
                            async with asyncio.timeout(0.25):
                                await observer.refresh_hostiles(current)
                        except TimeoutError:
                            pass
                        latest = observer.latest
                        if (not observer.usable(latest) or latest.scope != current.scope
                                or latest.status.get("busy") is not None):
                            continue
                        current = latest
                    combat.enter(current)
                    observer.retreat_radius = combat.retreat_search_radius
                    bag = count_items(inventory)
                    if self.route and not retreating:
                        await self.route.refresh(current)
                        target = self.route.mob
                        if combat.goal != target and not (combat.active(current) or combat.kill):
                            combat.goal = target
                            combat.clear_target()
                    if not checked_inventory:
                        if (bag or inventory.get("held") or inventory.get("offhand")
                                or any((inventory.get("armor") or {}).values())):
                            outcome = "起始背包非空，请清空背包和装备后再测试"
                            break
                        checked_inventory = True
                        await self.journal.event("空背包开局")
                        await executor.reconcile(current)
                    # 生存优先于进度查询和模型。
                    current, threats = await self.assess_hostile_threats(current)
                    if current is None:
                        continue
                    serial = observer.danger
                    if time.monotonic() >= deadline:
                        if (not food_supply_in_progress or combat.retreating
                                or danger(current, self.probe, threats=threats)
                                or combat.incoming_shulker_bullet(current)):
                            break
                        if not executor.can_start_supply(current):
                            await self.report_wait("等待继续补给", current)
                            await asyncio.sleep(0.15)
                            continue
                        self.strategy.food_reserves = {}
                        supply = await self.plan_while_safe(
                            current, serial, self.strategy.supplies(
                                current, inventory, bag, achievement_route=self.route, search=not mine_return))
                        if supply is None:
                            if not self.strategy.waiting_for_food:
                                break
                            await self.report_wait(self.strategy.blocked_reason or "等待补给完成", current)
                            await asyncio.sleep(0.15)
                            continue
                        if self.route:
                            await self.route.save()
                        await self.report_decision("补给", supply, "规则")
                        result = await executor.perform(supply, current, inventory, deadline, expected_danger=serial)
                        if result != "success":
                            await asyncio.sleep(0.2)
                        continue
                    combat.update_equipment(current, inventory)
                    planned_attack = None
                    must_retreat = combat.must_retreat(current, threats)
                    flight = combat.ghast_flight(current)
                    was_active = combat.active(current)
                    if was_active:
                        emergency = combat.engagement_danger(current, threats)
                    else:
                        emergency = danger(current, self.probe, threats=threats)
                    if combat.retreating:
                        clear = combat.can_finish_retreat(current, unsafe=bool(threats or emergency or flight))
                        held = executor.held_movement
                        if clear:
                            if held:
                                await executor.interrupt()
                            combat.finish_retreat()
                            observer.retreat_radius = 0
                            await self.journal.event("撤退结束", 坐标=current.pos, 血量=current.status.get("health"),
                                                     计入敌怪=0)
                        elif emergency is None and not flight and combat.retreat_pursuers:
                            emergency = PURSUIT_DANGER
                    if not flight and (emergency is None or emergency in HOSTILE_REASONS):
                        if (bullet := combat.incoming_shulker_bullet(current)) is not None:
                            action = combat.intercept_shulker_bullet(current, bullet)
                            result = await executor.perform(action, current, inventory, deadline)
                            if result not in {"blocked", "skipped"}:
                                await self.journal.event("击打潜影弹", 实体=bullet, 命中=result == "success")
                                if result == "success":
                                    self.probe.defer("attack", bullet, 0.5)
                                continue
                            self.probe.defer("attack", bullet, 0.2)
                    if emergency is None and combat.active(current) and observer.clock() < combat.bow_moving_until:
                        await asyncio.sleep(0.04)
                        continue
                    defense = combat.timed_defense(current) if emergency is None else None
                    attack_only = not threats and combat.attack_only_targets(current)
                    if ((combat.goal or threats or combat.active(current) or attack_only)
                            and not combat.retreating and not combat.kill and defense is None
                            and (not must_retreat or attack_only)
                            and emergency != INCOMING_ARROW
                            and (combat.active(current) and not emergency
                                 or emergency is None or emergency in HOSTILE_REASONS)):
                        planned_attack = await combat.engage(current, inventory)
                        if combat.active(current):
                            if not was_active:
                                await self.journal.event("接战", 目标=combat.target, 血量=current.status.get("health"),
                                                         计入敌怪=[ident for _, _, ident, _ in threats])
                            emergency = combat.engagement_danger(current, threats)
                        else:
                            emergency = danger(current, self.probe, threats=threats) or emergency
                    if flight and (emergency is None or emergency in HOSTILE_REASONS or emergency == INCOMING_ARROW):
                        if combat.retreating or must_retreat:
                            emergency = emergency or "附近有敌对生物"
                            combat.start_retreat(threats)
                        if reflection := combat.reflect_fireball(flight, emergency=True):
                            result = await executor.perform(reflection, current, inventory, deadline)
                            if result not in {"skipped", "blocked"}:
                                if combat.retreating:
                                    combat.retreat_reflected = True
                                await self.journal.event("回击恶魂火球", 目标=flight.shooter, 火球=flight.ident,
                                                         撤退中=combat.retreating, 命中=result == "success")
                                continue
                        own_ghast = combat.active(current) and combat.target == flight.shooter
                        if not own_ghast and not combat.retreating and emergency is None and flight.distance > 3.3:
                            await asyncio.sleep(0.04)
                            continue
                        if (not own_ghast and emergency != INCOMING_ARROW
                                and (dodge := await combat.dodge_fireball(current, flight))):
                            if not executor.can_keep_moving(dodge):
                                await executor.perform(dodge, current, inventory, deadline)
                            else:
                                await asyncio.sleep(0.05)
                            continue
                    if combat.active(current) and emergency is None:
                        defense = defense or combat.timed_defense(current)
                        if isinstance(defense, BlazeGuard):
                            await self.perform_blaze_guard(defense, current, inventory, deadline)
                            continue
                        elif defense:
                            await self.perform_bow_defense(defense, current, inventory, deadline)
                            continue
                    if emergency == INCOMING_ARROW:
                        observer.poll_combat(True)
                        if must_retreat:
                            combat.start_retreat(threats)
                        arrow = self.probe.incoming_arrow(current)
                        if arrow is None:
                            continue
                        guard = (None if combat.retreating or must_retreat
                                 else combat.guard_arrow(current, inventory, arrow))
                        if guard:
                            result = await executor.perform(guard, current, inventory, deadline)
                            if result == "success":
                                await self.journal.event("来箭举盾", 箭=arrow.ident, 预计毫秒=round(arrow.seconds * 1000),
                                                         血量=current.status.get("health"))
                                continue
                            fresh = observer.latest
                            if not observer.usable(fresh) or fresh.scope != current.scope:
                                continue
                            current = fresh
                            arrow = self.probe.incoming_arrow(current)
                            if arrow is None:
                                continue
                        action = await combat.dodge_arrow(current, arrow)
                        if action:
                            if not executor.can_keep_moving(action):
                                result = await executor.perform(action, current, inventory, deadline)
                                if result not in {"blocked", "skipped"}:
                                    after = executor.retreat_sample
                                    if not observer.usable(after) or after.scope != current.scope:
                                        after = None
                                    await self.journal.event("躲避来箭", 箭=arrow.ident, 交会点=arrow.point,
                                                             预计毫秒=round(arrow.seconds * 1000), 目标=action.evidence,
                                                             起点=current.pos, 血量=current.status.get("health"),
                                                             坐标=after.pos if after else None,
                                                             移动确认=result == "success",
                                                             移动后血量=after.status.get("health") if after else None)
                            else:
                                await asyncio.sleep(0.05)
                            continue
                        emergency = RANGED_DANGER
                    if emergency in HOSTILE_REASONS and must_retreat and current.scope != prepared_weapon_scope:
                        weapon = combat.prepare_weapon(current, threats, bag)
                        if weapon:
                            await self.report_decision("接战准备", weapon, "规则")
                            result = await executor.perform(weapon, current, inventory, deadline)
                            if result == "success":
                                prepared_weapon_scope = current.scope
                                await self.wait_for_equipped_weapon(current, weapon.item, serial, deadline)
                                continue
                            if result not in {"failed", "blocked"}:
                                await asyncio.sleep(0.04)
                                continue
                    prepared_weapon_scope = None
                    if emergency:
                        if planner:
                            planner.recent_steps.clear()
                        recovering_air = needs_air(current.status)
                        if recovering_air:
                            action = await self.strategy.recover_air(current, emergency=True)
                        else:
                            observer.poll_combat(True)
                            combat.start_retreat(threats)
                            if emergency in HOSTILE_REASONS:
                                self.probe.defer("avoid_return", stand_cell(current), 35)
                            action = await combat.retreat_action(current, inventory, emergency)
                        if action and not self.probe.deferred(action.name, action_key(action)):
                            if executor.can_keep_moving(action):
                                await self.perform_retreat(action, current, inventory, deadline, reuse=True)
                                continue
                            water_status = ({"氧气": current.status.get("oxygen"), "潜水": current.status.get("submerged")}
                                            if recovering_air else {})
                            await self.journal.event("生存接管", 原因=emergency, 坐标=current.pos,
                                                     血量=current.status.get("health"), **water_status,
                                                     计入敌怪=[ident for _, _, ident, _ in threats],
                                                     敌情=[{"名称": entity.get("name"), "坐标": entity.get("pos")}
                                                           for entity in current.hostiles[:5]])
                            await self.report_decision(f"生存（{emergency}）", action, "规则")
                            await self.perform_retreat(action, current, inventory, deadline)
                        else:
                            message = "等待上浮换气" if recovering_air else "危险尚未解除，暂无可执行的撤离动作"
                            await self.report_wait(message, current, 危险=emergency, 血量=current.status.get("health"))
                            await asyncio.sleep(0.1)
                        continue
                    if combat.retreating:
                        await self.report_wait("确认脱离追击范围后再继续任务", current)
                        await asyncio.sleep(0.09)
                        continue
                    if combat.kill:
                        result = await combat.kill_result(current)
                        latest = observer.latest
                        if not observer.usable(latest) or latest.scope != current.scope:
                            continue
                        if result:
                            await self.journal.event("指定击杀结果", 怪物=combat.goal, 目标=combat.kill[1],
                                                     结果=result)
                            if self.goal_mob:
                                outcome = result
                                break
                            combat.kill = None
                            combat.clear_target()
                            self.last_progress = 0
                    observer.poll_combat(bool(current.hostiles) or combat.goal is not None or combat.active(current))
                    self.probe.remember_stand(current)
                    if self.goal_mob or planned_attack or combat.active(current):
                        if planned_attack and not combat.kill:
                            if executor.can_keep_moving(planned_attack):
                                await asyncio.sleep(0.05)
                                continue
                            result = await executor.perform(planned_attack, current, inventory, deadline)
                            if planned_attack.purpose == "engagement_guard" and result != "skipped":
                                combat.guard_ready = True
                            if result == "skipped":
                                await asyncio.sleep(0.04)
                        elif (self.goal_mob and not combat.active(current) and not combat.kill
                              and not executor.pending and not retreating
                              and (cleanup := self.strategy.inventory_cleanup_candidate(current, inventory, bag))):
                            await self.report_decision(cleanup.objective, cleanup.action, "规则")
                            result = await executor.perform(cleanup.action, current, inventory, deadline,
                                                            expected_danger=serial)
                            if result != "success":
                                await asyncio.sleep(0.15)
                        else:
                            await self.report_wait("等待可安全接战的目标或击杀证据", current, 目标=self.goal_mob)
                            try:
                                async with asyncio.timeout(0.15):
                                    await observer.wait_until_unsafe(
                                        current.scope, serial,
                                        lambda snap: (self.probe.incoming_arrow(snap) or combat.timed_defense(snap)
                                                      or (self.goal_mob == "ghast" and snap.revision > current.revision
                                                          and combat.ghast_flight(snap))),
                                    )
                            except TimeoutError:
                                pass
                        continue
                    if executor.pending:
                        await self.report_wait("等待上一条动作核对", current)
                        await asyncio.sleep(0.3)
                        continue
                    try:
                        await self.sync_progress(current, start, finish)
                    except GameError as exc:
                        await self.journal.event("进度观察失败", **exc.log_fields())
                    stage_eight = self.route is not None and self.route.state.get("stage") == 8
                    if self.route and (self.progress_scope != current.scope
                                       or (stage_eight and time.monotonic() - self.last_progress >= 5)):
                        await self.report_wait("等待当前世界的服务器成就清单", current)
                        await asyncio.sleep(0.3)
                        continue
                    remaining = deadline - time.monotonic()
                    if self.route:
                        self.strategy.food_reserves = self.route.food_reserves(
                            current, self.completed, self.points, remaining)
                    quantity = stock(bag, self.goal) if self.goal else 0
                    if mine_return and not same_world(mine_return, current.scope):
                        mine_return = None
                    if mine_return:
                        entrance = mine_return["entrance"]
                        if self.at_mine_entrance(current, entrance):
                            outcome = mine_return["outcome"]
                            await self.journal.event("返回矿洞入口", 坐标=entrance)
                            if outcome == "目标完成" and quantity:
                                await self.journal.event("目标入包", 物品=self.goal, 数量=quantity)
                            break
                        action = await self.strategy.return_to_mine_entrance(current, bag)
                        if (action and action.purpose != MINE_EXIT_FLOOR_REPAIR
                                and not self.strategy.mine_exit.floor_repair and executor.can_start_supply(current)
                                and (supply := await self.plan_while_safe(
                                    current, serial, self.strategy.supplies(current, inventory, bag, search=False)))):
                            action = supply
                        if action:
                            food_supply_in_progress = action.food_supply
                            objective = "补给" if action.food_supply else "返回矿洞入口"
                            await self.report_decision(objective, action, "规则")
                            result = await executor.perform(action, current, inventory, deadline, expected_danger=serial)
                            if result != "success":
                                await asyncio.sleep(0.15)
                        else:
                            await self.report_wait("暂无可确认的返程路段", current, 入口=entrance)
                            await asyncio.sleep(0.5)
                        continue
                    if (route_finished and self.route and not self.strategy.mine_exit.floor_repair
                            and await route_finished(self.route.state, self.completed)):
                        outcome = "目标完成"
                        break
                    preparing_shield = self.strategy.shield_preparation_pending(inventory, bag)
                    all_goals_done = not (self.route or self.goal or self.advancement) and set(ROUTES) <= self.completed
                    if (boots_diamonds_needed and (not quantity or self.strategy.has_vein_work(current))
                            and bag["diamond"] != last_diamond_count):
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
                    directed_goal_done = (not self.strategy.has_vein_work(current)
                                          and (quantity or self.advancement in self.completed))
                    if (not preparing_shield and not self.strategy.mine_exit.floor_repair
                            and (all_goals_done or directed_goal_done)):
                        pickup = await self.strategy.recover_stations(current, inventory, bag)
                        reclaim = pickup or await self.strategy.reclaim_station(current, inventory, finishing=True)
                        if reclaim:
                            await self.report_decision("回收工作站", reclaim, "规则")
                            await executor.perform(reclaim, current, inventory, deadline, expected_danger=serial)
                            continue
                        if all_goals_done:
                            completion = "全部计分路线完成"
                        elif self.from_empty and self.goal not in executor.confirmed_ore_breaks:
                            completion = "采集来源未确认"
                        else:
                            completion = "目标完成"
                        mine_return = await self.begin_mine_return(current, completion)
                        if mine_return:
                            continue
                        outcome = completion
                        if outcome == "目标完成" and quantity:
                            await self.journal.event("目标入包", 物品=self.goal, 数量=quantity)
                        break
                    if remaining <= 0:
                        continue
                    if planner:
                        await planner.refresh(current, self.completed, remaining, bag)
                        if planner.loop and executor.held_movement:
                            await executor.interrupt()
                            continue
                    compare_advancements = (planner is not None and not (self.route or self.goal or self.advancement)
                                            and self.progress_scope == current.scope)
                    timed_planning = stage_eight or (self.route and self.route.state["stage"] == 9)
                    work = self.strategy.candidates(
                        current, inventory, self.completed, self.points, goal=self.goal,
                        advancement=self.advancement, elapsed=time.time() - start, remaining=remaining,
                        compare_mining_targets=self.goal is not None and self.advisor is not None,
                        preferred_advancement=planner.preferred_advancement if planner else None,
                        compare_advancements=compare_advancements, shared_iron=planner.shared_iron if planner else 0,
                        achievement_route=self.route, allow_supplies=executor.can_start_supply(current),
                        task_deadline=deadline if timed_planning else None)
                    try:
                        candidates = await self.plan_while_safe(current, serial, work)
                    except TimeoutError:
                        if time.monotonic() >= deadline:
                            continue
                        raise
                    if candidates is None:
                        continue
                    food_supply_in_progress = (candidates[0].action.food_supply if candidates
                                               else self.strategy.waiting_for_food)
                    if self.route:
                        await self.route.save()
                    if planner and (candidates or not stage_eight):
                        decision = await planner.select(
                            current, inventory, bag, candidates, compare_advancements, serial, deadline)
                        if decision is None:
                            continue
                        selected, source = decision
                    else:
                        selected, source = next(iter(candidates), None), "规则"
                    if selected is None:
                        if not preparing_shield and not self.strategy.has_vein_work(current) and (
                                (self.goal and stock(bag, self.goal)) or self.advancement in self.completed):
                            continue
                        if self.strategy.mining_route_blocked and not self.strategy.waiting_for_furnace:
                            if observer.danger != serial:
                                continue
                            reason = self.strategy.blocked_reason or "没有可安全执行的开挖或移动"
                            completion = f"采矿停止：{reason}"
                            mine_return = await self.begin_mine_return(current, completion)
                            if mine_return:
                                continue
                            outcome = completion
                            break
                        await self.report_wait(self.strategy.blocked_reason or "当前没有可执行的采集或探路动作", current)
                        try:
                            async with asyncio.timeout(0.5):
                                await observer.wait_until_unsafe(
                                    current.scope, serial, lambda latest: danger(latest, self.probe))
                        except TimeoutError:
                            pass
                        continue
                    departure = selected.action
                    mining = departure.name == "dig" and departure.block in STAIR_BLOCKS
                    crafting = departure.name == "craft"
                    if (time.monotonic() < deadline and not departure.emergency
                            and departure.purpose not in {"recover_station", "workstation_approach",
                                                          MINE_SUPPLY_RETURN}
                            and (mining or crafting or departure.verify in {"move", "sprint", "evade"})
                            and (reclaim := await self.strategy.reclaim_station(
                                current, inventory, departure.destination, mining=mining, crafting=crafting,
                                departing=departure.name != "craft"))):
                        selected = replace(selected, action=reclaim)
                    walking = self.strategy.return_walk_action(selected.action)
                    if walking is not selected.action:
                        selected = replace(selected, action=walking)
                    if executor.can_keep_moving(selected.action):
                        await asyncio.sleep(0.07)
                        continue
                    await self.report_decision(selected.objective, selected.action, source)
                    action_deadline = deadline
                    if stage_eight and self.route.state["stage"] == 8 and not selected.action.food_supply:
                        window = self.route.state.get("overworld_work", {}).get("round")
                        if window and selected.action.verify != "route_wake":
                            action_deadline = min(deadline, time.monotonic() + window["until"] - time.time())
                    result = await executor.perform(selected.action, current, inventory, action_deadline,
                                                    expected_danger=serial)
                    if stage_eight and self.route.state["stage"] == 8:
                        if route_work := self.route.state.get("overworld_work"):
                            route_work["last_result"] = {"action": selected.action.summary, "result": result}
                    if planner:
                        planner.record_result(selected, result, current, bag)
                    if result == "success":
                        if self.route:
                            self.last_progress = 0
                        item = selected.action.item
                        if (item and selected.action.verify in {"gain", "dig", "move"}
                                and any(aid not in self.completed and (item == target or stock({item: 1}, target))
                                        for aid, (target, _, _) in ROUTES.items())):
                            self.last_progress = 0
                    if (selected.objective == "探路" and result == "success"):
                        self.probe.defer("explore", selected.action.evidence, 120)
                    if result != "success":
                        await asyncio.sleep(0.2)
                except WaitTimedOut as exc:
                    outcome = f"连续等待超时：{exc}"
                    if self.route and self.route.state:
                        await self.route.save()
                    self.reconnect_requested = True
                    break
                except GameError as exc:
                    await self.journal.event("接口异常", **exc.log_fields())
                    if exc.code in AUTH_ERRORS:
                        outcome = "需要检查登录配置"
                        break
                    await asyncio.sleep(0.5)
            # 取最后一份进度，计分仍限于原场次时间窗。
            snap = observer.latest
            if mine_return and outcome == "时间到":
                outcome = "时间到：尚未返回矿洞入口"
            if self.strategy.mine_exit.floor_repair and outcome == "时间到":
                outcome = "时间到：矿道底板尚未恢复"
            if self.goal_mob and combat.kill and outcome == "时间到":
                outcome = "击杀待确认"
            final_progress_checked = False
            if observer.usable(snap) and not self.goal_mob:
                self.last_progress = 0
                try:
                    await self.sync_progress(snap, start, finish)
                except GameError:
                    pass
                final_progress_checked = self.last_progress != 0
            if self.route and (self.route.state.get("stage") == 8 or self.route.state.get("overworld_exit")):
                await self.journal.event("主世界成就结算",
                                         缺项=sorted(self.route.overworld_missing(self.completed, self.points)),
                                         转进=self.route.state.get("overworld_exit"),
                                         进度待核对=not final_progress_checked)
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
            except GameError as exc:
                await self.journal.event("注销结果未知", **exc.log_fields())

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
