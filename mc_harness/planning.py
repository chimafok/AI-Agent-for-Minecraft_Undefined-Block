import time
from collections import deque
from dataclasses import dataclass, replace

from .actions import Action
from .inventory import stock
from .safety import danger
from .strategy import (
    FUELS, LABELS, RECIPES, ROUTES, SMELTS, WORKSTATIONS, Candidate, action_key, has_shield,
)
from .world import stand_cell


CLOSING_SECONDS = 300
IRON_TOOLS = "minecraft:story/iron_tools"
IRON_ARMOR = "minecraft:story/obtain_armor"
LOOP_REPEATS = 3
LOOP_MAX_STEPS = 3
LOOP_COOLDOWN = 30
MOVEMENT = {"move", "sprint"}


@dataclass(frozen=True)
class IronBatch:
    followup: str
    quantity: int


@dataclass(frozen=True)
class LoopStep:
    state: tuple
    action: Action

    @property
    def signature(self):
        action = self.action
        return self.state, action.name, action_key(action), None if action.verify in MOVEMENT else action.args


def task_state(snap, bag):
    return stand_cell(snap), tuple(sorted(bag.items()))


class HybridPlanner:
    def __init__(self, advisor, strategy, observer, journal, scores, *, goal, logger):
        self.advisor = advisor
        self.strategy = strategy
        self.observer = observer
        self.journal = journal
        self.scores = scores
        self.goal = goal
        self.logger = logger
        self.active_advancement = None
        self.batch = None
        self.scope = None
        self.closing = False
        self.failed_moves = []
        self.recent_steps = deque(maxlen=LOOP_MAX_STEPS * LOOP_REPEATS)
        self.loop = ()
        self.completed_count = 0

    @property
    def recovering(self):
        return bool(self.loop) or len(self.failed_moves) >= 2

    @property
    def preferred_advancement(self):
        return None if self.recovering else self.active_advancement

    @property
    def shared_iron(self):
        return self.batch.quantity if self.batch and not self.recovering else 0

    async def refresh(self, snap, completed, remaining, bag):
        if self.scope != snap.scope:
            self.scope = snap.scope
            self.active_advancement = self.batch = None
            self.failed_moves.clear()
            self.recent_steps.clear()
            self.loop = ()
        if len(completed) != self.completed_count:
            self.completed_count = len(completed)
            self.recent_steps.clear()
            self.loop = ()
        if not self.closing and remaining <= CLOSING_SECONDS:
            self.closing = True
            if not self.batch:
                self.active_advancement = None
        if self.active_advancement in completed:
            followup = self.batch.followup if self.batch else None
            self.active_advancement = self.batch = None
            self.failed_moves.clear()
            if followup and followup not in completed:
                await self.select_advancement(followup, "共享前置")
        state = task_state(snap, bag)
        if self.loop and self.loop[0].state != state:
            self.loop = ()
        if not self.loop and self.recent_steps:
            await self.detect_loop(state)

    async def detect_loop(self, state):
        history = list(self.recent_steps)
        for period in range(1, LOOP_MAX_STEPS + 1):
            length = period * LOOP_REPEATS
            recent = history[-length:]
            if len(recent) != length or recent[0].state != state:
                continue
            pattern = [step.signature for step in recent[:period]]
            if [step.signature for step in recent] != pattern * LOOP_REPEATS:
                continue
            self.loop = tuple(recent[:period])
            self.recent_steps.clear()
            probe = self.strategy.probe
            for step in self.loop:
                action = step.action
                probe.defer(action.name, action_key(action), LOOP_COOLDOWN)
                if action.verify in MOVEMENT and action.evidence:
                    probe.defer("move_to", tuple(action.evidence), LOOP_COOLDOWN)
            await self.journal.event("循环检测", 动作=[step.action.summary for step in self.loop],
                                     重复轮数=LOOP_REPEATS, 起点=state[0])
            return

    def record_result(self, candidate, result, snap, bag):
        action = candidate.action
        if result == "success":
            reversible = (action.verify in MOVEMENT or action.name == "equip"
                          or (action.name in {"place", "dig"} and action.item in WORKSTATIONS))
            if reversible and candidate.objective != "补给":
                self.recent_steps.append(LoopStep(task_state(snap, bag), action))
            else:
                self.recent_steps.clear()
            if self.failed_moves and candidate.objective == self.failed_moves[-1][0]:
                self.failed_moves.clear()
        else:
            self.recent_steps.clear()
            if result == "failed" and action.evidence and action.verify in MOVEMENT:
                if self.failed_moves and candidate.objective != self.failed_moves[-1][0]:
                    self.failed_moves.clear()
                self.failed_moves.append((candidate.objective, tuple(action.evidence)))

    def unsafe(self, snap, serial):
        latest = self.observer.latest
        return (not self.observer.usable(latest) or latest.scope != snap.scope
                or self.observer.danger != serial or danger(latest, self.strategy.probe))

    async def ask(self, snap, serial, deadline, options, *, consult=True, **context):
        if self.unsafe(snap, serial):
            return None
        index = None
        if consult and len(options) > 1:
            index = await self.advisor.choose(
                snap.status, options, remaining=deadline - time.monotonic(),
                abort=lambda: self.observer.wait_until_unsafe(
                    snap.scope, serial, lambda latest: danger(latest, self.strategy.probe)),
                **context,
            )
            if self.unsafe(snap, serial):
                return None
        return (0, "规则") if index is None else (index, "模型")

    async def select_advancement(self, objective, source):
        self.active_advancement = objective
        item = ROUTES[objective][0]
        label = LABELS.get(item, item)
        data = {"成就": objective, "成就名称": label, "来源": source}
        if self.batch:
            data.update(共备铁锭=self.batch.quantity, 后续成就=self.batch.followup)
        await self.journal.event("成就选择", **data)
        if self.logger is not None:
            self.logger(f"[成就选择] [{source}] {label} ({objective})")

    def material_details(self, candidate, bag):
        item, quantity, _ = ROUTES[candidate.objective]
        if item in RECIPES:
            _, materials, _ = RECIPES[item]
        elif item in SMELTS:
            materials = {SMELTS[item]: quantity}
        else:
            materials = {item: quantity}
        missing = [f"{name}×{deficit}" for name, count in materials.items()
                   if (deficit := count - stock(bag, name)) > 0]
        return "当前缺 " + "、".join(missing) if missing else "直接所需材料齐备"

    async def shared_iron_option(self, snap, inventory, bag, candidates, remaining):
        by_id = {candidate.objective: candidate for candidate in candidates}
        if IRON_TOOLS not in by_id or IRON_ARMOR not in by_id:
            return None
        recipes = [RECIPES[ROUTES[goal][0]][1] for goal in (IRON_TOOLS, IRON_ARMOR)]
        if not has_shield(inventory, bag):
            recipes.append(RECIPES["shield"][1])
        if any(stock(bag, item) < count for materials in recipes
               for item, count in materials.items() if item != "iron_ingot"):
            return None
        quantity = sum(materials["iron_ingot"] for materials in recipes)
        missing = quantity - bag["iron_ingot"]
        # 保守估算熔炼和工作站操作所需时间。
        if (missing <= 0 or bag["raw_iron"] < missing or remaining < missing * 10 + 12
                or sum(bag[fuel] * capacity for fuel, capacity in FUELS.items()) < missing):
            return None
        action = await self.strategy.need(snap, inventory, bag, "iron_ingot", quantity)
        if not action or self.strategy.probe.deferred(action.name, action_key(action)):
            return None
        return replace(by_id[IRON_TOOLS], action=action), IronBatch(IRON_ARMOR, quantity)

    async def choose_advancement(self, snap, inventory, bag, candidates, serial, deadline):
        details = [self.material_details(candidate, bag) for candidate in candidates]
        options = list(candidates)
        grouped = await self.shared_iron_option(snap, inventory, bag, options, deadline - time.monotonic())
        if grouped:
            option, batch = grouped
            options.append(option)
            points = self.scores[option.objective] + self.scores[batch.followup]
            details.append(f"共享前置方案：备齐 {batch.quantity} 块铁锭，接续 {batch.followup}，两项共 {points} 分")
        comparable = len(candidates) > 1 and candidates[1].rank >= candidates[0].rank / 2
        prompt = "结合背包、实际缺料和剩余时间选成就。可选方案包括单独完成或共备材料后接续两项。"
        if self.closing:
            prompt += "已进入收尾，优先考虑能在截止前完成的分数。"
        chosen = await self.ask(snap, serial, deadline, options, consult=bool(grouped) or comparable,
                                prompt=prompt, scores=self.scores, bag=bag, details=details)
        if chosen is None:
            return None
        index, source = chosen
        selected = options[index]
        self.batch = grouped[1] if grouped and index == len(candidates) else None
        await self.select_advancement(selected.objective, source)
        return selected, source

    async def recover(self, snap, bag, candidates, compare_advancements, serial, deadline):
        failures = [point for _, point in self.failed_moves]
        loop_actions = [step.action for step in self.loop]
        avoid = set(failures)
        avoid.update(tuple(action.evidence) for action in loop_actions if action.verify in MOVEMENT and action.evidence)
        excluded = {(action.name, action_key(action)) for action in loop_actions}
        options = []
        if backtrack := await self.strategy.explore_from_known_stand(snap, avoid=avoid):
            candidates = [*candidates, Candidate("探路", backtrack, 0)]
        for candidate in candidates:
            action = candidate.action
            if ((action.name, action_key(action)) in excluded
                    or action.verify in MOVEMENT and tuple(action.evidence) in avoid):
                continue
            if all((option.action.name, option.action.args) != (action.name, action.args) for option in options):
                options.append(candidate)
        if loop_actions and len(options) < 2:
            visited = avoid | {tuple(option.action.evidence) for option in options if option.action.verify in MOVEMENT}
            for _ in range(2 - len(options)):
                point = await self.strategy.probe.explore(snap, avoid=visited)
                if point is None:
                    break
                exit_route = await self.strategy.explore_action(snap, point, avoid=visited, dry_only=True)
                visited.add(point)
                if exit_route:
                    visited.update(map(tuple, exit_route.route["waypoints"]))
                    options.append(Candidate("探路", exit_route, 0))
        if not options:
            if loop_actions:
                self.strategy.blocked_reason = "检测到重复动作，等待可安全执行的脱困路线"
            return None, "规则"
        sequence = [action.summary for action in loop_actions]
        if sequence:
            reason = f"动作 {sequence} 已重复 {LOOP_REPEATS} 轮，位置、背包和成就均未推进，暂停重复动作。"
        else:
            reason = f"刚才的移动已两次确认失败，失败落脚点为 {failures}。"
        prompt = reason + "从已核对的备选中选择绕行、返回重新探路或切换目标。"
        details = []
        for option in options:
            action = option.action
            note = f"落脚点 {action.evidence}" if action.verify in MOVEMENT else ""
            if action.route:
                note += f"，已核对路段成本 {action.route['cost']:.1f}" if note else action.route["reason"]
            details.append(note)
        chosen = await self.ask(snap, serial, deadline, options, prompt=prompt,
                                scores=self.scores, bag=bag, details=details)
        if chosen is None:
            return None
        index, source = chosen
        selected = options[index]
        self.failed_moves.clear()
        self.recent_steps.clear()
        self.loop = ()
        if (compare_advancements and selected.objective in ROUTES
                and selected.objective != self.active_advancement):
            self.batch = None
            await self.select_advancement(selected.objective, source)
        await self.journal.event("卡关改道", 目标=selected.objective, 动作=selected.action.summary,
                                 失败落脚点=failures, 循环动作=sequence, 来源=source)
        return selected, source

    async def select(self, snap, inventory, bag, candidates, compare_advancements, serial, deadline):
        primary = candidates[0] if candidates else None
        if (primary and primary.objective not in ROUTES and primary.objective not in {self.goal, "探路"}
                and (not self.loop or primary.objective == "补给")):
            return primary, "规则"
        if self.recovering:
            return await self.recover(snap, bag, candidates, compare_advancements, serial, deadline)
        if primary is None:
            return None, "规则"
        if (compare_advancements and primary.objective in ROUTES and primary.objective != self.active_advancement):
            return await self.choose_advancement(snap, inventory, bag, candidates, serial, deadline)
        if len(candidates) > 1 and self.goal is not None and candidates[1].rank >= primary.rank / 2:
            chosen = await self.ask(snap, serial, deadline, candidates)
            if chosen is None:
                return None
            index, source = chosen
            return candidates[index], source
        return primary, "规则"
