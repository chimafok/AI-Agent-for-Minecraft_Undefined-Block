import asyncio
import math
import time
from dataclasses import asdict, dataclass, replace

from .actions import INVENTORY_CLEANUP, LEGACY_PASSAGE_SUMMARY, PASSAGE_SHELL_CLEARANCE, Action, recorded_action
from .api import GameError, action_wait_seconds
from .furnace import remember_view
from .inventory import BRIDGE_BLOCKS, LOGS, PLANKS, count_items, inventory_cleanup_amounts, stock
from .mine_exit import MINE_EXIT_DIRECT, MINE_EXIT_FLOOR_REPAIR, MINE_FLOOR_REPLACEMENT, MINE_RETURN_STEPS
from .navigation import Terrain, follows_surface, follows_walk, on_dry_shore, return_cell_protected
from .probe import AIR, HAZARDS, MINING_SHELTER_TIMEOUT, WATER, pillar_site_safe, wet_block
from .safety import approaching_hostile, danger, environmental_danger, immediate_danger, low_oxygen, unsafe_destination
from .strategy import (
    BLOCK_BREAKS, MINERAL_DIG_FOOT_RANGE, MINE_ORES, PASSAGE_RECESS_CUTS,
    WORKSTATIONS, PassageSupply, action_key, eye_distance, log_in_reach, wood_dig_in_reach,
)
from .world import cell, low_floor_landing, position, recorded_stand, stand_cell, stand_position, status_cell

HELD_MOVEMENT = {"sprint", "evade", "burst"}
UNCERTAIN_ERRORS = {"interrupted", "dead", "not_connected", "inventory_full"}
PENDING_RECHECK_TIMEOUT = 8.0
RETREAT_HANDOFF_LEAD = 0.45
RETREAT_HANDOFF_MARGIN = 0.30


@dataclass(frozen=True)
class HeldMovement:
    action: Action
    scope: tuple
    origin: tuple
    expires: float
    danger: int
    stand: tuple | None = None


def same_world(before, scope):
    return all(before.get(field, value) == value
               for field, value in zip(("server", "dimension", "death"), scope[1:]))


def sprint_progress(start, limit, status, *, origin=None):
    pos = position(status.get("pos"))
    if not start or not pos or status.get("in_water") or status.get("submerged"):
        return None
    home = origin or cell(start)
    axis = 0 if limit[0] != home[0] else 2
    across = 2 - axis
    if status_cell(status, pos)[1] != home[1] or abs(pos[across] - (home[across] + 0.5)) > 0.25:
        return None
    sign = 1 if limit[axis] > home[axis] else -1
    advance = (pos[axis] - start[axis]) * sign
    if -0.2 <= advance <= (limit[axis] + 0.5 - start[axis]) * sign:
        return advance
    return None


def evade_progress(start, point, status, *, origin=None):
    pos = position(status.get("pos"))
    if not start or not pos or status.get("in_water") or status.get("submerged"):
        return None
    home, here = origin or cell(start), status_cell(status, pos)
    if not all(min(a, b) <= value <= max(a, b) for a, b, value in zip(home, point, here)):
        return None
    x, _, z = stand_position(point)
    dx, dz = x - start[0], z - start[2]
    distance = math.hypot(dx, dz)
    if not distance:
        return None
    advance = ((pos[0] - start[0]) * dx + (pos[2] - start[2]) * dz) / distance
    return advance if -0.2 <= advance <= distance + 0.28 else None


class Executor:
    def __init__(self, api, observer, probe, journal, strategy, *, combat=None, achievement_route=None):
        self.api = api
        self.observer = observer
        self.probe = probe
        self.journal = journal
        self.strategy = strategy
        self.combat = combat
        self.achievement_route = achievement_route
        self.active = None
        self._interrupted = False
        self._off_route = False
        self._stop_lock = asyncio.Lock()
        self._next_stop = 0
        self.pending = {}
        self.recovery_started = {}
        self.confirmed_actions = 0
        self.confirmed_ore_breaks = set()
        self.held_movement = None
        self.shield_scope = None
        self.retreat_sample = None
        self.retreat_origin = None

    async def load(self):
        self.pending = dict(await self.journal.pending_actions())

    async def restore_confirmed_state(self, snap):
        if self.strategy.scope == snap.scope:
            return
        self.strategy.enter(snap)
        self.confirmed_ore_breaks.clear()

        workstations, walks, mining, supply, abandoned = await asyncio.gather(
            self.journal.confirmed_station_actions(WORKSTATIONS), self.journal.recent_confirmed_walks(),
            self.journal.confirmed_mining_actions(LEGACY_PASSAGE_SUMMARY),
            self.journal.latest_mining_supply(), self.journal.abandoned_veins(snap.scope),
        )
        if supply and same_world(supply["before"], snap.scope):
            self.strategy.mining_supply = PassageSupply.restore(supply["mining_supply"])
        for entry in workstations:
            if same_world(entry["before"], snap.scope):
                action = recorded_action(entry)
                self.strategy.record_station_action(action, entry["before"].get("count", 0), recorded_stand(entry["before"]))
                self.strategy.record_craft(action)
        for entry in walks:
            if same_world(entry["before"], snap.scope) and (point := tuple(entry["action"]["evidence"])):
                if not self.probe.walked or self.probe.walked[-1] != point:
                    self.probe.walked.append(point)
        last_ore = None
        restored_vein = abandoned[-1]["state"] if abandoned else None
        vein_cutoff = abandoned[-1]["after_action"] if abandoned else 0
        self.strategy.abandoned_vein_points.update(
            (record["item"], tuple(point)) for record in abandoned for point in record["points"]
        )
        for entry in mining:
            if not same_world(entry["before"], snap.scope):
                continue
            action = recorded_action(entry)
            if entry.get("mine_walk"):
                self.strategy.mine_exit.record(action, recorded_stand(entry["before"]), entry.get("mine_exit_entrance"))
            self.strategy.record_passage_action(action, recorded_stand(entry["before"]))
            if entry["id"] > vein_cutoff and entry.get("vein"):
                restored_vein = entry["vein"]
            if action.name == "dig" and (ore := MINE_ORES.get(action.block)) and action.item == ore[0]:
                self.confirmed_ore_breaks.add(action.item)
                if action.verify in BLOCK_BREAKS and (last_ore is None or ore[1] >= last_ore[0]):
                    last_ore = ore[1], entry, action
        if restored_vein is not None:
            self.strategy.vein_item = restored_vein["item"]
            self.strategy.vein_frontier.update(map(tuple, restored_vein["points"]))
            self.strategy.pending_veins.update(
                (item, set(map(tuple, points))) for item, points in restored_vein.get("pending", {}).items()
            )
        elif last_ore:
            _, entry, action = last_ore
            self.strategy.record_mined_drop(action, entry["before"]["count"])
            self.strategy.mined_drop = None
            self.strategy.mined_drops.clear()

    async def interrupt(self):
        if self._stop_lock.locked() or time.monotonic() < self._next_stop:
            return False
        async with self._stop_lock:
            self._interrupted = True
            result = {}
            try:
                result = await self.api.stop()
                released = result.get("released") is True or (
                    result.get("stopped") is True and result.get("action") is None)
            except GameError:
                released = False
            self._next_stop = time.monotonic() + 0.5
            if released:
                self.held_movement = None
                self.observer.wake_status.set()
            await self.journal.event("中断", 已释放=released, 等待毫秒=result.get("wait_ms"),
                                     动作=result.get("action"))
            return released

    async def safety_loop(self):
        while True:
            await self.observer.changed.wait()
            self.observer.changed.clear()
            snap, active = self.observer.latest, self.active
            held = self.held_movement
            replacing = held and active and active[0] is not held.action and active[0].verify in HELD_MOVEMENT
            if held and snap and not replacing:
                if snap.scope != held.scope or not self.observer.usable(snap):
                    await self.interrupt()
                    continue
                if time.monotonic() >= held.expires:
                    self.held_movement = None
                else:
                    moving_safely = self.held_progress(held.action, held.origin, snap, origin=held.stand) is not None
                    if not moving_safely or self.threatened(held.action, snap, held.danger, in_flight=True):
                        await self.interrupt()
                        continue
            if not active or not snap:
                continue
            action, scope, serial = active
            if (not action.emergency and not self.intentional(action) and snap.scope == scope and self.observer.usable(snap)
                    and self.observer.danger == serial and not immediate_danger(snap, self.probe, self.combat)):
                try:
                    async with asyncio.timeout(MINING_SHELTER_TIMEOUT):
                        await self.probe.refresh_hostile_cover(snap)
                except TimeoutError:
                    pass
                snap = self.observer.latest
                if self.active is not active or snap is None:
                    continue
            if snap.scope != scope or not self.observer.usable(snap):
                await self.interrupt()
            elif self.left_planned_movement(action, snap):
                self._off_route = True
                await self.interrupt()
            elif self.threatened(action, snap, serial, in_flight=True):
                await self.interrupt()
            elif action.name == "dig" and action.evidence and not action.emergency:
                preserves = await self.probe.preserves_mining_shelter(snap, tuple(action.evidence))
                if not preserves and self.active is active:
                    await self.interrupt()

    def left_planned_movement(self, action, snap):
        if action.verify == "surface_move":
            crossing = self.strategy.surface_crossing
            return (crossing is None or crossing.landing != action.evidence
                    or not follows_surface(crossing.start, stand_position(crossing.landing), snap.pos, crossing.drift))
        if not action.route or (action.name != "move_to" and action.verify != "sprint"):
            return False
        if (snap.status.get("in_water") or snap.status.get("submerged")) and not action.args.get("allow_water"):
            return True
        if action.route["kind"] == "pathfinder" or not action.route.get("waypoints"):
            return False
        origin, waypoints = action.route["origin"], action.route["waypoints"]
        point = stand_cell(snap)
        if follows_walk(origin, waypoints, point, airborne=snap.status.get("on_ground") is not True):
            return False
        x, y, z = point
        above = (x, y + 1, z)
        if above in map(tuple, (origin, *waypoints)):
            floor = self.probe.cached_block(snap.scope, point).get("name")
            return not low_floor_landing(snap.pos, above, floor)
        return True

    async def reject_route(self, action, reason, cooldown):
        if not action.route:
            return
        route = action.route
        origin, landing = tuple(route["origin"]), tuple(route["landing"])
        if action.purpose == MINE_EXIT_DIRECT:
            self.strategy.mine_exit.direct_return_blocked = True
        elif action.purpose == "retreat_walk":
            self.probe.defer("move_to", landing, cooldown)
        elif route["kind"] == "pathfinder":
            self.probe.defer("pathfinder_goal", tuple(route["target"][::2]), cooldown)
        else:
            self.probe.defer_edge(origin, landing, route["kind"], cooldown)
        if action.purpose != "retreat_walk":
            self.probe.invalidate()
            self.strategy.mining_route = None
            if self.strategy.mining_passage and self.strategy.mining_passage.origin == origin:
                self.strategy.mining_passage = None
        await self.journal.event("重新规划", 目标=route["target"], 起点=origin, 下一站=landing, 原因=reason)

    def intentional(self, action):
        return (self.combat is not None and not action.emergency and not action.food_supply
                and action.target_entity is not None
                and action.purpose not in {"route_item_frame", "route_hunt_material"})

    def threatened(self, action, snap, serial, *, in_flight=False):
        if self.combat and action.purpose == "engagement_weapon":
            return not self.combat.can_prepare_weapon(snap, self.combat.threats(snap), action.item)
        if self.combat and action.purpose == "shulker_intercept":
            return not in_flight and self.combat.incoming_shulker_bullet(snap) != action.target_entity
        if (self.combat and (not action.emergency or action.purpose in {"retreat_walk", "retreat_surface"})
                and self.combat.incoming_shulker_bullet(snap) is not None):
            return True
        if self.combat and action.verify == "shield" and self.combat.active(snap):
            return bool(self.combat.engagement_danger(snap, self.combat.threats(snap), incoming=False))
        if self.combat and action.emergency and action.verify == "ghast_deflect" and not in_flight:
            flight = self.combat.ghast_flight(snap, shooter=action.target_entity)
            return not (flight and flight.ident == action.projectile and flight.aim)
        if self.combat and action.purpose == "retreat_counter" and not in_flight:
            return (not self.combat.retreating
                    or self.combat.corner_target(snap, self.combat.threats(snap)) != action.target_entity)
        if action.purpose in {"retreat_walk", "retreat_surface"}:
            if environmental_danger(snap, self.probe) or self.probe.incoming_arrow(snap):
                return True
            if action.purpose == "retreat_surface" and (low_oxygen(snap.status, 12)
                    or not self.strategy.retreat_water_lane_clear(snap, action.evidence)):
                return True
            if self.combat and (flight := self.combat.ghast_flight(snap)):
                if ((flight.aim and not self.combat.retreat_reflected)
                        or self.combat.fireball_dodge_direction(snap, flight)):
                    return True
            if self.combat:
                end = stand_position(action.evidence)
                return any(mob.get("name") == "creeper" and -dist <= 3.3
                           and (pos := position(mob.get("pos"))) and math.dist(end, pos) < 3.3
                           for _, dist, _, mob in self.combat.threats(snap))
            return False
        if action.emergency:
            return False
        if self.intentional(action):
            return not self.combat.can_continue(snap, action, in_flight=in_flight)
        swimming = in_flight and action.name == "move_to" and action.args.get("allow_water") is True
        return (self.observer.danger != serial
                or (danger(snap, self.probe, swimming=True) if swimming else danger(snap, self.probe))
                or (action.verify == "surface_move" and low_oxygen(snap.status, 12))
                or ((action.name == "move_to" or action.verify in HELD_MOVEMENT | {"move"}) and action.evidence
                    and unsafe_destination(snap, action.evidence, probe=self.probe)))

    def held_progress(self, action, start, snap, *, origin=None):
        progress = sprint_progress if action.verify == "sprint" else evade_progress
        advance = progress(start, action.evidence, snap.status, origin=origin)
        if advance is not None or not action.retreat_press or snap.status.get("in_water") or snap.status.get("submerged"):
            return advance
        home, here, end = origin or cell(start), stand_cell(snap), action.evidence
        axis = 0 if home[0] != end[0] else 2
        across = 2 - axis
        if home[1] != here[1] or end[1] != home[1] or end[across] != home[across] or abs(here[across] - home[across]) > 1:
            return None
        direction = (end[axis] > home[axis]) - (end[axis] < home[axis])
        advance = (snap.pos[axis] - start[axis]) * direction
        remaining = (end[axis] - here[axis]) * direction
        if not direction or advance < -0.75 or remaining < 0:
            return None
        lane = [(here[0] + (step * direction if axis == 0 else 0), here[1],
                 here[2] + (step * direction if axis == 2 else 0)) for step in range(remaining + 2)]
        if (all(self.probe.escape_floor_hint(snap, point) is True for point in lane[:-1])
                and self.probe.cached_retreat_margin(snap, lane[-1])):
            return advance
        return None

    def can_keep_moving(self, action):
        held = self.held_movement
        snap = self.observer.latest
        if not held or self._interrupted or not self.observer.usable(snap) or snap.scope != held.scope:
            return False
        held_action = held.action
        kind, limit, args = held_action.verify, held_action.evidence, held_action.args
        remaining = held.expires - time.monotonic()
        handoff = RETREAT_HANDOFF_LEAD if action.retreat_press else 0.08
        if (kind != action.verify or remaining < handoff or action.emergency != held_action.emergency
                or action.target_entity != held_action.target_entity):
            return False
        if held_action.route or action.route:
            if not (held_action.route and action.route and limit in map(tuple, action.route["waypoints"])):
                return False
        turn = abs(math.remainder(args["yaw"] - action.args["yaw"], math.tau))
        if turn > 0.12 or args.get("jump") != action.args.get("jump") or args.get("sprint") != action.args.get("sprint"):
            return False
        if action.emergency or self.intentional(action):
            # Ignore snapshots sampled before the current press was sent.
            if snap.at < held.expires - args["ms"] / 1000:
                return limit == action.evidence and remaining >= 0.28
            controls = snap.status.get("held_controls")
            if controls is None:
                return "held_controls" not in snap.status and limit == action.evidence and remaining >= 0.28
            remaining = min(remaining, controls.get("release_in_ms", 0) / 1000 - (self.observer.clock() - snap.at))
            if remaining < handoff or "forward" not in controls.get("keys", ()):
                return False
            home = held.stand or cell(held.origin)
            end = action.evidence
            axis = 0 if home[0] != limit[0] else 2
            direction = (limit[axis] > home[axis]) - (limit[axis] < home[axis])
            extends_line = action.emergency and kind == "sprint" or action.purpose == "combat_movement"
            if limit != end and (not extends_line or args.get("jump")
                                 or home[1] != limit[1] or end[1] != limit[1]
                                 or end[2 - axis] != limit[2 - axis]
                                 or (end[axis] - limit[axis]) * direction < 0):
                return False
            velocity = position(snap.status.get("velocity"))
            return (velocity is None and limit == end
                    or velocity is not None and velocity[axis] * direction > 0.5)
        return remaining >= 0.28

    @staticmethod
    def retreat_press_advance(action, snap, latest):
        progress = sprint_progress if action.verify == "sprint" else evade_progress
        if stand_cell(latest) != tuple(action.evidence):
            return progress(snap.pos, action.evidence, latest.status, origin=stand_cell(snap))
        return None

    def can_start_supply(self, snap):
        latest = self.observer.latest
        if (self.active or self.pending or self.held_movement or self.shield_scope is not None
                or not self.observer.usable(latest) or latest.scope != snap.scope or self._stop_lock.locked()):
            return False
        status = latest.status
        return (status.get("busy") is None and "held_controls" in status
                and status["held_controls"] is None and status.get("blocking") is False
                and "using_item" in status and status["using_item"] is None
                and status.get("on_ground") is True and not status.get("in_water")
                and not status.get("submerged"))

    def can_send(self, action, snap, serial, *, bag=None):
        latest = self.observer.latest
        if (not self.observer.usable(latest) or latest.scope != snap.scope
                or latest.status.get("busy") is not None or self._stop_lock.locked()):
            return False
        if action.food_supply and (not self.can_start_supply(snap)
                                   or (action.verify == "food"
                                       and not self.strategy.can_use_food(action.item, latest.status, bag))):
            return False
        if action.purpose == "retreat_walk":
            within_path = not self.left_planned_movement(action, latest)
        elif action.retreat_press:
            within_path = self.retreat_press_advance(action, snap, latest) is not None
        else:
            within_path = stand_cell(latest) == stand_cell(snap)
        stationary = ((action.name == "dig" and (action.block in LOGS or action.block.endswith("_leaves")
                                                 or stand_cell(snap) in getattr(self.strategy, "passage_rooms", ())))
                      or action.verify in {"mining_passage", "mining_seal"})
        return (within_path
                and not self.left_planned_movement(action, latest)
                and (not stationary or wood_dig_in_reach(latest.pos, action.evidence))
                and not self.threatened(action, latest, serial))

    async def lower_shield(self):
        if self.shield_scope is None:
            return
        if self.shield_scope[0] == self.api.session:
            try:
                await asyncio.wait_for(self.api.act("posture", {}), 1.5)
            except TimeoutError as error:
                raise GameError("shield_release_timeout", unknown=True) from error
        self.shield_scope = None

    async def raise_shield(self, action, snap):
        aim = action.args.get("aim") or {"entity_id": action.target_entity}
        await self.api.act("look", aim)
        if self._interrupted or not self.observer.usable(self.observer.latest) or self.observer.latest.scope != snap.scope:
            return {}
        self.shield_scope = snap.scope
        started = self.observer.clock()
        try:
            response = await self.api.act("posture", {"shield": True})
            if response.get("blocking") is not True:
                return {}
            initial_shield = response.get("offhand") or snap.status.get("offhand") or {}
            initial_wear = initial_shield.get("durability_used", 0)
            blocked = False
            self.observer.wake_status.set()
            while not self._interrupted and self.observer.clock() - started < action.args["ms"] / 1000:
                latest = self.observer.latest
                if not self.observer.usable(latest) or latest.scope != snap.scope:
                    break
                if (self.combat and self.combat.active(latest)
                        and self.combat.engagement_danger(latest, self.combat.threats(latest), incoming=False)):
                    break
                offhand = latest.status.get("offhand") or {}
                if latest.at >= started and initial_shield.get("name") == "shield":
                    if offhand.get("name") != "shield":
                        break
                    if offhand.get("durability_used", 0) > initial_wear:
                        blocked = True
                        if action.purpose != "blaze_volley":
                            break
                await asyncio.sleep(0.03)
            held = min(action.args["ms"], round((self.observer.clock() - started) * 1000))
            return {"blocked_ms": held, "blocked": blocked}
        finally:
            await self.lower_shield()

    async def perform_pillar(self, action, snap):
        base = tuple(action.evidence)
        try:
            await self.api.act("posture", {"jump": True})
            deadline = time.monotonic() + 0.65
            while time.monotonic() < deadline and not self._interrupted:
                latest = self.observer.latest
                if (self.observer.usable(latest) and latest.scope == snap.scope
                        and latest.pos[1] >= base[1] + 1.01):
                    break
                self.observer.wake_status.set()
                await asyncio.sleep(0.02)
            if self._interrupted:
                return {}
            return await self.api.act("place", {"item": action.item, "pos": list(base)})
        finally:
            try:
                await self.api.act("posture", {})
            except GameError:
                pass

    async def precheck_walk(self, action, snap, origin):
        terrain = Terrain(self.probe, snap, renewed=action.purpose in MINE_RETURN_STEPS)
        for landing in map(tuple, action.route["waypoints"]):
            if action.purpose == "retreat_walk":
                unsafe = not self.probe.inside(snap, landing, 1) or approaching_hostile(
                    snap, stand_position(landing), probe=self.probe)
            else:
                unsafe = unsafe_destination(snap, landing, probe=self.probe)
            if unsafe or not await terrain.dry_step(origin, landing):
                return False
            origin = landing
        return origin == tuple(action.evidence)

    async def precheck(self, action, snap):
        point = tuple(action.evidence)
        if point and not self.probe.inside(snap, point):
            return False
        replacing_floor = action.purpose == MINE_FLOOR_REPLACEMENT
        repairing_exit = action.name == "place" and action.purpose == MINE_EXIT_FLOOR_REPAIR
        if not (replacing_floor or repairing_exit) and action.name in {"dig", "place"} and return_cell_protected(
                self.strategy, point):
            return False
        if (point and not action.emergency
                and (action.name == "move_to" or action.verify in HELD_MOVEMENT | {"move"})
                and snap.scope[2] == "overworld"
                and not self.intentional(action)
                and any(exposed is True for _, _, exposed in self.probe.archer_lanes(snap, stand_position(point)))):
            return False
        home = stand_cell(snap)
        passage = getattr(self.strategy, "mining_passage", None)
        if passage and passage.origin != home:
            passage = None
        in_passage = bool(passage) or home in self.strategy.passage_rooms
        if (in_passage and action.name == "control" and action.verify in HELD_MOVEMENT | {"move"}
                and not (action.emergency or self.intentional(action))):
            return False
        if action.route and tuple(action.route["origin"]) != home:
            return False
        if self.achievement_route and (action.verify.startswith("route_") or action.purpose.startswith("route_")):
            route_check = await self.achievement_route.precheck(action, snap)
            if route_check is not None:
                return route_check
        if action.name == "move_to" and action.verify == "surface_move":
            return await self.strategy.surface_precheck(snap, action, renewed=True)
        if action.purpose == MINE_EXIT_DIRECT:
            if (point != self.strategy.mine_exit.entrance or not self.probe.inside(snap, point, 1)
                    or unsafe_destination(snap, point, probe=self.probe)):
                return False
            site = await self.probe.floor_check(snap, point, renewed=True)
            return site.safe or not any(site.cells)
        if action.name == "move_to":
            reconnect = (action.purpose in MINE_RETURN_STEPS and action.route and action.route["kind"] == "walk"
                         and tuple(map(tuple, action.route["waypoints"])) == (point,)
                         and self.strategy.mine_exit.unrecorded_step(home, point))
            if reconnect:
                return (await self.precheck_walk(action, snap, home)
                        and await Terrain(self.probe, snap, renewed=True).dry_step(point, home))
            climbing = (action.purpose == "climb_step" and action.route and action.route["kind"] == "walk"
                        and tuple(map(tuple, action.route["waypoints"])) == (point,))
            if passage and point == passage.landing:
                if not await self.strategy.passage_precheck(snap, action.name, point):
                    return False
            elif (in_passage and not action.emergency and point != home
                  and point not in self.strategy.passage_links.get(home, ())
                  and (action.verify == "gain" or action.purpose == "passage_entry")):
                if not await self.strategy.passage_entry_allowed(snap, home, point, renewed=True):
                    return False
            elif (in_passage and not action.emergency
                  and not self.strategy.passage_walk_allowed(home, point, building=bool(passage), climbing=climbing)):
                return False
            if action.route and action.route["kind"] != "pathfinder":
                return await self.precheck_walk(action, snap, home)
            if action.route and action.route.get("waypoints") and not await self.precheck_walk(action, snap, home):
                return False
            if (in_passage and not action.emergency and point not in self.strategy.passage_links.get(home, ())
                    and point != home and (not passage or point != passage.landing)):
                if not await Terrain(self.probe, snap).dry_step(home, point):
                    return False
            if action.args.get("require_full_path"):
                return (bool(point) and not unsafe_destination(snap, point, probe=self.probe)
                        and await Terrain(self.probe, snap, renewed=True).dry_step(point, point))
            renewed = ((action.route and action.route["kind"] == "pathfinder")
                       or (action.verify == "gain" and point == home))
            return (bool(point) and (action.emergency or not unsafe_destination(snap, point, probe=self.probe))
                    and (await self.probe.floor_check(snap, point, renewed=renewed)).safe)
        if action.name == "control" and action.verify == "surface_air":
            return (bool(snap.status.get("in_water") or snap.status.get("submerged"))
                    and (action.emergency or self.strategy.surface_crossing is not None))
        if action.name == "control" and action.verify == "sprint":
            return (bool(point) and (not action.route or await self.precheck_walk(action, snap, home))
                    and await self.probe.sprint_args(snap, point) == action.args)
        if action.name == "control" and action.verify == "evade":
            return bool(point and await self.probe.evade_args(
                snap, point, running=action.purpose == "combat_movement") == action.args)
        if action.name == "control" and action.verify == "burst":
            return bool(point and self.probe.burst_args(snap, point) == action.args)
        if action.name == "control" and action.verify == "move":
            if point and stand_cell(snap)[1] - point[1] == 4:
                return (not unsafe_destination(snap, point, probe=self.probe)
                        and point == await self.probe.canopy_descent(snap, max_drop=4))
            return (bool(point) and (await self.probe.floor_check(snap, point)).safe
                    and await self.probe.step_up_clearance(snap, point))
        if action.name == "place":
            if repairing_exit:
                return await self.strategy.mine_floor_site(snap, point, action.item, returning=True, renewed=True)
            if replacing_floor:
                repair = self.strategy.mine_exit.floor_repair
                return bool(repair and repair[0] == point and await self.strategy.mine_floor_site(
                    snap, point, action.item, renewed=True))
            if action.verify == "pillar":
                x, y, z = point
                floor, feet, head = await asyncio.gather(
                    self.probe.block(snap, (x, y - 1, z), renewed=True),
                    self.probe.block(snap, point, renewed=True),
                    self.probe.block(snap, (x, y + 1, z), renewed=True),
                )
                return snap.status.get("on_ground") is True and pillar_site_safe(floor, feet, head)
            if action.verify == "scaffold":
                return (bool(point) and eye_distance(snap, point) <= 4.1
                        and await self.probe.place_check(snap, point, renewed=True, any_support=True))
            if action.verify == "mining_passage":
                return (bool(point) and eye_distance(snap, point) <= 4.1
                        and wood_dig_in_reach(snap.pos, point)
                        and await self.strategy.passage_precheck(snap, action.name, point))
            if action.verify == "mining_seal":
                return bool(point) and await self.strategy.mining_seal_allowed(snap, point, renewed=True)
            if action.item in WORKSTATIONS:
                return (bool(point) and eye_distance(snap, point) <= 4.1
                        and await self.strategy.workstation_site_allowed(snap, point, renewed=True))
            return (bool(point) and eye_distance(snap, point) <= 4.1
                    and await self.probe.place_check(snap, point, renewed=True))
        if action.name == "dig":
            route_structure = (self.achievement_route and action.block == "obsidian"
                               and action.purpose == "route_dismantle"
                               and list(point) in (self.achievement_route.state.get("salvage") or ()))
            if route_structure and point in self.strategy.passage_shell:
                return False
            mineral = action.block in MINE_ORES and not route_structure
            if point == (home[0], home[1] - 1, home[2]) or not snap.status.get("on_ground"):
                return False
            if not point or eye_distance(snap, point) > 4.1:
                return False
            if not action.emergency:
                await self.probe.refresh_mining_shelter(snap)
                if not await self.probe.preserves_mining_shelter(snap, point):
                    return False
            if replacing_floor:
                return (self.strategy.mine_exit.floor_repair is None
                        and action.verify in BLOCK_BREAKS
                        and await self.strategy.mine_floor_site(snap, point, BRIDGE_BLOCKS[0],
                                                                ore=action.block, renewed=True))
            if action.block in LOGS and not log_in_reach(snap.pos, point):
                return False
            if action.block.endswith("_leaves") and not wood_dig_in_reach(snap.pos, point):
                return False
            if action.purpose in {"passage_clearance", PASSAGE_SHELL_CLEARANCE}:
                if not await self.strategy.passage_precheck(snap, action.name, point):
                    return False
            elif not route_structure and (
                in_passage or point in self.strategy.passage_shell
                or action.purpose in PASSAGE_RECESS_CUTS
                or (mineral and self.strategy.enclosed_mining)
            ):
                if not await self.strategy.passage_cut_allowed(
                        snap, point, action.block, step=passage, renewed=True, purpose=action.purpose):
                    return False
            if (math.dist(snap.pos, point) > MINERAL_DIG_FOOT_RANGE
                    and (mineral or (action.verify in BLOCK_BREAKS and action.item in PLANKS))):
                return False
            block = await self.probe.block(
                snap, point, renewed=route_structure or action.purpose in PASSAGE_RECESS_CUTS
            )
            if (block.get("name") != action.block or block.get("diggable") is False
                    or (action.block.endswith("_leaves") and wet_block(block))):
                return False
            if action.block in WORKSTATIONS:
                return await self.strategy.work_block_reachable(snap, point, renewed=True)
            if (mineral
                    or (action.verify in BLOCK_BREAKS and action.item in PLANKS)
                    or (self.probe.cube_batch and action.item == "@stone")):
                return await self.strategy.safe_ore_face(snap, point)
            above = await self.probe.block(snap, (point[0], point[1] + 1, point[2]))
            return bool(above) and above.get("name") not in HAZARDS | WATER | {"sand", "red_sand", "gravel"}
        if action.name.startswith("window/"):
            block = await self.probe.block(snap, point, renewed=True)
            return block.get("name") == "furnace" and await self.strategy.work_block_reachable(snap, point, renewed=True)
        if action.name == "craft" and point:
            return await self.strategy.work_block_reachable(snap, point, renewed=True)
        return True

    async def perform(self, action, snap, inventory, deadline, *, expected_danger=None):
        serial = self.observer.danger if expected_danger is None else expected_danger
        if action.food_supply:
            deadline = math.inf
        result = await self._perform(action, snap, inventory, deadline, expected_danger=serial)
        if action.verify == "route_sleep" and result == "success" and self.achievement_route:
            latest = self.observer.latest
            if (self.observer.usable(latest) and latest.scope == snap.scope
                    and (wake := await self.achievement_route.wake(latest))):
                await self._perform(wake, latest, inventory, deadline, expected_danger=serial)
        if action.food_supply and action.verify == "food" and result in {"success", "failed"}:
            await self.restore_food_hand(action, snap, inventory, result, deadline, serial)
        return result

    async def restore_food_hand(self, action, snap, inventory, result, deadline, serial):
        original = (inventory.get("held") or {}).get("name")
        latest = self.observer.latest
        if (not original or original == action.item or not self.can_start_supply(snap)
                or self.observer.danger != serial):
            return
        held = (latest.status.get("held") or {}).get("name")
        last_food = result == "success" and stock(count_items(inventory), action.item) == 1
        if held != action.item and not (last_food and "held" in latest.status and held is None):
            return
        try:
            current = await self.observer.inventory(latest)
        except GameError:
            return
        if ((current.get("held") or {}).get("name") != held
                or sum(item.get("name") == original for item in current.get("items") or ()) != 1
                or self.probe.deferred("equip", original)):
            return
        restore = Action("equip", {"item": original, "slot": "hand"}, "恢复进食前主手物品",
                         "held", original, food_supply=True)
        await self._perform(restore, latest, current, deadline, expected_danger=serial)

    async def _perform(self, action, snap, inventory, deadline, *, expected_danger):
        self.retreat_sample = None
        self.retreat_origin = None
        fast_press = action.verify in HELD_MOVEMENT and (action.emergency or action.purpose == "combat_movement")
        serial = expected_danger
        independent_defense = action.emergency
        if action.purpose == INVENTORY_CLEANUP:
            self.observer.invalidate_inventory()
            inventory = await self.observer.inventory(snap)
        bag = count_items(inventory)
        if (action.purpose == INVENTORY_CLEANUP
                and inventory_cleanup_amounts(inventory, bag).get(action.item, 0) < action.amount):
            return "skipped"
        if (self.active or (self.pending and not independent_defense)
                or not self.can_send(action, snap, serial, bag=bag)):
            return "skipped"
        if self.held_movement and action.name != "control" and not await self.interrupt():
            return "skipped"
        before = {
            "count": stock(bag, action.item),
            "food": (self.observer.latest if action.verify == "food" else snap).status.get("food"),
            "pos": snap.pos, "stand": stand_cell(snap), "submerged": snap.status.get("submerged"),
            "oxygen": snap.status.get("oxygen", 20),
            "server": snap.scope[1], "dimension": snap.scope[2], "death": snap.scope[3],
        }
        floor_cut = action.name == "dig" and action.purpose == MINE_FLOOR_REPLACEMENT
        repair_budget = action_wait_seconds("dig", {}) + action_wait_seconds("place", {})
        if ((floor_cut and (not stock(bag, "@bridge_blocks") or deadline - time.monotonic() < repair_budget))
                or not await self.precheck(action, snap)):
            if action.verify == "sprint" and not fast_press:
                self.probe.defer("sprint", (), 1)
            if action.route:
                await self.reject_route(action, "动作前复核发现站位或方块变化", 1 if action.emergency else 5)
            else:
                surface = action.verify == "surface_move"
                self.probe.defer("surface_move" if surface else action.name, action_key(action),
                                 1 if action.emergency or surface else 25)
            await self.journal.event("前置检查未通过", 动作=action.name, 说明=action.summary, 坐标=action.evidence)
            return "blocked"
        mine_exit = getattr(self.strategy, "mine_exit", None)
        entrance = await mine_exit.entrance_for(self.probe, snap, action) if mine_exit else None
        mine_walk = mine_exit.tracked_steps(stand_cell(snap), action) if mine_exit else ()
        if mine_walk or action.purpose in MINE_RETURN_STEPS:
            # A nearby goal can report arrival while the bot is still in the previous cell.
            action = replace(action, args={**action.args, "range": 0})
        if action.retreat_press:
            if not self.can_send(action, snap, serial):
                return "skipped"
            latest = self.observer.latest
            advance = self.retreat_press_advance(action, snap, latest)
            controls = latest.status.get("held_controls") or {}
            if advance > 0.02 or "forward" in controls.get("keys", ()):
                speed = 5.6 if action.args.get("sprint") else 4.8
                used_ms = math.ceil((max(0, advance) + RETREAT_HANDOFF_MARGIN) * 1000 / speed)
                remaining = action.args["ms"] - used_ms
                if remaining < 50:
                    return "skipped"
                action = replace(action, args={**action.args, "ms": remaining})
            snap = latest
            before["pos"] = snap.pos
            before["stand"] = stand_cell(snap)
        entry = {"action": action.serialize(), "before": before}
        if self.strategy.mining_supply is not None:
            entry["mining_supply"] = asdict(self.strategy.mining_supply)
        if entrance:
            entry["mine_exit_entrance"] = entrance
        ident = await self.journal.start_action(entry)
        if (deadline <= time.monotonic() or self.active or (self.pending and not independent_defense)
                or not self.can_send(action, snap, serial, bag=bag)
                or (action.retreat_press
                    and self.retreat_press_advance(action, snap, self.observer.latest) > RETREAT_HANDOFF_MARGIN)):
            await self.journal.finish_action(ident, {"状态": "派发前取消"})
            return "skipped"
        if action.retreat_press:
            self.retreat_origin = snap
        self.pending[ident] = entry
        self.active = action, snap.scope, serial
        self._interrupted = False
        self._off_route = False
        response = None
        error = None
        start = time.monotonic()
        if action.verify not in HELD_MOVEMENT:
            self.held_movement = None
        try:
            self.journal.trace("动作执行", 编号=ident, 动作=entry["action"])
            try:
                if self.shield_scope is not None:
                    await self.lower_shield()
                if self.achievement_route:
                    await self.achievement_route.before_dispatch(action, snap)
                if action.verify == "pillar":
                    request = self.perform_pillar(action, snap)
                else:
                    request = (self.raise_shield(action, snap) if action.verify == "shield"
                               else self.api.act(action.name, action.args))
                wait = action_wait_seconds(action.name, action.args)
                response = await asyncio.wait_for(request, min(wait, max(0.01, deadline - time.monotonic())))
            except TimeoutError:
                error = GameError("action_timeout", unknown=True)
            except GameError as exc:
                error = exc
                if self.achievement_route and action.verify == "route_enchant" and exc.code == "option_unavailable":
                    await self.achievement_route.note_enchant_requirement(action, snap, exc)
            observed_after = self.observer.clock()
            if self.achievement_route and response:
                self.achievement_route.note_receipt(action, response, snap)
                await self.achievement_route.save()
            if action.name == "move_to":
                receipt = error.details if error else response
                diagnostics = {key: receipt[key] for key in ("dist", "dist_left", "target_solid", "target_unloaded")
                               if key in receipt}
                if diagnostics:
                    self.journal.trace("移动回执", 编号=ident, **diagnostics)
            if action.verify in BLOCK_BREAKS and action.item in LOGS and response and "dig_ms" in response:
                self.journal.trace("采木回执", 编号=ident, 工具=response.get("tool"), 挖掘毫秒=response["dig_ms"])
            if action.name == "attack" and action.verify != "target_attack" and response is not None:
                await self.journal.event("攻击回执", 编号=ident, 实体=action.target_entity,
                                         挥击次数=response.get("hits", 0), 已击杀=response.get("killed") is True,
                                         停止原因=response.get("stop_reason"), 挥击记录=response.get("hit_log", []))
            if action.verify == "target_attack" and self.combat is not None and response:
                self.combat.attack_receipt(action, snap, response)
                await self.journal.event("指定攻击回执", 编号=ident, 目标=action.target_entity,
                                         挥击=response.get("hit_log"), 击杀=response.get("killed"),
                                         停止原因=response.get("stop_reason"))
            if action.verify == "ghast_deflect" and self.combat is not None and response is not None:
                matched = self.combat.reflection_receipt(action, snap, response)
                await self.journal.event("恶魂火球挥击回执", 编号=ident, 恶魂=action.target_entity,
                                         火球=action.projectile, 匹配=matched, 挥击=response.get("hits", []))
                response = {**response, "matched_projectile": matched}
            if action.verify == "shield" and response:
                if self.combat and self.combat.active(snap):
                    self.combat.guard_ready = True
                await self.journal.event("举盾回执", 编号=ident, 目标=action.target_entity,
                                         持续毫秒=response["blocked_ms"], 确认格挡=response["blocked"])
            if action.verify in HELD_MOVEMENT and response and not self._interrupted:
                if not self.held_movement:
                    self.observer.wake_status.set()
                release_ms = response.get("release_in_ms", action.args["ms"])
                expires = time.monotonic() + min(release_ms, action.args["ms"]) / 1000
                self.held_movement = HeldMovement(action, snap.scope, before["pos"], expires, serial, before["stand"])
                if fast_press:
                    # Sample during the press so verification doesn't create an idle gap.
                    observed_after += min(0.18, max(0.08, action.args["ms"] * 0.00055))
            if not fast_press:
                self.observer.invalidate_inventory()
            if action.name in {"dig", "place"}:
                self.probe.invalidate(tuple(action.evidence))
            if action.name == "interact" and action.purpose == "route_block":
                # Water can transform neighboring blocks and ignition fills the frame.
                if action.args.get("item") in {"bucket", "water_bucket", "lava_bucket", "flint_and_steel", "ender_eye"}:
                    self.probe.invalidate()
                else:
                    self.probe.invalidate(tuple(action.evidence))
            if action.name == "window/act" and action.evidence:
                point = tuple(action.evidence)
                view = (response or {}).get("window")
                if not remember_view(self.strategy.furnaces, point, view):
                    self.strategy.furnaces.pop(point, None)
            if action.verify == "target_attack" and (
                    (error and error.code == "interrupted" and not error.unknown)
                    or (response is not None and (response.get("interrupted_by") or self._interrupted))):
                await self.finish(ident, action, "已中断")
                return "interrupted"
            if action.purpose == "retreat_walk" and (response is not None or (error and not error.unknown)):
                if self._off_route or self._interrupted or error or response.get("interrupted_by"):
                    self.retreat_sample = self.observer.latest
                    reason = "偏离已核对路线" if self._off_route else error.code if error else "需要紧急避险"
                    await self.finish(ident, action, "已中断" if self._interrupted else "未完成", reason=reason)
                    return "interrupted" if self._interrupted else "failed"
            if self._off_route:
                entry["off_route"] = True
                return "pending"
            if error:
                if (action.verify == "route_fish" and error.code == "timeout"
                        and type(error.details.get("in_water")) is bool):
                    reason = "钓鱼等待超时" if error.details["in_water"] else "浮标未落水"
                    await self.finish(ident, action, "未完成", reason=reason)
                    return "failed"
                move_failure = action.name == "move_to" and error.code in {"path_not_found", "stalled", "timeout"}
                unloaded = move_failure and error.details.get("target_unloaded") is True
                target_unavailable = unloaded or (move_failure and error.details.get("target_solid") is True)
                direct_timeout = (action.purpose == MINE_EXIT_DIRECT and error.code in {"timeout", "action_timeout"}
                                  and error.details.get("target_solid") is not True)
                if direct_timeout:
                    entry["direct_return_timeout"] = True
                if (direct_timeout or error.unknown or error.code in UNCERTAIN_ERRORS
                        or (error.code == "timeout" and not target_unavailable) or error.details.get("done")):
                    await self.journal.event("待核对动作", id=ident, **error.log_fields())
                    return "pending"
                if target_unavailable:
                    self.probe.invalidate(action.evidence)
                await self.finish(ident, action, "未完成", reason=error.code, retry_after=1 if unloaded else None)
                return "blocked" if action.purpose == MINE_EXIT_DIRECT else "failed"
            if response.get("interrupted_by") or self._interrupted:
                self.journal.trace("待核对动作", 编号=ident, 原因="动作中断")
                return "pending"
            attempts = 1 if (fast_press or action.purpose == "retreat_walk"
                             or action.verify in {"combat", "ghast_deflect", "projectile_hit"}) else 2
            if action.name == "move_to" and (mine_walk or action.purpose in MINE_RETURN_STEPS):
                attempts = 4
            for attempt in range(attempts):
                if time.monotonic() >= deadline:
                    return "pending"
                verdict = await self.verify(action, before, response, snap, observed_after)
                if self._off_route:
                    entry["off_route"] = True
                    return "pending"
                if verdict is True:
                    await self.finish(ident, action, "已确认", elapsed=time.monotonic() - start)
                    return "success"
                if verdict is None:
                    self.journal.trace("待核对动作", 编号=ident, 原因="暂缺核对证据")
                    return "pending"
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.05 if action.verify in HELD_MOVEMENT else 0.15)
                    observed_after = self.observer.clock()
                    self.observer.invalidate_inventory()
            if mine_walk and self.observer.usable(self.observer.latest):
                latest = self.observer.latest
                if latest.scope == snap.scope and not (latest.status.get("in_water") or latest.status.get("submerged")):
                    point = stand_cell(latest)
                    receipt_pos = position(response.get("pos"))
                    in_landing_column = (point[::2] == mine_walk[-1][::2]
                                         or (receipt_pos and cell(receipt_pos)[::2] == mine_walk[-1][::2]))
                    if ((point in mine_walk and not latest.status.get("on_ground"))
                            or (action.verify == "move" and in_landing_column)):
                        # Reconcile a step that has reached the landing column but has not settled yet.
                        return "pending"
            reason = "未确认在目标格落地" if action.verify in {"move", "surface_move"} else None
            retry_after = None
            if action.name == "move_to" and action.verify == "gain":
                reason = "掉落物未入包"
            if action.name == "attack":
                reason = response.get("stop_reason")
                if action.verify == "combat" and reason in {"max_hits", "out_of_reach"}:
                    retry_after = 1
            latest = self.observer.latest
            if (action.name == "move_to" and action.verify != "surface_move"
                    and not action.emergency and latest and latest.scope == snap.scope
                    and latest.pos and stand_cell(latest) == before["stand"]
                    and action.evidence != before["stand"]
                    and math.dist(latest.pos, before["pos"]) < 0.12):
                self.probe.record_stalled_move(before["stand"], action.evidence)
            await self.finish(ident, action, "未确认效果", reason=reason, retry_after=retry_after)
            return "failed"
        finally:
            self.active = None

    async def verify(self, action, before, receipt, snap, observed_after=None):
        if self.achievement_route and action.verify.startswith("route_"):
            return await self.achievement_route.verify(action, before, receipt, snap, self.observer, observed_after)
        if not same_world(before, snap.scope):
            return False
        kind = action.verify
        try:
            if action.route and action.name == "move_to" and kind == "gain":
                status = await self.observer.status_after(snap.scope, observed_after or self.observer.clock())
                if not status:
                    return None
                if (status_cell(status) != tuple(action.evidence) or status.get("on_ground") is not True
                        or status.get("in_water") or status.get("submerged")):
                    return False
            if kind == "window":
                return remember_view(self.strategy.furnaces, tuple(action.evidence), receipt)
            if kind in BLOCK_BREAKS | {"dig"}:
                if kind == "dig" and action.item:
                    inventory = await self.observer.inventory(snap)
                    if stock(count_items(inventory), action.item) - before["count"] < action.amount:
                        return False
                block = await self.probe.block(snap, tuple(action.evidence), renewed=True)
                name = block.get("name")
                return bool(name in AIR or (action.block and name != action.block)) if name else None
            if kind in {"gain", "spend", "held", "armor", "offhand"}:
                inventory = await self.observer.inventory(snap)
                after = stock(count_items(inventory), action.item)
                if kind == "held":
                    return (inventory.get("held") or {}).get("name") == action.item
                if kind == "offhand":
                    return (inventory.get("offhand") or {}).get("name") == action.item
                if kind == "armor":
                    slot = {"torso": "chest"}.get(action.args.get("slot"), action.args.get("slot", "feet"))
                    return ((inventory.get("armor") or {}).get(slot) or {}).get("name") == action.item
                if kind == "spend":
                    return before["count"] - after >= action.amount
                return after - before["count"] >= action.amount
            if kind in {"place", "pillar", "scaffold", "mining_passage", "mining_seal"}:
                block = await self.probe.block(snap, tuple(action.evidence), renewed=True)
                if block.get("name") == action.item and action.purpose in {MINE_FLOOR_REPLACEMENT, MINE_EXIT_FLOOR_REPAIR}:
                    terrain = Terrain(self.probe, snap, renewed=True)
                    return await self.strategy.mine_exit.floor_walkable(
                        terrain, tuple(action.evidence), recorded_stand(before))
                return block.get("name") == action.item if block else None
            if kind == "combat":
                return receipt.get("killed") is True
            if kind == "target_attack":
                return bool(receipt.get("hits")) or receipt.get("killed") is True
            if kind == "projectile_hit":
                return any(hit.get("entity_id") == action.target_entity and not hit.get("occluded")
                           for hit in receipt.get("hit_log", ()))
            if kind == "ghast_deflect":
                return receipt.get("matched_projectile") is True
            if kind == "ghast_aim":
                if target := self.combat.targets(snap).get(action.target_entity):
                    self.combat.ghast_aim = snap.pos, target
                    return True
                return False
            if kind == "shield":
                return receipt.get("blocked_ms", 0) > 0
            if kind in {"move", "food", "control", "surface_move", "surface_air"} | HELD_MOVEMENT:
                if observed_after is None:
                    observed_after = self.observer.clock()
                status = await self.observer.status_after(snap.scope, observed_after)
                if not status:
                    return None
                if action.emergency and kind in HELD_MOVEMENT | {"move", "surface_move"}:
                    latest = self.observer.latest
                    if latest and latest.scope == snap.scope and latest.status is status:
                        self.retreat_sample = latest
                if kind in HELD_MOVEMENT:
                    progress = sprint_progress if kind == "sprint" else evade_progress
                    advance = progress(before["pos"], action.evidence, status, origin=recorded_stand(before))
                    if advance is not None and advance >= (0.45 if kind == "sprint" else 0.22):
                        held = snap.status.get("held_controls") or {}
                        event = {"sprint": "疾跑进度", "evade": "转向进度", "burst": "危急短冲进度"}[kind]
                        self.journal.trace(event,
                                           位移=round(advance, 2), 坐标=status.get("pos"),
                                           续接="forward" in held.get("keys", ()))
                        return True
                    return False
                if kind == "surface_air":
                    pos = position(status.get("pos"))
                    rising = bool(pos and before["pos"] and pos[1] - before["pos"][1] >= 0.15)
                    oxygen, initial_oxygen = status.get("oxygen"), before.get("oxygen")
                    recovered = (isinstance(oxygen, (int, float)) and isinstance(initial_oxygen, (int, float))
                                 and oxygen > initial_oxygen)
                    return (rising or recovered
                            or (before["submerged"] and status.get("submerged") is False)
                            or (not status.get("in_water") and not status.get("submerged")))
                if kind == "surface_move":
                    return on_dry_shore(status, tuple(action.evidence))
                if kind == "move":
                    passage = getattr(self.strategy, "mining_passage", None)
                    through_passage = action.route or (passage and tuple(action.evidence) == passage.landing)
                    landings = (tuple(action.evidence),)
                    if action.purpose == "retreat_walk" and action.args.get("range") == 1:
                        landings = tuple(map(tuple, action.route["waypoints"][-2:]))
                    return (status.get("on_ground") is True and status_cell(status) in landings
                            and (not through_passage or not (status.get("in_water") or status.get("submerged"))))
                if kind == "food":
                    if type(before["food"]) is int and status.get("food", 0) > before["food"]:
                        return True
                    if action.food_supply and not receipt:
                        inventory = await self.observer.inventory(snap)
                        return stock(count_items(inventory), action.item) < before["count"]
                    return False
                pos = position(status.get("pos"))
                return (before["submerged"] and status.get("submerged") is False
                        or bool(pos and before["pos"] and math.dist(pos, before["pos"]) > 0.15))
        except GameError:
            return None
        # A retired verifier cannot confirm a pending journal entry.
        return False

    async def finish(self, ident, action, status, *, reason=None, elapsed=None, retry_after=None):
        outcome = {"状态": status, "原因": reason, "耗时": elapsed}
        entry = self.pending.get(ident)
        before = entry["before"] if entry else {}
        origin = recorded_stand(before)
        mine_exit = getattr(self.strategy, "mine_exit", None)
        if status == "已确认" and mine_exit and origin and mine_exit.tracked_steps(origin, action):
            latest = self.observer.latest
            if (self.observer.usable(latest) and same_world(entry["before"], latest.scope)
                    and latest.status.get("on_ground") and not latest.status.get("in_water")
                    and not latest.status.get("submerged") and stand_cell(latest) == tuple(action.evidence)):
                outcome["mine_walk"] = True
        if (status != "已确认" and entry and self.strategy and action.purpose != MINE_EXIT_DIRECT
                and action.name == "move_to" and reason in {"path_not_found", "stalled", "timeout"}):
            self.strategy.note_navigation_failure(action, origin, reason)
        if status == "已确认" and entry and action.verify in BLOCK_BREAKS:
            self.strategy.record_mined_drop(action, entry["before"]["count"])
            if action.block in MINE_ORES and self.strategy.vein_item:
                outcome["矿脉"] = {"item": self.strategy.vein_item, "points": sorted(self.strategy.vein_frontier)}
                if self.strategy.pending_veins:
                    outcome["矿脉"]["pending"] = {
                        item: sorted(points) for item, points in self.strategy.pending_veins.items()
                    }
        await self.journal.finish_action(ident, outcome)
        if action.purpose == MINE_EXIT_DIRECT and mine_exit and entry:
            latest = self.observer.latest
            if tuple(action.evidence) == mine_exit.entrance and latest and same_world(entry["before"], latest.scope):
                if status == "已确认":
                    mine_exit.reset_direct_return()
                else:
                    stopped = stand_cell(latest) if reason == "timeout" and self.observer.usable(latest) else None
                    mine_exit.finish_direct_return(origin, stopped)
        if status == "已确认" and self.achievement_route:
            await self.achievement_route.note_confirmed(action)
        if outcome.get("mine_walk"):
            mine_exit.record(action, origin, entry.get("mine_exit_entrance"))
        if status == "已确认":
            self.confirmed_actions += 1
            self.strategy.record_station_action(action, before.get("count", 0), origin)
            self.strategy.record_passage_action(action, origin)
            self.strategy.record_craft(action)
            if action.purpose == INVENTORY_CLEANUP:
                self.strategy.record_inventory_cleanup(action)
            if action.name == "move_to" and action.verify == "gain":
                self.probe.invalidate_drops()
            if action.name in {"dig", "place"}:
                self.probe.clear_stalled_moves()
        if status == "已确认" and action.name == "dig" and (ore := MINE_ORES.get(action.block)):
            if action.item == ore[0]:
                self.confirmed_ore_breaks.add(action.item)
        self.pending.pop(ident, None)
        self.recovery_started.pop(ident, None)
        if (action.name == "move_to" and action.verify == "gain" and status in {"未确认效果", "中断后未确认效果"}
                and not (entry and entry.get("off_route"))):
            drop = tuple(action.route["target"]) if action.route else action.evidence
            key = action.drop_entity if action.drop_entity is not None else (action.item, drop)
            self.probe.defer("pickup", key, 12)
            self.probe.invalidate_drops()
            return
        if (status != "已确认" and action.purpose != MINE_EXIT_DIRECT
                and action.verify not in {"target_attack", "ghast_deflect"}
                and not (action.emergency and action.verify in HELD_MOVEMENT and status == "未确认效果")):
            if action.verify == "sprint" and not action.emergency:
                self.probe.defer("sprint", (), 1)
            if action.verify == "surface_move" and reason == "path_not_found":
                cooldown = 30
            elif action.emergency or action.verify in {"surface_move", "surface_air"}:
                cooldown = 1
            elif action.purpose == "stair_clearance":
                # Recheck temporary stair obstructions promptly.
                cooldown = 3
            else:
                cooldown = 30
            if retry_after is not None:
                cooldown = retry_after
            if action.route:
                await self.reject_route(action, reason or status, cooldown)
            else:
                self.probe.defer("surface_move" if action.verify == "surface_move" else action.name,
                                 action_key(action), cooldown)

    async def reconcile(self, snap):
        for ident, entry in list(self.pending.items()):
            action = recorded_action(entry)
            if not same_world(entry["before"], snap.scope):
                await self.finish(ident, action, "世界变化后重新规划")
                continue
            if action.food_supply:
                if (snap.status.get("busy") is not None or snap.status.get("held_controls")
                        or snap.status.get("using_item") is not None):
                    return
                self.recovery_started.setdefault(ident, time.monotonic())
            elif snap.status.get("busy") is not None:
                await self.interrupt()
                return
            elif ident not in self.recovery_started:
                if not await self.interrupt():
                    return
                self.recovery_started[ident] = time.monotonic()
            if entry.get("off_route"):
                await self.finish(ident, action, "中断后未确认效果", reason="偏离已核对路线")
                continue
            self.observer.invalidate_inventory()
            started = self.recovery_started[ident]
            remaining = max(0.0, started + PENDING_RECHECK_TIMEOUT - time.monotonic())
            recheck = asyncio.timeout(remaining)
            try:
                async with recheck:
                    verdict = await self.verify(action, entry["before"], {}, snap)
            except TimeoutError:
                verdict = None
            if verdict is True:
                await self.finish(ident, action, "已确认")
                continue
            delay = 1.2 if verdict is False else PENDING_RECHECK_TIMEOUT
            if not recheck.expired() and time.monotonic() - started < delay:
                continue
            reason = "重新规划" if verdict is False else "核对超时"
            if entry.get("direct_return_timeout"):
                reason = "timeout"
            await self.finish(ident, action, "中断后未确认效果", reason=reason)
