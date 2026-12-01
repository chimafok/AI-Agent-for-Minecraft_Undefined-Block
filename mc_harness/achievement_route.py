import asyncio
import math
import time
from copy import deepcopy

from .actions import Action
from .achievement_branches import optional
from .achievement_end import explore_end, gateway, gateway_pending, observe_gateway, prepare_eyes, stronghold
from .achievement_rules import (
    BLAZE,
    BREED_ANIMAL,
    BREEDING_FOOD,
    BREEDING_SECONDS,
    DIAMOND_ARMOR,
    ENTER_END,
    FORTRESS,
    FORTRESS_BLOCKS,
    LAVA_BUCKET,
    PORTAL_TYPES,
    SLOT_NAMES,
    STRONGHOLD,
    add,
)
from .achievement_portals import (
    build_portal,
    dismantle,
    first_round_trip,
    gravel,
    liquids,
    observe_crossing,
    portal_step_safe,
    portal_travel,
)
from .inventory import FOOD_POINTS
from .probe import AIR, CARDINAL, HAZARDS, solid_ground
from .strategy import has_shield
from .world import cell, position


class AchievementRoute:
    def __init__(self, strategy, journal):
        self.strategy = strategy
        self.probe = strategy.probe
        self.api = strategy.api
        self.journal = journal
        self.state = {}
        self.saved = None
        self.window_view = None
        self.mob = None

    async def load(self):
        self.saved = await self.journal.achievement_checkpoint()

    def food_reserves(self, snap, completed, scores, remaining):
        if (snap.scope[2] == "overworld" and remaining >= BREEDING_SECONDS
                and BREED_ANIMAL in scores and BREED_ANIMAL not in completed):
            return {item: 2 for item in BREEDING_FOOD.values() if item in FOOD_POINTS}
        return {}

    async def refresh(self, snap):
        self.enter(snap)
        await observe_crossing(self, snap)
        if snap.scope[2] == "end":
            await observe_gateway(self, snap)
        await self.save()

    async def save(self):
        if self.state != self.saved:
            await self.journal.event("成就路线检查点", state=self.state)
            # Checkpoints contain JSON values. Copy before the next planning pass.
            self.saved = deepcopy(self.state)

    def enter(self, snap):
        if not self.state or self.state["server"] != snap.scope[1]:
            if self.saved and self.saved["server"] == snap.scope[1]:
                self.state = deepcopy(self.saved)
            else:
                self.state = {"server": snap.scope[1], "stage": 1, "portals": {}, "eyes": []}
        if self.state.get("death") != snap.scope[3]:
            self.state["death"] = snap.scope[3]
            self.state.pop("crossing", None)

    def note_receipt(self, action, receipt, snap):
        if action.name.startswith("window/") and action.purpose.startswith("route_"):
            result = receipt if action.name == "window/view" else receipt.get("window")
            if isinstance(result, dict):
                self.window_view = snap.scope, action.args["target"], result
        if action.verify == "route_entity" and action.summary == "喂食同种动物" and receipt.get("used"):
            fed = self.state.setdefault("fed", {})
            cutoff = time.time() - 40
            self.state["fed"] = {ident: at for ident, at in fed.items() if at > cutoff}
            self.state["fed"][str(action.args["entity_id"])] = time.time()
        if (action.purpose == "route_block" and action.args.get("item") == "water_bucket"
                and receipt.get("gained", {}).get("bucket")):
            self.state["water_poured_at"] = time.time()
        if action.verify != "route_eye" or not self.state["eyes"]:
            return
        bearing = receipt.get("bearing_deg")
        if (receipt.get("thrown") is True and receipt.get("projectile") in {"eye_of_ender", "ender_eye"}
                and type(bearing) in (int, float) and math.isfinite(bearing)):
            self.state["eyes"][-1]["bearing"] = bearing % 360

    async def before_dispatch(self, action, snap):
        if action.verify == "route_eye":
            self.state["eyes"].append({"origin": list(snap.pos), "bearing": None})
            await self.save()

    async def note_confirmed(self, action):
        if action.purpose == "route_dismantle":
            if record := self.state["portals"].get("nether"):
                record["valid"] = False
                await self.save()

    async def precheck(self, action, snap):
        point = tuple(action.evidence)
        if action.verify == "route_crossing":
            return await portal_step_safe(self, snap, point, {action.block},
                                          jump=action.args.get("jump", False), renewed=True)
        if action.purpose in {"route_place", "route_portal_frame"}:
            return (await self.strategy.work_block_reachable(snap, point, renewed=True)
                    and await self.probe.place_check(snap, point, renewed=True, any_support=True))
        if action.purpose == "route_block":
            block = await self.probe.block(snap, point, renewed=True)
            name = block.get("name")
            if name != action.block and not (action.block == "air" and name in AIR):
                return False
            if action.verify == "route_fill_eye" and (block.get("properties") or {}).get("eye") is not False:
                return False
            if action.args.get("item") == "bucket" and name in {"water", "lava"}:
                if str((block.get("properties") or {}).get("level")) != "0":
                    return False
            if action.args.get("item") in {"lava_bucket", "water_bucket"} and name in AIR:
                below = await self.probe.block(snap, add(point, dy=-1), renewed=True)
                if not solid_ground(below.get("name")) or cell(snap.pos) in {point, add(point, dy=1)}:
                    return False
            return await self.strategy.work_block_reachable(snap, point, renewed=True)
        if action.verify in {"route_entity", "route_frame"} or action.purpose == "route_entity_window":
            target = action.args.get("target") or action.args
            result = await self.api.observe("get_entities", {"radius": 4})
            return any(row.get("id") == target["entity_id"] and (pos := position(row.get("pos")))
                       and self.probe.inside(snap, pos, 1) and math.dist(snap.pos, pos) <= 3
                       for row in result.get("entities", ()))
        if action.verify == "route_pearl":
            return ((await self.probe.block(snap, point, renewed=True)).get("name") == "end_gateway"
                    and await self.strategy.work_block_reachable(snap, point, renewed=True)
                    and snap.status.get("health", 0) >= 12)
        if action.verify == "route_fish":
            return (await self.probe.floor_check(snap, cell(snap.pos))).safe
        return None

    async def verify(self, action, before, receipt, snap, observer, observed_after):
        kind = action.verify
        if kind == "route_crossing":
            latest = observer.latest
            if not observer.usable(latest) or latest.scope[1] != before["server"] or latest.scope[3] != before["death"]:
                return False
            if latest.scope[2] == action.item:
                return self.probe.inside(latest, latest.pos)
            status = await observer.status_after(snap.scope, observed_after or observer.clock())
            pos = position(status.get("pos")) if status else None
            return bool(pos and cell(pos)[::2] == tuple(action.evidence)[::2])
        if kind == "route_fill_eye":
            block = await self.probe.block(snap, tuple(action.evidence), renewed=True)
            return (block.get("properties") or {}).get("eye") is True
        if kind == "route_ignite":
            block = await self.probe.block(snap, add(tuple(action.evidence), dy=1), renewed=True)
            return block.get("name") in PORTAL_TYPES
        if kind == "route_eye":
            return receipt.get("thrown") is True
        if kind == "route_pearl":
            return receipt.get("thrown") is True
        if kind == "route_frame":
            return bool(receipt.get("hits"))
        if kind == "route_sleep":
            return receipt.get("slept") is True
        if kind == "route_fish":
            return any(receipt.get("caught", {}).get(fish, 0) > 0 for fish in
                       ("cod", "salmon", "pufferfish", "tropical_fish"))
        if kind == "route_entity":
            return bool(receipt.get("used") or receipt.get("gained"))
        if kind == "route_window":
            return isinstance(receipt.get("sections"), dict)
        if kind == "route_enchant":
            return any(result.get("enchantments") for op in receipt.get("done", ())
                       if op.get("op") == "select" for result in op.get("results", ()))
        # The receipt only confirms an interaction, never an advancement.
        return bool(receipt and (receipt.get("changed") or receipt.get("window") or receipt.get("done")
                                 or receipt.get("used") or receipt.get("gained")))

    async def hits(self, snap, types, radius=16, **extra):
        return await self.probe.visible(snap, types, radius=radius, extra=extra or None)

    async def need(self, snap, inv, bag, item, count=1):
        return await self.strategy.need(snap, inv, bag, item, count)

    async def scout(self, snap, toward=None, *, surface=False, inventory=None, bag=None):
        home = cell(snap.pos)
        # Walk in the observed bearing in verified segments, using local detours when needed.
        if toward:
            tx, tz = toward
            distance = math.hypot(tx - home[0], tz - home[2])
            if distance > 4:
                step = min(8, distance)
                point = (round(home[0] + (tx - home[0]) * step / distance),
                         home[1], round(home[2] + (tz - home[2]) * step / distance))
                avoid = {p for p in tuple(self.probe.walked)[-12:] if p != home}
                if action := await self.strategy.move_toward(snap, point, "沿观测方向探路", detour=True, avoid=avoid):
                    return action
        if surface and (entrance := self.strategy.mine_exit.entrance) and (
                home[1] < entrance[1] or home in self.strategy.passage_rooms):
            if action := await self.strategy.return_to_mine_entrance(snap, bag):
                return action
            recorded = self.strategy.mine_exit.distances(entrance)
            if inventory is not None and bag is not None and home not in recorded:
                nearby = sorted((point for point in recorded if point[1] > home[1]
                                 and math.dist(home, point) <= 16),
                                key=lambda point: (math.dist(home, point), recorded[point], point))
                for point in nearby[:8]:
                    if (await self.probe.floor_check(snap, point, renewed=True)).safe:
                        if action := await self.strategy.climb_surface(snap, inventory, bag, point, stand_goal=True):
                            return action
                        break
        avoid = set(tuple(self.probe.walked)[-32:])
        point = await self.probe.explore(snap, avoid=avoid)
        return await self.strategy.explore_action(snap, point, avoid=avoid) if point else None

    async def candidates(self, snap, inv, bag, done, scores, remaining):
        self.enter(snap)
        self.mob = None
        dim = snap.scope[2]
        await observe_crossing(self, snap)
        stage = self.state["stage"]
        if stage > 6 and stage < 13 and self.state.get("outside_island"):
            return []
        if 6 <= stage < 13 and dim == "overworld" and stage != 11:
            repair = await self.equipment(snap, inv, bag, repair=True)
            if repair:
                return [("补齐主线装备", repair, 1000)]
        if stage == 6 and dim == "overworld" and not any(bag[item] for item in ("bucket", "water_bucket", "lava_bucket")):
            return self.choice("第 6 步 补齐取水工具", await self.need(snap, inv, bag, "bucket"))
        if stage <= 6 and dim == "overworld":
            if stage < 6:
                side = await liquids(self, snap, inv, bag, done, opportunistic=True)
                if side:
                    return [("沿途岩浆与黑曜石", side, 1000)]
                return await self.early(snap, inv, bag, done, scores, remaining)
            if side := await liquids(self, snap, inv, bag, done, opportunistic=False):
                return [("第 6 步 岩浆桶与黑曜石", side, 1000)]
            if self.state.get("water_placement") and time.time() - self.state.get("water_poured_at", 0) < 2:
                return []
            if (bag["obsidian"] >= 12 and (LAVA_BUCKET in done or self.state.get("lava_banked"))
                    and not bag["lava_bucket"]):
                self.state["stage"] = stage = 7
            else:
                return self.choice("第 6 步 寻找水与岩浆源",
                                   await self.scout(snap, surface=True, inventory=inv, bag=bag))
        if stage == 7:
            if dim == "overworld" and not self.probe.dimension_allowed("nether"):
                self.state["stage"] = 13
                return await self.finish(snap, inv, bag, done, scores, remaining)
            action = await first_round_trip(self, snap, inv, bag, done, scores)
            return self.choice("第 7 步 首次下界往返", action)
        if stage == 8:
            return await self.overworld(snap, inv, bag, done, scores, remaining)
        if stage == 9:
            return await self.nether(snap, inv, bag, done, scores, remaining)
        if stage in (10, 11):
            if dim != "overworld":
                return []
            if remaining < 180 or (ENTER_END not in scores and STRONGHOLD not in scores):
                self.state["stage"] = 13
            else:
                action = await stronghold(self, snap, inv, bag, done, scores)
                if action:
                    return self.choice("第 10–11 步 主世界要塞与末地门", action)
                if self.state["stage"] < 13:
                    return await optional(self, snap, inv, bag, done, scores, remaining)
        if self.state["stage"] == 12 and dim == "end":
            if remaining > 240:
                if gateway_pending(self.state):
                    return []
                if action := await explore_end(self, snap, inv, bag, done):
                    return self.choice("第 12 步 末地探索", action)
                if self.mob:
                    return []
            self.state["stage"] = 13
        elif self.state["stage"] == 12:
            self.state["stage"] = 13
        return await self.finish(snap, inv, bag, done, scores, remaining)

    @staticmethod
    def choice(objective, action):
        return [(objective, action, 1000)] if action else []

    async def early(self, snap, inv, bag, done, scores, remaining):
        action = await self.equipment(snap, inv, bag)
        if self.state["stage"] >= 6:
            return self.choice("第 6 步 岩浆桶与黑曜石",
                               await liquids(self, snap, inv, bag, done, opportunistic=False)
                               or await self.scout(snap, surface=True, inventory=inv, bag=bag))
        if not self.strategy.waiting_for_furnace:
            # Nearby branches are considered before leaving the current location.
            branches = await optional(self, snap, inv, bag, done, scores, remaining, nearby=True)
            if branches:
                return branches
        if not action and self.mob:
            return []
        if not action and not self.strategy.waiting_for_furnace:
            action = (await self.strategy.retreat_in_mine(snap) if cell(snap.pos) in self.strategy.passage_rooms else None)
            action = action or await self.strategy.change_mining_stand(snap) or await self.scout(snap)
        return self.choice(f"第 {self.state['stage']} 步 装备主线", action)

    async def equipment(self, snap, inv, bag, *, repair=False):
        armor = inv.get("armor") or {}
        stage = self.state["stage"]
        early = (
            (1, "stone_pickaxe", 1),
            (1, "furnace", 1),
            (2, "iron_pickaxe", 1),
            (2, "shield", 1),
            (2, "iron_boots", 1),
            (2, "bucket", 1),
            (2, "iron_ingot", 2),
        )
        diamond = ((3, "diamond_pickaxe", 1), (3, "diamond_sword", 1),
                   *((4, item, 1) for _, _, item in DIAMOND_ARMOR), (5, "diamond", 2))
        for step, item, count in (diamond[:-1] if repair else (*early, *diamond)):
            if not repair and step < stage:
                # Recheck missing tools even if a later equipment step was checkpointed.
                if item in {"furnace", "iron_ingot", "iron_boots"} or (item == "stone_pickaxe" and bag["iron_pickaxe"]):
                    continue
            if item == "shield":
                if (inv.get("offhand") or {}).get("name") == "shield":
                    continue
                if has_shield(inv, bag):
                    return Action("equip", {"item": "shield", "slot": "off-hand"}, "装备盾牌", "offhand", item)
            if item == "furnace" and self.strategy.station_reserved(item):
                continue
            if item == "bucket" and sum(bag[name] for name in ("bucket", "water_bucket", "lava_bucket")):
                continue
            slot = SLOT_NAMES.get(item)
            if slot and (armor.get(slot) or {}).get("name") == item:
                continue
            if not repair:
                self.state["stage"] = max(self.state["stage"], step)
            if item.endswith("_pickaxe") and (inv.get("offhand") or {}).get("name") == item and not bag[item]:
                return self.strategy.restore_mining_pick(inv, bag, {"stone_pickaxe": 2, "iron_pickaxe": 3,
                                                                  "diamond_pickaxe": 4}[item])
            if bag[item] < count:
                return await self.need(snap, inv, bag, item, count)
            if slot and (step == 4 or stage <= 2):
                dest = "torso" if slot == "chest" else slot
                return Action("equip", {"item": item, "slot": dest}, "穿上装备", "armor", item)
        if not repair:
            self.state["stage"] = 6
        return None

    async def reach(self, snap, point, label, *, nearby=False):
        if await self.strategy.work_block_reachable(snap, point):
            return True
        if nearby:
            return None
        return await self.strategy.move_toward(snap, point, label, detour=True, work_block=True)

    async def interact(self, snap, point, block, item, summary, verify="route_receipt", *, expected="", nearby=False):
        if self.probe.deferred("interact", point):
            return None
        approach = await self.reach(snap, point, summary, nearby=nearby)
        if approach is not True:
            return approach
        args = {"pos": list(point)}
        if item:
            args["item"] = item
        return Action("interact", args, summary, verify, expected, block=block, evidence=point, purpose="route_block")

    async def dig(self, snap, inv, bag, point, block, item, *, nearby=False, tier=4, purpose=""):
        approach = await self.reach(snap, point, "靠近已观察到的材料", nearby=nearby)
        if approach is not True:
            return approach
        if self.probe.deferred("dig", point) or point == add(cell(snap.pos), dy=-1):
            return None
        around = await asyncio.gather(*(self.probe.block(snap, p) for p in
                                        (add(point, dy=1), add(point, dy=-1),
                                         *(add(point, dx, 0, dz) for dx, dz in CARDINAL))))
        hazards = HAZARDS - PORTAL_TYPES if purpose == "route_dismantle" else HAZARDS
        if any(not b or b.get("name") in hazards for b in around):
            return None
        ready, equip = self.strategy.mining_pick(inv, bag, tier)
        if not ready:
            return equip
        return self.strategy.dig_action(point, block, item, f"开采{block}", stationary=True, purpose=purpose)

    async def overworld(self, snap, inv, bag, done, scores, remaining):
        if snap.scope[2] != "overworld" or self.state.get("outside_island"):
            return []
        if branches := await optional(self, snap, inv, bag, done, scores, remaining):
            self.state["overworld_scout"] = list(cell(snap.pos))
            return branches
        if self.mob:
            return []
        origin = self.state.setdefault("overworld_scout", list(cell(snap.pos)))
        started = self.state.setdefault("overworld_scout_started", time.time())
        nether_ready = any(name not in done and name in scores for name in self.state.get("nether_leads", {}))
        if not nether_ready and math.dist(snap.pos, origin) < 32 and time.time() - started < 90 and remaining > 600:
            if action := await self.scout(snap, surface=True, bag=bag):
                return self.choice("第 8 步 主世界短程侦察", action)
        self.state["stage"] = 9
        return await self.nether(snap, inv, bag, done, scores, remaining)

    @staticmethod
    def blaze_needed(bag):
        powder = max(0, 14 - bag["ender_eye"] - bag["blaze_powder"])
        return (powder + 1) // 2

    async def entities(self, snap, types, radius=16):
        result = await self.api.observe("get_entities", {"types": sorted(types), "radius": radius})
        return [(row, pos) for row in result.get("entities", ()) if type(row.get("id")) is int
                and (pos := position(row.get("pos"))) and self.probe.inside(snap, pos, 1)]

    async def nether(self, snap, inv, bag, done, scores, remaining):
        dim = snap.scope[2]
        if self.state.get("outside_island"):
            return []
        if dim == "overworld":
            if self.state.get("nether_returned"):
                if ENTER_END not in scores and STRONGHOLD not in scores:
                    self.state["stage"] = 13
                    return await self.finish(snap, inv, bag, done, scores, remaining)
                if bag["ender_eye"] >= 14:
                    self.state["stage"] = 10
                    return self.choice("第 10 步 扫描末地门框",
                                       await stronghold(self, snap, inv, bag, done, scores))
                started = self.state.setdefault("pearl_search_started", time.time())
                if remaining > 600 and time.time() - started < 2100:
                    if action := await prepare_eyes(self, snap, inv, bag):
                        return self.choice("第 9 步 备齐 14 颗末影之眼", action)
                    if self.mob or bag["blaze_rod"] >= self.blaze_needed(bag):
                        if action := await self.scout(snap, surface=True, bag=bag):
                            return self.choice("第 9 步 搜寻末影珍珠", action)
                self.state["stage"] = 13
                return await self.finish(snap, inv, bag, done, scores, remaining)
            if remaining <= 600 or not self.probe.dimension_allowed("nether"):
                self.state["stage"] = 13
                return await self.finish(snap, inv, bag, done, scores, remaining)
            if not bag["flint_and_steel"]:
                return self.choice("第 9 步 准备打火石", await gravel(self, snap, inv, bag))
            return self.choice("第 9 步 前往下界", await portal_travel(self, snap, "nether", "nether_enter"))
        if dim != "nether":
            return []
        started = self.state.setdefault("nether_started", time.time())
        if not self.state.get("salvaged") and not self.state.get("nether_returning"):
            if not bag["flint_and_steel"] or not bag["diamond_pickaxe"] or remaining <= 420:
                self.state["nether_returning"] = True
            elif action := await dismantle(self, snap, inv, bag):
                return self.choice("第 9 步 回收下界门框", action)
            elif not self.state.get("salvaged"):
                if not self.state.get("salvage"):
                    self.state["nether_returning"] = True
                else:
                    self.strategy.blocked_reason = "留在门区，等待确认重建用的黑曜石"
                    return []
        needed = self.blaze_needed(bag)
        end_enabled = ENTER_END in scores or STRONGHOLD in scores
        need_blaze = (end_enabled and bag["blaze_rod"] < needed) or (BLAZE in scores and BLAZE not in done)
        need_fortress = FORTRESS in scores and FORTRESS not in done
        if remaining <= 420 or time.time() - started > 2400:
            self.state["nether_returning"] = True
        if not self.state.get("nether_returning"):
            if end_enabled and bag["ender_eye"] + bag["ender_pearl"] < 15:
                if action := await self.strategy.pickup(snap, "ender_pearl"):
                    return self.choice("第 9 步 拾取沿途末影珍珠", action)
            if need_blaze:
                if action := await self.strategy.pickup(snap, "blaze_rod"):
                    return self.choice("第 9 步 拾取烈焰棒", action)
                if await self.entities(snap, {"blaze"}, 16):
                    self.mob = "blaze"
            if branches := await optional(self, snap, inv, bag, done, scores, remaining, nearby=True):
                return branches
            if need_blaze or need_fortress:
                for _, point in await self.hits(snap, FORTRESS_BLOCKS, 72):
                    if action := await self.strategy.move_toward(snap, point, "沿安全路线靠近下界要塞", detour=True):
                        return self.choice("第 9 步 找下界要塞", action)
                if action := await self.scout(snap):
                    return self.choice("第 9 步 搜索下界要塞", action)
                if self.mob:
                    return []
            elif branches := await optional(self, snap, inv, bag, done, scores, remaining):
                return branches
            self.state["nether_returning"] = True
        if not self.state["portals"].get("nether", {}).get("valid"):
            if action := await build_portal(self, snap, inv, bag):
                return self.choice("第 9 步 重建下界门", action)
        return self.choice("第 9 步 用下界门回程", await portal_travel(self, snap, "overworld", "nether_return"))

    async def finish(self, snap, inv, bag, done, scores, remaining):
        if self.state.get("outside_island"):
            return []
        if branches := await optional(self, snap, inv, bag, done, scores, remaining):
            return branches
        if self.mob:
            return []
        if remaining > 240 and snap.scope[2] == "end":
            if self.state.get("end_outer_landing") and not self.state.get("end_returned_main"):
                return self.choice("第 13 步 返回末地主岛", await gateway(self, snap, bag, returning=True))
            hits = await self.hits(snap, {"end_portal"}, 128)
            if hits:
                return self.choice("第 13 步 返回主世界",
                                   await portal_travel(self, snap, "overworld", "end_exit", point=hits[0][1],
                                                            names={"end_portal"}))
            if landing := self.state.get("end_landing"):
                return self.choice("第 13 步 沿落点返回末地出口", await self.scout(snap, landing[::2]))
        if remaining > 180 and snap.scope[2] == "nether":
            return self.choice("第 13 步 返回主世界",
                               await portal_travel(self, snap, "overworld", "nether_return"))
        self.strategy.blocked_reason = "等待可在截止前完成的计分目标"
        return []
