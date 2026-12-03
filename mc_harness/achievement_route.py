import asyncio
import json
import math
import time
from copy import deepcopy

from .actions import Action
from .api import GameError
from .inventory import count_items, meets_pick_requirement, obsolete_pickaxes, stock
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
    IRON_ARMOR,
    LAVA_BUCKET,
    OVERWORLD_REQUIRED,
    PORTAL_TYPES,
    SLOT_NAMES,
    STRONGHOLD,
    UPGRADE_TOOLS,
    add,
    wearing_diamond_armor,
)
from .achievement_portals import (
    LAVA_SCAN_RADII,
    LAVA_SEARCH_LEVEL,
    LIQUID_SCAN_RADIUS,
    OBSIDIAN_RESERVE,
    build_portal,
    collect_lava,
    dismantle,
    first_round_trip,
    gravel,
    lava_bucket_surfaces,
    liquids,
    low_floor_landing,
    observe_crossing,
    portal_exit_floor,
    portal_step_safe,
    portal_travel,
    sources,
)
from .inventory import FOOD_POINTS
from .minerals import MINERAL_TARGETS
from .navigation import Terrain, dry_air
from .probe import AIR, CARDINAL, FALLING_BLOCKS, HAZARDS, WATER, ray_cells, solid_ground, thin_snow, wet_block
from .strategy import STAIR_ROCK, Candidate, MiningPassage, action_key, has_shield, interaction_stands
from .surface_search import SURFACE_DIG
from .world import cell, position, stand_position

OVERWORLD_ROUND_SECONDS = 90
OVERWORLD_RECHECK_SECONDS = 10
OVERWORLD_STALLED_ROUNDS = 3
OVERWORLD_SUPPLIES = {"book": 1, "paper": 3, "sugar_cane": 3, "leather": 1,
                      "lapis_lazuli": 1, "diamond": 2, "obsidian": 4, "enchanting_table": 1,
                      "bucket": 1, "water_bucket": 1, "wheat_seeds": 3, "wooden_hoe": 1,
                      "fishing_rod": 1, "string": 2, "stick": 3, "wheat": 2, "carrot": 2,
                      "iron_ingot": 3, "wooden_sword": 1, "@planks": 6}


def overworld_attempt(action):
    return json.dumps([action.name, action_key(action), action.args.get("item"), action.verify, action.block],
                      ensure_ascii=False)


def bucket_ray_cells(eye, aim):
    # A ray through a voxel corner can hit either adjacent block on the server.
    return tuple(dict.fromkeys(tile for dx, dz in ((0, 0), *CARDINAL)
                               for tile in ray_cells(eye, (aim[0] + dx * .06, aim[1], aim[2] + dz * .06))))


class AchievementRoute:
    def __init__(self, strategy, journal, *, unavailable=None):
        self.strategy = strategy
        self.probe = strategy.probe
        self.api = strategy.api
        self.journal = journal
        self.state = {}
        self.saved = None
        self.window_view = None
        self.mob = None
        self.overworld_advisor = None
        self.unavailable = dict(unavailable or {})

    async def load(self):
        self.saved = await self.journal.achievement_checkpoint()
        if self.saved:
            for old, new in (("gravel_heading", "heading"), ("gravel_scout_goal", "goal")):
                if value := self.saved.pop(old, None):
                    self.saved.setdefault("gravel_search", {}).setdefault(new, value)

    def food_reserves(self, snap, completed, scores, remaining):
        if (snap.scope[2] == "overworld" and remaining >= BREEDING_SECONDS
                and BREED_ANIMAL in scores and BREED_ANIMAL not in completed):
            return {item: 2 for item in BREEDING_FOOD.values() if item in FOOD_POINTS}
        return {}

    async def refresh(self, snap):
        self.enter(snap)
        await observe_crossing(self, snap)
        if self.state["stage"] == 8:
            active = self.state.get("overworld_work", {}).get("round", {})
            if active and time.time() >= active["until"]:
                self.mob = None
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
            self.state.pop("lava_heading", None)
            self.state.pop("underground_lava_sources", None)
            self.state.pop("obsidian_water_trip", None)
            self.state.pop("obsidian_advance", None)
            self.state.pop("obsidian_poured", None)
            self.state.pop("obsidian_batch", None)
            self.state.pop("gravel_work", None)
            self.state.pop("gravel_search", None)
            self.state.pop("sleep_bed", None)

    def note_receipt(self, action, receipt, snap):
        if action.verify == "route_sleep" and receipt.get("slept") is True:
            self.state["sleep_bed"] = {"pos": list(action.evidence), "block": action.block}
        if action.verify == "route_wake" and receipt.get("woke") is True:
            self.state.pop("sleep_bed", None)
        if action.name.startswith("window/") and action.purpose.startswith("route_"):
            result = receipt if action.name == "window/view" else receipt.get("window")
            if isinstance(result, dict):
                self.window_view = snap.scope, action.args["target"], result
        if action.verify == "route_entity" and action.summary == "喂食同种动物" and receipt.get("used"):
            fed = self.state.setdefault("fed", {})
            cutoff = time.time() - 40
            self.state["fed"] = {ident: at for ident, at in fed.items() if at > cutoff}
            self.state["fed"][str(action.args["entity_id"])] = time.time()
        if action.verify != "route_eye" or not self.state["eyes"]:
            return
        bearing = receipt.get("bearing_deg")
        if (receipt.get("thrown") is True and receipt.get("projectile") in {"eye_of_ender", "ender_eye"}
                and type(bearing) in (int, float) and math.isfinite(bearing)):
            self.state["eyes"][-1]["bearing"] = bearing % 360

    async def note_enchant_requirement(self, action, snap, error):
        level = (error.details.get("option") or {}).get("level_required")
        if type(level) is not int or level <= (snap.status.get("xp_level") or 0):
            return
        self.state["enchant_level"] = level
        active = self.state.get("overworld_work", {}).get("round", {})
        attempted = active.get("attempted", [])
        key = overworld_attempt(action)
        if key in attempted:
            attempted.remove(key)
        await self.save()

    async def before_dispatch(self, action, snap):
        if action.verify == "route_eye":
            self.state["eyes"].append({"origin": list(snap.pos), "bearing": None})
            await self.save()

    async def note_confirmed(self, action):
        if (self.state.get("stage") == 6 and not self.state.get("lapis_mined_for_obsidian")
                and action.name == "dig" and action.item == "lapis_lazuli"
                and action.block in MINERAL_TARGETS["lapis_lazuli"][0]):
            self.state["lapis_mined_for_obsidian"] = True
            await self.save()
        if (action.verify == "route_pour" and action.args.get("item") == "water_bucket"
                and list(action.evidence) == self.state.get("water_placement")):
            self.state["water_poured_at"] = time.time()
            await self.save()
        if (action.verify == "gain" and action.args.get("item") == "bucket" and action.item == "water_bucket"
                and list(action.evidence) == self.state.get("water_placement")):
            self.state["obsidian_poured"] = True
            self.state.pop("water_placement")
            self.state.pop("water_poured_at", None)
            await self.save()
        if action.purpose == "route_dismantle" and self.invalidate_nether_portal():
            await self.save()

    def invalidate_nether_portal(self):
        record = self.state["portals"].get("nether") or {}
        if not record.get("valid"):
            return False
        record["valid"] = False
        # Breaking the frame also removes the interior portal blocks.
        self.probe.invalidate()
        return True

    async def precheck(self, action, snap):
        point = tuple(action.evidence)
        if action.purpose == "route_obsidian_port":
            terrain = Terrain(self.probe, snap, renewed=True)
            return (snap.status.get("on_ground") is True
                    and await self.obsidian_pour_port(snap, add(point, dy=-1), origin=snap.pos,
                                                      terrain=terrain, edits={}) == (point, action.block))
        if (action.verify == "route_pour" and action.args.get("item") == "water_bucket"
                and list(point) == self.state.get("water_placement")):
            terrain = Terrain(self.probe, snap, renewed=True)
            return await self.pour_from_tunnel(snap, point, origin=snap.pos, terrain=terrain, edits={})
        if action.verify == "route_crossing":
            return await portal_step_safe(self, snap, point, {action.block},
                                          jump=action.args.get("jump", False), renewed=True)
        if action.verify == "route_portal_exit":
            return (await portal_exit_floor(self, snap, point, renewed=True)) == action.block
        if action.purpose == "route_portal_clear_snow":
            if (not thin_snow(await self.probe.block(snap, point, renewed=True))
                    or not await self.strategy.work_block_reachable(snap, point, renewed=True)):
                return False
        if action.purpose == SURFACE_DIG:
            above = await self.dig_site(snap, point, action.block, renewed=True)
            if (point == add(cell(snap.pos), dy=-1) or above is None
                    or (action.block != "snow" and above.get("name") == "snow")
                    or not await self.strategy.work_block_reachable(snap, point, renewed=True)):
                return False
        if action.purpose in {"route_place", "route_portal_frame"}:
            return (await self.strategy.work_block_reachable(snap, point, renewed=True)
                    and await self.probe.place_check(snap, point, renewed=True, any_support=True, item=action.item))
        if action.purpose == "route_bed":
            return await self.bed_site(snap, point, renewed=True)
        if action.purpose == "route_block":
            block = await self.probe.block(snap, point, renewed=True)
            name = block.get("name")
            if name != action.block and not (action.block == "air" and name in AIR):
                return False
            if action.verify == "route_wake":
                return (await self.api.observe("status")).get("is_sleeping") is True
            if action.verify == "route_fill_eye" and (block.get("properties") or {}).get("eye") is not False:
                return False
            if action.args.get("item") == "bucket" and name in {"water", "lava"}:
                if str((block.get("properties") or {}).get("level")) != "0":
                    return False
                if name == "lava" and (not await self.probe.underground_cover(snap, cell(snap.pos))
                                       or not await self.probe.underground_cover(snap, point, renewed=True)):
                    return False
                if name == "lava":
                    return await self.lava_bucket_from_tunnel(snap, point, renewed=True)
                return await self.bucket_reachable(snap, point, renewed=True)
            if action.verify == "route_pour":
                return await self.pour_reachable(snap, point, renewed=True)
            return await self.strategy.work_block_reachable(snap, point, renewed=True)
        if action.purpose == "route_hunt_material":
            return any(entity["id"] == action.target_entity and math.dist(snap.pos, pos) <= 3
                       for entity, pos in await self.entities(snap, {action.block}, 4))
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
        if kind == "route_portal_exit":
            status = await observer.status_after(snap.scope, observed_after or observer.clock())
            if not status:
                return None
            return (status.get("on_ground") is True and not status.get("in_water") and not status.get("submerged")
                    and low_floor_landing(position(status.get("pos")), tuple(action.evidence), action.block))
        if kind == "route_fill_eye":
            block = await self.probe.block(snap, tuple(action.evidence), renewed=True)
            return (block.get("properties") or {}).get("eye") is True
        if kind == "route_ignite":
            block = await self.probe.block(snap, add(tuple(action.evidence), dy=1), renewed=True)
            return block.get("name") in PORTAL_TYPES
        if kind == "route_pour":
            block = await self.probe.block(snap, tuple(action.evidence), renewed=True)
            if (block.get("name") != action.args["item"].removesuffix("_bucket")
                    or str((block.get("properties") or {}).get("level")) != "0"):
                return False
            if receipt.get("gained", {}).get(action.item):
                return True
            try:
                inventory = await observer.inventory(snap)
            except GameError:
                return None
            return stock(count_items(inventory), action.item) > before["count"]
        if kind == "route_advancement":
            try:
                progress = await self.api.observe("advancements", {
                    "ids": [action.item], "status": "completed", "include_criteria": False,
                })
            except GameError:
                return None
            if not progress.get("ready") or not observer.usable(observer.latest) or observer.latest.scope != snap.scope:
                return None
            return any(row.get("id") == action.item and row.get("status") == "completed"
                       for row in progress.get("advancements", ()))
        if kind == "route_eye":
            return receipt.get("thrown") is True
        if kind == "route_pearl":
            return receipt.get("thrown") is True
        if kind == "route_frame":
            return bool(receipt.get("hits"))
        if kind == "route_sleep":
            return receipt.get("slept") is True
        if kind == "route_wake":
            return receipt.get("woke") is True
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

    def in_mine(self, snap):
        return self.strategy.mine_exit.in_mine(snap, self.strategy.passage_rooms)

    async def underground_lava(self, snap, bag, done):
        if not bag["bucket"] or LAVA_BUCKET in done or self.state.get("lava_banked"):
            return None
        if not await self.probe.underground_cover(snap, cell(snap.pos)):
            self.state.pop("underground_lava_sources", None)
            return None
        if "underground_lava_sources" not in self.state:
            self.state["underground_lava_sources"] = [list(point) for point in await sources(self, snap, "lava")]
        points = (point for point in map(tuple, self.state["underground_lava_sources"])
                  if math.dist(snap.pos, point) <= LIQUID_SCAN_RADIUS)
        return await collect_lava(self, snap, points, refresh=True)

    async def mine_lava_targets(self, snap, points):
        return await lava_bucket_surfaces(self, snap, (point for point in points
                                                      if not self.probe.deferred("interact", point)), enclosed=True)

    async def approach_mine_lava(self, snap, inv, bag, targets):
        if targets:
            return await self.strategy.plan_mining_approach(snap, inv, bag, targets,
                                                           can_interact=self.lava_bucket_from_tunnel)
        return None

    async def search_mine_for_lava(self, snap, inv, bag, done):
        home = cell(snap.pos)
        if not await self.probe.underground_cover(snap, home):
            entrance = self.strategy.mine_exit.entrance
            if entrance and home != entrance:
                if action := await self.strategy.return_to_mine_entrance(snap, bag):
                    return action
            return await self.strategy.descend(snap, inv, bag, item="diamond", passage_only=True)
        if bag["bucket"] and LAVA_BUCKET not in done and not self.state.get("lava_banked"):
            for radius in LAVA_SCAN_RADII:
                hits = await sources(self, snap, "lava", radius=radius)
                targets = await self.mine_lava_targets(snap, hits)
                if targets:
                    break
            if action := await self.approach_mine_lava(snap, inv, bag, targets):
                return action
            if not targets and home[1] > LAVA_SEARCH_LEVEL:
                if descent := await self.strategy.descend(snap, inv, bag, item="diamond", passage_only=True):
                    return descent
        heading = self.state.get("lava_heading")
        directions = (tuple(heading),) if heading else CARDINAL
        for dx, dz in directions:
            landing = add(home, dx, 0, dz)
            if action := await self.strategy.continue_mining_passage(
                    snap, inv, bag, step=MiningPassage(home, landing),
                    dig_summary="沿同一方向开挖寻找岩浆", local_only=True):
                self.state["lava_heading"] = [dx, dz]
                return action
        self.strategy.blocked_reason = "等待确认岩浆搜寻矿道的下一步安全"
        return None

    async def scout(self, snap, toward=None, *, surface=False, inventory=None, bag=None, direction=None, avoid=()):
        home = cell(snap.pos)
        # Walk in the observed bearing in verified segments, using local detours when needed.
        if toward:
            tx, tz = toward
            distance = math.hypot(tx - home[0], tz - home[2])
            if distance > 4:
                step = min(8, distance)
                point = (round(home[0] + (tx - home[0]) * step / distance),
                         home[1], round(home[2] + (tz - home[2]) * step / distance))
                recent = {p for p in tuple(self.probe.walked)[-12:] if p != home}
                if action := await self.strategy.move_toward(snap, point, "沿观测方向探路", detour=True,
                                                             avoid=recent.union(avoid)):
                    return action
        if surface and (entrance := self.strategy.mine_exit.entrance) and self.in_mine(snap):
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
        directions = CARDINAL if direction is None else (direction,)
        if direction is None:
            avoid = set(self.probe.walked).union(avoid)
        elif surface:
            avoid = self.strategy.mine_exit.mine_stands.union(avoid)
        point = await self.probe.explore(snap, avoid=avoid, directions=directions)
        return await self.strategy.explore_action(snap, point, avoid=avoid) if point else None

    async def candidates(self, snap, inv, bag, done, scores, remaining):
        self.enter(snap)
        self.mob = None
        dim = snap.scope[2]
        await observe_crossing(self, snap)
        stage = self.state["stage"]
        if dim == "overworld" and self.state.get("sleep_bed"):
            if snap.status.get("is_sleeping") is True:
                return self.choice("起床", await self.wake(snap))
            self.state.pop("sleep_bed", None)
        if stage > 6 and stage < 13 and self.state.get("outside_island"):
            return []
        if 6 <= stage < 13 and dim == "overworld" and stage not in {8, 11}:
            repair = await self.equipment(snap, inv, bag, repair=True)
            if repair:
                return [("补齐主线装备", repair, 1000)]
        if stage <= 6 and dim == "overworld":
            if stage < 6:
                if wearing_diamond_armor(inv) or bag["lava_bucket"]:
                    if not bag["lava_bucket"] and (side := await self.underground_lava(snap, bag, done)):
                        return self.choice("矿道内先找岩浆源", side)
                    if bag["lava_bucket"] and (side := await liquids(
                            self, snap, inv, bag, done, opportunistic=True, lava_only=True)):
                        return self.choice("沿途处理岩浆桶", side)
                choices = await self.early(snap, inv, bag, done, scores, remaining)
                stage = self.state["stage"]
                if stage < 6:
                    return choices
            if not self.state.get("lapis_mined_for_obsidian"):
                action = await self.strategy.gather(snap, inv, bag, "lapis_lazuli", pick_up=False)
                if not action and not self.strategy.waiting_for_furnace:
                    action = await self.scout(snap, surface=True, inventory=inv, bag=bag)
                return self.choice("第 6 步 先开采青金石", action)
            if not bag["lapis_lazuli"]:
                return self.choice("第 6 步 收集青金石", await self.need(snap, inv, bag, "lapis_lazuli"))
            if not any(bag[item] for item in ("bucket", "water_bucket", "lava_bucket")):
                return self.choice("第 6 步 补齐取水工具", await self.need(snap, inv, bag, "bucket"))
            if side := await liquids(self, snap, inv, bag, done, opportunistic=False):
                return [("第 6 步 岩浆桶与黑曜石", side, 1000)]
            if self.state.get("water_placement") and time.time() - self.state.get("water_poured_at", 0) < 2:
                return []
            if (bag["obsidian"] >= OBSIDIAN_RESERVE and (LAVA_BUCKET in done or self.state.get("lava_banked"))
                    and (not bag["lava_bucket"] or self.state.get("lava_retained"))):
                self.state["stage"] = stage = 7
            else:
                return self.choice("第 6 步 沿矿道寻找岩浆源",
                                   await self.search_mine_for_lava(snap, inv, bag, done))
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
        action = await self.equipment(snap, inv, bag, completed=done)
        if self.state["stage"] >= 6:
            return []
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

    async def equipment(self, snap, inv, bag, *, repair=False, completed=()):
        armor = inv.get("armor") or {}
        stage = self.state["stage"]
        obsolete_picks = obsolete_pickaxes(inv, bag)
        early = (
            (1, "stone_pickaxe", 1),
            (1, "furnace", 1),
            (2, "iron_pickaxe", 1),
            (2, "shield", 1),
            (2, "iron_boots", 1),
            (2, "bucket", 2),
            (2, "iron_ingot", 2),
        )
        diamond = ((3, "diamond_pickaxe", 1), (3, "diamond_sword", 1),
                   *((4, item, 1) for _, _, item in DIAMOND_ARMOR), (5, "diamond", 2))
        for step, item, count in (diamond[:-1] if repair else (*early, *diamond)):
            if item == "iron_boots" and IRON_ARMOR in completed and wearing_diamond_armor(inv):
                continue
            if item in obsolete_picks and (step < stage or UPGRADE_TOOLS in completed):
                continue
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
            if item == "bucket":
                count -= bag["water_bucket"] + bag["lava_bucket"]
            slot = SLOT_NAMES.get(item)
            if slot and (armor.get(slot) or {}).get("name") == item:
                continue
            if not repair:
                self.state["stage"] = max(self.state["stage"], step)
            if bag[item] < count:
                return await self.need(snap, inv, bag, item, count)
            if slot and (step == 4 or stage <= 2):
                dest = "torso" if slot == "chest" else slot
                return Action("equip", {"item": item, "slot": dest}, "穿上装备", "armor", item)
        if not repair:
            self.state["stage"] = 6
        return None

    async def reach(self, snap, point, label, *, nearby=False, renewed=False):
        if await self.strategy.work_block_reachable(snap, point, renewed=renewed):
            return True
        if nearby:
            return None
        return await self.strategy.move_toward(snap, point, label, detour=True, work_block=True)

    async def wake(self, snap):
        if bed := self.state.get("sleep_bed"):
            return await self.interact(snap, tuple(bed["pos"]), bed["block"], "", "睡床后立即起床",
                                       "route_wake", nearby=True)
        return None

    async def bed_site(self, snap, point, *, renewed=False):
        if not await self.strategy.work_block_reachable(snap, point, renewed=renewed):
            return False
        # /place aims at the top face under the foot. Avoid diagonal placement, where yaw can select either axis.
        dx, _, dz = (target + .5 - origin for target, origin in zip(point, snap.pos))
        if abs(abs(dx) - abs(dz)) < .5:
            return False
        head = add(point, 1 if dx > 0 else -1, 0, 0) if abs(dx) > abs(dz) else add(point, 0, 0, 1 if dz > 0 else -1)
        if cell(snap.pos) in {point, head}:
            return False
        for part in (point, head):
            if not self.probe.inside(snap, part):
                return False
            feet, above, support = await asyncio.gather(*(
                self.probe.block(snap, target, renewed=renewed) for target in
                (part, add(part, dy=1), add(part, dy=-1))))
            if not (dry_air(feet) and dry_air(above) and solid_ground(support.get("name")) and not wet_block(support)):
                return False
        return True

    async def interact(self, snap, point, block, item, summary, verify="route_receipt", *, expected="", nearby=False):
        if self.probe.deferred("interact", point):
            return None
        if verify == "route_pour":
            if (await self.probe.block(snap, point)).get("name") not in AIR:
                return None
            approach = await self.approach_pour(snap, point, summary, nearby=nearby)
        elif block == "lava" and item == "bucket":
            approach = True if await self.lava_bucket_from_tunnel(snap, point) else None
        elif block == "water" and item == "bucket":
            approach = await self.approach_water(snap, point, summary, nearby=nearby)
        else:
            approach = await self.reach(snap, point, summary, nearby=nearby)
        if approach is not True:
            return approach
        args = {"pos": list(point)}
        if item:
            args["item"] = item
        return Action("interact", args, summary, verify, expected, block=block, evidence=point, purpose="route_block")

    async def lava_bucket_from_tunnel(self, snap, point, *, renewed=False, origin=None, terrain=None, edits=None):
        origin = snap.pos if origin is None else origin
        terrain = terrain or Terrain(self.probe, snap, renewed=renewed)
        edits = edits or {}
        stand = cell(origin)
        return (await terrain.lava_compartment(stand, point, edits)
                and await terrain.tunnel_stand(stand, edits)
                and await self.bucket_reachable(snap, point, origin=origin, terrain=terrain, edits=edits))

    async def water_bucket_from_tunnel(self, snap, point, *, origin, terrain, edits):
        return (await terrain.tunnel_stand(cell(origin), edits)
                and await self.bucket_reachable(snap, point, origin=origin, terrain=terrain, edits=edits))

    async def approach_water(self, snap, point, label, *, nearby):
        if await self.bucket_reachable(snap, point):
            return True
        if nearby:
            return None

        async def reachable(state, terrain):
            return await self.bucket_reachable(snap, point, origin=stand_position(state.point), terrain=terrain)

        return await self.strategy.resource_route(snap, point, interaction_stands(point), label, check=reachable)

    async def bucket_reachable(self, snap, point, *, renewed=False, origin=None, terrain=None, edits=None):
        origin = snap.pos if origin is None else origin
        x, y, z = point
        eye = (origin[0], origin[1] + 1.62, origin[2])
        # The bucket API aims a little below the surface rather than at a block face.
        aim = (x + .5, y + .85, z + .5)
        recovering_water = list(point) == self.state.get("water_placement")
        if ((not recovering_water and eye[1] <= aim[1])
                or math.dist(origin, point) > 3.5 or math.dist(eye, aim) > 4):
            return False
        terrain = terrain or Terrain(self.probe, snap, renewed=renewed)
        crossings = (*bucket_ray_cells(eye, aim), add(point, dy=1))
        return all(dry_air(block) or (recovering_water and block.get("name") == "water"
                                      and (block.get("properties") or {}).get("level") not in (None, 0, "0"))
                   for block in await terrain.read(crossings, edits or {}))

    async def approach_pour(self, snap, point, label, *, nearby):
        if await self.pour_reachable(snap, point):
            return True
        if nearby:
            return None
        stands = {add(point, dx, dy, dz) for dx in range(-2, 3) for dz in range(-2, 3)
                  for dy in (0, 1, 2) if 0 < abs(dx) + abs(dz) <= 2}

        async def has_clear_face(state, terrain):
            return await self.pour_reachable(snap, point, origin=stand_position(state.point), terrain=terrain)

        return await self.strategy.resource_route(snap, point, stands, label, check=has_clear_face, uphill=True)

    async def pour_from_tunnel(self, snap, point, *, origin, terrain, edits):
        stand = cell(origin)
        return (point[1] < stand[1] and await terrain.sheltered_work_stand(stand, edits)
                and await self.pour_reachable(snap, point, origin=origin, terrain=terrain, edits=edits))

    async def obsidian_pour_port(self, snap, target, *, origin, terrain, edits):
        stand, port = cell(origin), add(target, dy=1)
        if (stand[1] != port[1] or math.dist(stand, port) != 1
                or self.strategy.passage_cell_protected(port) or self.probe.deferred("dig", port)):
            return None
        wall, lintel, *sides = await terrain.read(
            (port, add(port, dy=1), *(add(port, dx, 0, dz) for dx, dz in CARDINAL)), edits)
        name = wall.get("name")
        if (name not in STAIR_ROCK or wall.get("diggable") is False
                or not solid_ground(lintel.get("name")) or lintel.get("name") in FALLING_BLOCKS
                or any(not block or block.get("name") in HAZARDS or wet_block(block)
                       for block in (wall, lintel, *sides))):
            return None
        if (await self.pour_from_tunnel(snap, target, origin=origin, terrain=terrain, edits={**edits, port: "air"})
                and await self.strategy.work_block_reachable(snap, port, origin=origin, terrain=terrain, edits=edits)):
            return port, name
        return None

    async def plan_obsidian_pour(self, snap, point, *, origin, terrain, edits):
        return (await self.pour_from_tunnel(snap, point, origin=origin, terrain=terrain, edits=edits)
                or bool(await self.obsidian_pour_port(snap, point, origin=origin, terrain=terrain, edits=edits)))

    async def pour_reachable(self, snap, point, *, renewed=False, origin=None, terrain=None, edits=None):
        origin = snap.pos if origin is None else origin
        x, y, z = point
        eye = (origin[0], origin[1] + 1.62, origin[2])
        aim = (x + .5, y - .01, z + .5)
        if (y > math.floor(origin[1]) or math.dist(origin, point) > 3.5 or math.dist(eye, aim) > 4
                or cell(origin) in {point, add(point, dy=1)}):
            return False
        terrain = terrain or Terrain(self.probe, snap, renewed=renewed)
        edits = edits or {}
        if not dry_air(await terrain.block(point, edits)):
            return False
        support = await terrain.block(add(point, dy=-1), edits)
        if not solid_ground(support.get("name")):
            return False
        blocks = await terrain.read(bucket_ray_cells(eye, aim), edits)
        return all(map(dry_air, blocks))

    async def dig_site(self, snap, point, block, *, purpose="", renewed=False):
        if self.probe.deferred("dig", point):
            return None
        target, above, *around = await asyncio.gather(*(self.probe.block(snap, p, renewed=renewed) for p in
                                                       (point, add(point, dy=1), add(point, dy=-1),
                                                        *(add(point, dx, 0, dz) for dx, dz in CARDINAL))))
        hazards = HAZARDS - PORTAL_TYPES if purpose == "route_dismantle" else HAZARDS
        if (target.get("name") != block or target.get("diggable") is False
                or not above or above.get("name") in HAZARDS | WATER | FALLING_BLOCKS
                or any(not b or b.get("name") in hazards for b in around)):
            return None
        return above

    async def dig(self, snap, bag, point, block, item, *, nearby=False, tier=4, purpose="", renewed=False):
        if point == add(cell(snap.pos), dy=-1):
            return None
        if await self.dig_site(snap, point, block, purpose=purpose, renewed=renewed) is None:
            return None
        approach = await self.reach(snap, point, "靠近已观察到的材料", nearby=nearby, renewed=renewed)
        if approach is not True:
            return approach
        if not meets_pick_requirement(bag, tier):
            return None
        return self.strategy.dig_action(point, block, item, f"开采{block}", stationary=True, purpose=purpose)

    def overworld_missing(self, done, scores):
        return (OVERWORLD_REQUIRED & scores.keys()) - done

    async def advance_overworld(self, snap, inv, bag, done, scores, remaining, reason):
        missing = self.overworld_missing(done, scores)
        work = self.state.get("overworld_work", {})
        self.state["overworld_exit"] = {"reason": reason, "missing": sorted(missing),
                                        "last_attempts": work.get("last_attempts", []),
                                        "last_result": work.get("last_result"),
                                        "unavailable": {name: self.unavailable[name]
                                                        for name in sorted(missing & self.unavailable.keys())}}
        self.state["stage"] = 9
        await self.save()
        await self.journal.event("第 8 步结束", **self.state["overworld_exit"])
        return await self.nether(snap, inv, bag, done, scores, remaining)

    async def advise_overworld(self, snap, bag, needed, work):
        search = work["round"]
        if search["advised"]:
            return
        search["advised"] = True
        work["blocked_reason"] = self.strategy.blocked_reason
        await self.save()
        if self.overworld_advisor:
            options = [Candidate("换方向侦察", Action("", {}, f"检查方向 {dx},{dz} 的安全地形", ""), 0)
                       for dx, dz in CARDINAL]
            index = await self.overworld_advisor(snap, options, bag, needed, work)
            if type(index) is int and 0 <= index < len(CARDINAL):
                search["direction"] = index

    async def overworld(self, snap, inv, bag, done, scores, remaining):
        if snap.scope[2] != "overworld" or self.state.get("outside_island"):
            return []
        if remaining <= 0:
            return []
        missing = self.overworld_missing(done, scores)
        needed = missing - self.unavailable.keys()
        work = self.state.setdefault("overworld_work", {"rounds": 0, "visited": [], "progress": {}})
        now = time.time()
        home = list(cell(snap.pos))
        if home not in work["visited"]:
            work["visited"].append(home)
        if not needed:
            # Offer a nearby side task once; its failure never holds the stage transition.
            if not work.get("side_task"):
                work["side_task"] = True
                sides = scores.keys() - OVERWORLD_REQUIRED
                if choices := await optional(self, snap, inv, bag, done, scores, remaining,
                                             nearby=True, only=sides):
                    return choices
            return await self.advance_overworld(snap, inv, bag, done, scores, remaining,
                                                "确认不可完成" if missing else "必做成就完成")
        tallies = {name: min(stock(bag, name), limit) for name, limit in OVERWORLD_SUPPLIES.items()}
        xp_goal = max(3, self.state.get("enchant_level", 1))
        tallies["经验"] = min(snap.status.get("xp_level", 0) or 0, xp_goal)
        tallies["经验进度"] = (snap.status.get("xp_progress", 0) or 0) if tallies["经验"] < xp_goal else 0
        for name, count in bag.items():
            if name.endswith(("_wool", "_bed")):
                tallies[name] = min(count, 3 if name.endswith("_wool") else 1)
        progress = work["progress"]
        observation = [list(snap.scope), snap.revision]
        round_state = work.setdefault("round", {"until": now + min(OVERWORLD_ROUND_SECONDS, remaining),
                                                  "attempted": [], "advised": False, "observation": observation})
        if "needed" in work and (needed < set(work["needed"])
                                 or any(count > progress.get(name, 0) for name, count in tallies.items())):
            work["rounds"] = 0
            round_state["progress"] = True
            work.pop("idle_until", None)
        work["needed"] = sorted(needed)
        for name, count in tallies.items():
            if count > progress.get(name, 0):
                progress[name] = count
        def accept(action):
            return overworld_attempt(action) not in round_state["attempted"]

        if now < round_state["until"]:
            idle_until = work.get("idle_until")
            if idle_until is not None and (now < idle_until or observation == round_state.get("observation")):
                self.strategy.blocked_reason = "等待主世界成就前置重新核对"
                return []
            recheck = work.pop("idle_until", None) is not None
            choices = await optional(self, snap, inv, bag, done, scores, remaining, only=needed, accept=accept)
            if not choices:
                choices = await optional(self, snap, inv, bag, done, scores, remaining,
                                         only=needed, accept=accept, proactive=True)
            if not choices and not self.mob:
                choices = await optional(self, snap, inv, bag, done, scores, remaining,
                                         only=scores.keys() - OVERWORLD_REQUIRED, accept=accept, proactive=True)
            if choices:
                self.mob = None
                action = choices[0][1]
                key = overworld_attempt(action)
                round_state["attempted"].append(key)
                if (choices[0][0] in needed and action.verify in {"route_entity", "route_sleep", "route_enchant", "route_fish"}
                        and key not in work.setdefault("reachable", [])):
                    work["reachable"].append(key)
                    work["rounds"] = 0
                    round_state["progress"] = True
                return choices
            if self.mob:
                return []
            await self.advise_overworld(snap, bag, needed, work)
            directions = CARDINAL[work["rounds"]:] + CARDINAL[:work["rounds"]]
            if (index := round_state.get("direction")) is not None:
                direction = CARDINAL[index]
                directions = (direction, *(other for other in directions if other != direction))
            visited = {tuple(point) for point in work["visited"]}
            for direction in directions:
                if action := await self.scout(snap, surface=True, inventory=inv, bag=bag,
                                              direction=direction, avoid=visited):
                    if accept(action):
                        round_state["attempted"].append(overworld_attempt(action))
                        return self.choice("第 8 步 搜寻成就前置", action)
            if not recheck and time.time() < round_state["until"]:
                round_state["observation"] = observation
                work["idle_until"] = min(round_state["until"], time.time() + OVERWORLD_RECHECK_SECONDS)
                return []
        if observation == round_state.get("observation"):
            self.strategy.blocked_reason = "等待新的主世界观测"
            return []
        if not round_state.get("progress"):
            await self.advise_overworld(snap, bag, needed, work)
        work.pop("round", None)
        work.pop("idle_until", None)
        if round_state.get("progress"):
            return []
        work["rounds"] += 1
        work["last_attempts"] = round_state["attempted"][-8:]
        await self.journal.event("主世界成就卡关", 轮数=work["rounds"], 缺项=sorted(needed),
                                 尝试=work["last_attempts"])
        if work["rounds"] >= OVERWORLD_STALLED_ROUNDS:
            return await self.advance_overworld(snap, inv, bag, done, scores, remaining, "连续三轮无进展")
        return []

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
