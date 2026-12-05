import asyncio
import math
import time
from dataclasses import dataclass, replace

from .actions import Action
from .inventory import count_items
from .probe import CARDINAL, EVADE_MAX_STEPS, SHOT_CLEAR_BLOCKS, ray_cells
from .safety import (
    ARCHER_RANGE,
    ATTACK_ONLY,
    AVOID_ON_SIGHT,
    INCOMING_ARROW,
    PURSUIT_TRACKING_RADIUS,
    counted_threats,
    environmental_danger,
    hostile_entities,
    pursuit_reach,
)
from .strategy import DEFENSE_WEAPONS, action_key, retreat_edge, shield_action
from .world import ARCHERS, position, stand_cell, stand_position

MOB_TARGETS = ("zombie", "spider", "skeleton", "blaze", "wither_skeleton", "ghast", "enderman")
RETREAT_MOVEMENT = {"sprint", "evade", "burst", "move", "surface_move"}
ATTACK_REACH = 3.2
ATTACK_WINDOW_MS = 3200
KILL_SEARCH_RADIUS = 64
ENTITY_SCAN_LIMIT = 40
KILL_CHECK_SECONDS = 2
MIN_FIGHT_HEALTH = 12
MAX_FIGHT_THREATS = 2
SHORT_GUARD_MS = 450
MELEE_SPACING = {"zombie": 2.6, "spider": 2.8, "wither_skeleton": 2.8, "enderman": 2.9}
ZOMBIE_MELEE = {"drowned", "phantom", "witch"}
BOW_DODGE_LEAD = 0.55
BOW_SHIELD_LEAD = 0.58
BLAZE_WINDUP = 3.0
BLAZE_SHOT_GAP = 0.30
BLAZE_SHIELD_LEAD = 0.70


def melee_spacing(kind):
    if kind in ZOMBIE_MELEE:
        kind = "zombie"
    return 0 if kind in ARCHERS or kind in {"blaze", "ghast"} else MELEE_SPACING.get(kind, 2.6)


@dataclass(frozen=True)
class BowShot:
    shooter: int
    source: str
    anchor: float
    release_at: float
    seconds: float
    direction: tuple
    interval: float | None


@dataclass(frozen=True)
class BlazeGuard:
    shooter: int
    release_at: float
    until: float
    shots: int


class Combat:
    def __init__(self, probe, strategy, goal=None, *, clock=time.monotonic):
        self.probe = probe
        self.strategy = strategy
        self.goal = goal
        self.clock = clock
        self.scope = None
        self.target = None
        self.target_name = None
        self.held = None
        self.kill = None
        self.retreating = False
        self.reset_retreat()

    def reset_retreat(self):
        self.blocked_edges = set()
        self.failed_edge = None
        self.direction = None
        self.no_separation = 0
        self.stalled = False
        self.tried_unchecked = False
        self.retreat_reflected = False
        self.retreat_guarded = None
        self.next_retreat_swing = 0.0
        self.retreat_clear_scan = None
        self.retreat_pursuers = {}
        self.retreat_shooters = set()

    def enter(self, snap):
        if self.scope != snap.scope:
            self.scope = snap.scope
            self.held = None
            self.clear_target()
            self.kill = None
            self.retreating = False
            self.reset_retreat()

    def clear_target(self):
        self.target = None
        self.target_name = None
        self.attack_stands = set()
        self.swing = None
        self.swing_at = None
        self.next_swing = 0.0
        self.out_of_reach = None
        self.bow_handled = {}
        self.bow_moving_until = 0.0
        self.blaze_guarded_until = {}
        self.guard_ready = False
        self.reflected = set()
        self.deflect_tried = None
        self.ghast_aim = None

    def start_retreat(self, threats=()):
        if not self.retreating:
            self.guard_ready = False
        self.retreating = True
        for margin, negative_distance, ident, mob in threats:
            if margin - negative_distance >= ARCHER_RANGE:
                self.retreat_shooters.add(ident)
            last = self.retreat_pursuers.get(ident, {})
            self.retreat_pursuers[ident] = mob if position(mob.get("pos")) else {**mob, "pos": last.get("pos")}

    @property
    def retreat_search_radius(self):
        if not self.retreat_pursuers:
            return 0
        names = (mob.get("name") for mob in self.retreat_pursuers.values())
        return max(max(pursuit_reach(name) + 2, PURSUIT_TRACKING_RADIUS.get(name, 0)) for name in names)

    def pursuit_threats(self, snap):
        entities = hostile_entities(snap)
        isolated = self.probe.isolated_mobs(snap) - self.retreat_shooters
        defeated = set(snap.defeated)
        if snap.ghast_kill:
            defeated.add(snap.ghast_kill[1])
        for ident in isolated | defeated:
            self.retreat_pursuers.pop(ident, None)
        ranked = []
        for ident, last in self.retreat_pursuers.items():
            mob = entities.get(ident)
            if mob and position(mob.get("pos")):
                self.retreat_pursuers[ident] = last = mob
            if snap.pos and (point := position(last.get("pos"))):
                distance = math.dist(snap.pos, point)
                ranked.append((pursuit_reach(last.get("name")) - distance, -distance, ident, last))
        return sorted(ranked, key=lambda row: row[:3], reverse=True)

    def can_finish_retreat(self, snap, *, unsafe):
        pursuit = self.pursuit_threats(snap)
        observed = hostile_entities(snap).keys()
        if (unsafe or snap.hostiles_at is None or snap.hostile_scan_radius < self.retreat_search_radius
                or len(pursuit) != len(self.retreat_pursuers)
                or any(ident in observed
                       and (margin >= 0 or mob.get("name") in PURSUIT_TRACKING_RADIUS)
                       for margin, _, ident, mob in pursuit)
                or (len(snap.hostiles) + len(snap.shulker_bullets) >= ENTITY_SCAN_LIMIT
                    and self.retreat_pursuers.keys() - observed)):
            self.retreat_clear_scan = None
            return False
        if self.retreat_clear_scan is None:
            self.retreat_clear_scan = snap.hostiles_at
            return False
        return snap.hostiles_at > self.retreat_clear_scan

    def finish_retreat(self):
        self.retreating = False
        if not self.kill:
            self.clear_target()
        self.reset_retreat()

    def threats(self, snap, *, point=None):
        return counted_threats(snap, self.probe, include=self.goal, point=point,
                               ranged_attackers=self.retreat_shooters)

    def update_equipment(self, snap, inventory):
        self.held = snap.status.get("held", inventory.get("held"))

    def can_fight(self, snap, threats, *, weapon=None):
        held = snap.status.get("held", self.held) or {}
        return ((weapon or held.get("name")) in DEFENSE_WEAPONS and snap.status.get("health", 0) >= MIN_FIGHT_HEALTH
                and len(threats) <= MAX_FIGHT_THREATS)

    def must_retreat(self, snap, threats, *, attack_only=False, weapon=None):
        if attack_only and not threats:
            return False
        return (not self.can_fight(snap, threats, weapon=weapon)
                or any(mob.get("name") == "creeper" or mob.get("name") in AVOID_ON_SIGHT
                       for _, _, _, mob in threats))

    def can_prepare_weapon(self, snap, threats, item):
        return (bool(threats) and not self.retreating and snap.status.get("on_ground") is True
                and not snap.status.get("in_water") and not self.must_retreat(snap, threats, weapon=item)
                and not environmental_danger(snap, self.probe)
                and not (snap.arrows and self.probe.incoming_arrow(snap))
                and not self.ghast_flight(snap) and self.incoming_shulker_bullet(snap) is None)

    def prepare_weapon(self, snap, threats, bag):
        held = snap.status.get("held", self.held) or {}
        if held.get("name") in DEFENSE_WEAPONS:
            return None
        item = next((weapon for weapon in DEFENSE_WEAPONS if bag[weapon]
                     and not self.probe.deferred("equip", weapon)), None)
        if item and self.can_prepare_weapon(snap, threats, item):
            return Action("equip", {"item": item, "slot": "hand"}, "接战前切换主手武器", "held", item,
                          emergency=True, purpose="engagement_weapon")
        return None

    @property
    def target_kind(self):
        return self.target_name or self.goal

    async def retreat_action(self, snap, inventory, reason):
        return await self.strategy.recover(snap, inventory, reason, combat=self)

    def corner_target(self, snap, ranked):
        held = snap.status.get("held", self.held) or {}
        if (held.get("name") not in DEFENSE_WEAPONS
                or any(mob.get("name") in AVOID_ON_SIGHT for _, _, _, mob in ranked)):
            return None
        eligible = [(distance, ident) for _, distance, ident, mob in ranked
                    if -distance < ATTACK_REACH and mob.get("name") not in {"creeper", "ghast"}]
        return max(eligible)[1] if eligible else None

    def corner_defense(self, snap, inventory, ident):
        offhand = snap.status.get("offhand", inventory.get("offhand")) or {}
        if offhand.get("name") == "shield" and self.retreat_guarded != ident:
            if guard := shield_action({**inventory, "offhand": offhand}, {"id": ident}, ms=SHORT_GUARD_MS):
                return replace(guard, summary="死角短暂举盾", purpose="retreat_guard")
        if self.clock() >= self.next_retreat_swing:
            return self.strike(snap, ident, {"max_hits": 1, "timeout": 350}, corner=True)
        return None

    def strike(self, snap, ident, limits, *, corner=False):
        return Action("attack", {"entity_id": ident, "chase": False, "feedback": True, "stop_on": [], **limits},
                      "死角原地反击" if corner else "原地攻击敌怪", "target_attack", emergency=corner,
                      evidence=stand_cell(snap), target_entity=ident, purpose="retreat_counter" if corner else "")

    def incoming_shulker_bullet(self, snap):
        if (not snap.shulker_bullets or snap.pos is None or snap.hostiles_at is None
                or self.clock() - snap.hostiles_at > 0.6):
            return None
        targets = []
        for bullet in snap.shulker_bullets:
            ident, point = bullet.get("id"), position(bullet.get("pos"))
            if type(ident) is int and point and not self.probe.deferred("attack", ident):
                distance = math.dist(snap.pos, point)
                if distance < ATTACK_REACH and self.probe.inside(snap, point, 1):
                    targets.append((distance, ident))
        if targets and not any(
                mob.get("name") in AVOID_ON_SIGHT or (mob.get("name") == "creeper" and -dist <= 3.3)
                for _, dist, _, mob in self.threats(snap)):
            return min(targets)[1]
        return None

    def intercept_shulker_bullet(self, snap, ident):
        return replace(self.strike(snap, ident, {"max_hits": 1, "timeout": 200}), summary="锁定并击打潜影弹",
                       verify="projectile_hit", emergency=True, purpose="shulker_intercept")

    async def dodge_arrow(self, snap, arrow):
        return await self.lateral_dodge(snap, arrow.point, arrow.direction, arrow.ident)

    def ghast_flight(self, snap, *, shooter=None):
        return min(
            (flight for flight in snap.ghast_flights
             if flight.ident not in self.reflected and self.clock() - flight.at < 0.14
             and (shooter is None or flight.shooter == shooter)),
            key=lambda flight: flight.distance, default=None,
        )

    def fireball_dodge_direction(self, snap, flight):
        dx, _, dz = flight.direction
        length = math.hypot(dx, dz)
        if length < 0.1 or flight.distance > 6.2:
            return None
        x, _, z = flight.point
        bx, _, bz = snap.pos
        direction = dx / length, dz / length
        if abs((bx - x) * direction[1] - (bz - z) * direction[0]) > 1.4:
            return None
        return direction

    async def dodge_fireball(self, snap, flight):
        direction = self.fireball_dodge_direction(snap, flight)
        if direction is None:
            return None
        action = await self.lateral_dodge(snap, flight.point, direction, flight.ident, hold=0.35)
        return replace(action, summary="横移躲避恶魂火球") if action else None

    def guard_arrow(self, snap, inventory, arrow):
        # Vanilla needs several ticks to start blocking. A late turn is left to the dodger.
        if arrow.seconds < 0.30:
            return None
        action = shield_action(inventory, {"id": arrow.ident}, ms=round((arrow.seconds + 0.20) * 1000))
        if action:
            x, y, z = snap.pos
            dx, dz = arrow.direction
            aim = {"x": x - dx * 4, "y": y + 1.62, "z": z - dz * 4}
            return replace(action, args={**action.args, "aim": aim}, summary="面向来箭举盾")
        return None

    def bow_shot(self, snap, *, extra_lead=0, shooter=None):
        if not snap.status.get("on_ground"):
            return None
        if shooter is None:
            if not self.active(snap):
                return None
            shooter = self.target
        timing = snap.bows.get(shooter)
        if timing is None:
            return None
        if timing.draw_at is not None:
            source, anchor, duration = "拉弓", timing.draw_at, timing.draw_duration
        elif timing.fired_at is not None and timing.interval is not None:
            source, anchor, duration = "发射间隔", timing.fired_at, timing.interval
        else:
            return None
        release_at = anchor + duration
        seconds = release_at - self.clock()
        offhand = snap.status.get("offhand") or {}
        lead = BOW_SHIELD_LEAD if offhand.get("name") == "shield" else BOW_DODGE_LEAD
        if not -0.08 <= seconds <= lead + extra_lead:
            return None
        handled = self.bow_handled.get(shooter)
        if handled and ((handled.source == source and handled.anchor == anchor)
                        or abs(handled.release_at - release_at) < 0.25):
            return None
        if shooter == self.target and self.active(snap):
            target = self.targets(snap).get(shooter)
            lanes = self.probe.archer_lanes(snap, shooters=((shooter, target),)) if target else ()
        else:
            lanes = [lane for lane in self.probe.archer_lanes(snap) if lane[0] == shooter]
            target = lanes[0][1] if lanes else None
        if target is None or all(exposed is False for _, _, exposed in lanes):
            return None
        dx, dz = snap.pos[0] - target[0], snap.pos[2] - target[2]
        length = math.hypot(dx, dz)
        if length < 0.2:
            return None
        return BowShot(shooter, source, anchor, release_at, seconds, (dx / length, dz / length), timing.interval)

    async def dodge_bow(self, snap, shot):
        # Hold the sidestep through release so the shooter can't simply re-aim at a stationary bot.
        hold = max(0, shot.seconds) + 0.12
        return await self.lateral_dodge(snap, snap.pos, shot.direction, shot.shooter, hold=hold)

    async def defend_bow(self, snap, inventory, shot):
        target = self.targets(snap).get(shot.shooter)
        if target is None:
            target = next((point for ident, point, _ in self.probe.archer_lanes(snap) if ident == shot.shooter), None)
        if target:
            travel = math.dist(snap.pos, target) / 24
            ms = round(1000 * (max(0, shot.seconds) + travel + 0.15))
            if action := shield_action(inventory, {"id": shot.shooter}, ms=ms):
                return replace(action, summary="面向骷髅举盾挡箭")
        return await self.dodge_bow(snap, shot)

    def blaze_guard(self, snap, *, extra_lead=0, shooter=None):
        if shooter is None:
            if self.target_kind != "blaze" or not self.active(snap):
                return None
            shooter = self.target
        volley = snap.blazes.get(shooter)
        target = position(hostile_entities(snap).get(shooter, {}).get("pos")) if volley else None
        if target is None:
            return None
        distance = math.dist(snap.pos, target)
        if volley.fired_at is not None:
            release_at = volley.fired_at
            shots_left = 3 - volley.shots if volley.charged_at is not None else 0
        elif volley.charged_at is not None and distance >= 2:
            release_at = volley.charged_at + BLAZE_WINDUP
            shots_left = 2
        else:
            return None
        # The slow initial fireball speed matters more than its final speed at melee distance.
        flight = 0.18 + distance / 20
        until = release_at + shots_left * BLAZE_SHOT_GAP + flight + 0.20
        now = self.clock()
        if (release_at - now > BLAZE_SHIELD_LEAD + extra_lead
                or until <= max(now + 0.12, self.blaze_guarded_until.get(shooter, 0) + 0.12)):
            return None
        if any(exposed is False for _, _, exposed in self.probe.archer_lanes(snap, shooters=((shooter, target),))):
            return None
        return BlazeGuard(shooter, release_at, until, volley.shots)

    def timed_defense(self, snap, *, extra_lead=0):
        if not self.active(snap):
            return None
        threats = {ident for _, _, ident, _ in self.threats(snap)} | {self.target}
        bows = (shot for ident in snap.bows if ident in threats
                and (shot := self.bow_shot(snap, extra_lead=extra_lead, shooter=ident)))
        volleys = (guard for ident in snap.blazes if ident in threats
                   and (guard := self.blaze_guard(snap, extra_lead=extra_lead, shooter=ident)))
        return min((*bows, *volleys), key=lambda defense: defense.release_at, default=None)

    def target_distance(self, snap, ident, target):
        nearest = snap.status.get("nearest_hostile") or {}
        distance = nearest.get("dist")
        if nearest.get("id") == ident and type(distance) in (int, float) and math.isfinite(distance):
            return distance
        return math.dist(snap.pos, target) if target else None

    def attack_limit(self, snap, ident, target, kind=None):
        distance = self.target_distance(snap, ident, target)
        spacing = melee_spacing(kind or self.target_kind)
        # Bound the time spent waiting inside the server's attack loop when we
        # may need the next input for a shield, sidestep or retreat.
        if (self.guard_ready or self.timed_defense(snap, extra_lead=1.25)
                or (spacing and distance < spacing + 0.3)
                or any(other != ident for _, _, other, _ in self.threats(snap))):
            return {"max_hits": 1, "timeout": 450}
        return {"timeout": ATTACK_WINDOW_MS}

    def defend_blaze(self, inventory, guard):
        ms = max(100, round((guard.until - self.clock()) * 1000))
        if action := shield_action(inventory, {"id": guard.shooter}, ms=ms):
            return replace(action, summary="面向烈焰人举盾挡三连火球", purpose="blaze_volley")
        return None

    async def dodge_blaze(self, snap, guard):
        target = position(hostile_entities(snap).get(guard.shooter, {}).get("pos"))
        if target:
            dx, dz = snap.pos[0] - target[0], snap.pos[2] - target[2]
            if length := math.hypot(dx, dz):
                action = await self.lateral_dodge(snap, snap.pos, (dx / length, dz / length), guard.shooter,
                                                   hold=max(0, guard.release_at - self.clock()) + 0.12)
                if action:
                    return replace(action, summary="横移躲避烈焰人火球")

    async def lateral_dodge(self, snap, impact, direction, ident, *, hold=None):
        x, y, z = stand_cell(snap)
        ux, uz = direction
        px, _, pz = impact
        sx, _, sz = snap.pos
        current_side = (sx - px) * uz - (sz - pz) * ux
        threats = self.threats(snap)
        retreating = self.retreating or self.must_retreat(snap, threats)
        current_ids = {entity for _, _, entity, _ in threats}
        steps = []
        for dx, dz in CARDINAL:
            if abs(dx * uz - dz * ux) < 0.65:
                continue
            for length in range(1, 4 if hold is not None else 3):
                point = x + dx * length, y, z + dz * length
                if not self.probe.inside(snap, point, 1):
                    break
                destination_threats = self.threats(snap, point=point)
                if retreating:
                    unsafe = any(entity not in current_ids for _, _, entity, _ in destination_threats)
                else:
                    unsafe = self.must_retreat(snap, destination_threats)
                if unsafe:
                    break
                end = stand_position(point)
                side = (end[0] - px) * uz - (end[2] - pz) * ux
                if abs(side) < 0.85 or (abs(current_side) >= 0.15 and current_side * side < 0):
                    continue
                if self.probe.incoming_arrow(snap, end):
                    continue
                steps.append((length, -abs(side), point))
        controls = await asyncio.gather(*(self.probe.evade_args(snap, point) for _, _, point in steps))
        choices = [(max(0, (hold or 0) - args["ms"] / 1000), length, side, point, args)
                   for (length, side, point), args in zip(steps, controls) if args]
        if not choices:
            return None
        _, _, _, point, args = min(choices, key=lambda choice: choice[:-1])
        summary = "放箭前横移" if hold is not None else "横移躲箭"
        return Action("control", args, summary, "evade", emergency=True, evidence=point, target_entity=ident)

    def retreat_progress(self, before, after, action):
        edge = retreat_edge(before.pos, action.evidence)
        self.direction = edge[1]
        x, _, z = self.direction
        if not x and not z:
            return None
        dx = after.pos[0] - before.pos[0]
        dz = after.pos[2] - before.pos[2]
        advance = (dx * x + dz * z) / math.hypot(x, z)
        threats_before = {ident: -distance for _, distance, ident, _ in self.threats(before)}
        threats_after = {ident: math.dist(after.pos, coord) for ident, mob in hostile_entities(after).items()
                         if ident in threats_before and (coord := position(mob.get("pos")))}
        common = threats_before.keys() & threats_after.keys()
        separation = (min(threats_after[i] for i in common) - min(threats_before[i] for i in common)
                      if common else None)
        stalled = advance < 0.25
        self.stalled = stalled
        no_gain = separation is not None and separation < 0.1
        self.no_separation = self.no_separation + 1 if no_gain else 0
        switched = (stalled and edge == self.failed_edge) or self.no_separation >= 2
        if switched:
            self.blocked_edges.add(edge)
            self.direction = None
            self.no_separation = 0
        self.failed_edge = edge if stalled else None
        return round(advance, 2), round(separation, 2) if separation is not None else None, switched

    def attack_only_targets(self, snap):
        return {mob["id"]: pos for mob in snap.hostiles if mob.get("name") in ATTACK_ONLY
                and type(mob.get("id")) is int and (pos := position(mob.get("pos")))
                and math.dist(snap.pos, pos) < ATTACK_REACH + EVADE_MAX_STEPS and self.probe.inside(snap, pos, 2)}

    def targets(self, snap):
        candidates = {ident for _, _, ident, _ in self.threats(snap)}
        excluded = AVOID_ON_SIGHT | ATTACK_ONLY | {"creeper"}
        targets = {ident: pos for ident, mob in hostile_entities(snap).items()
                   if (name := mob.get("name")) not in excluded and (pos := position(mob.get("pos")))
                   and ((self.goal and name == self.goal
                         and math.dist(snap.pos, pos) <= (24 if self.goal == "ghast" else 14))
                        or ident in candidates or (ident == self.target and math.dist(snap.pos, pos) <= ARCHER_RANGE))
                   and self.probe.inside(snap, pos, 2)}
        targets.update(self.attack_only_targets(snap))
        return targets

    def active(self, snap):
        return self.scope == snap.scope and self.target is not None and not self.retreating

    def engagement_danger(self, snap, threats, *, incoming=True, attack_only=False):
        protected_burn = self.target_kind == "blaze" and any(
            effect.get("name") == "fire_resistance" and effect.get("duration_s", 0) > 0
            for effect in snap.status.get("effects", ()))
        if reason := environmental_danger(snap, self.probe, protected_burn=protected_burn):
            return reason
        if self.must_retreat(snap, threats, attack_only=attack_only or self.target_kind in ATTACK_ONLY):
            return "附近有敌对生物"
        if incoming and snap.arrows and self.probe.incoming_arrow(snap):
            return INCOMING_ARROW

    def unsafe_attack_destination(self, snap, point, *, attack_only=False):
        return self.must_retreat(snap, self.threats(snap, point=point),
                                 attack_only=attack_only or self.target_kind in ATTACK_ONLY)

    def interrupted_by(self, snap):
        return self.engagement_danger(snap, self.threats(snap))

    def can_continue(self, snap, action, *, in_flight=False):
        if self.target != action.target_entity or not self.active(snap):
            return False
        if self.interrupted_by(snap):
            return False
        if action.verify == "ghast_deflect":
            if in_flight:
                return True
            flight = self.ghast_flight(snap, shooter=self.target)
            return bool(flight and flight.ident == action.projectile and flight.aim)
        if action.verify == "ghast_aim":
            return self.target in self.targets(snap)
        if self.timed_defense(snap) or self.ghast_flight(snap) or self.clock() < self.bow_moving_until:
            return False
        if in_flight and action.verify == "target_attack":
            distance = self.target_distance(snap, self.target, self.targets(snap).get(self.target))
            spacing = melee_spacing(self.target_kind)
            if (spacing and distance is not None and distance < spacing - 0.15
                    and action.args.get("max_hits") != 1):
                return False
            # Allow the target to return after knockback. A missing entity may be a kill
            # and the server needs time to include it in the receipt.
            if distance is None or distance <= ATTACK_REACH:
                self.out_of_reach = None
                return True
            now = self.clock()
            last_progress, previous_distance = self.out_of_reach or (now, distance)
            if distance < previous_distance - 0.12:
                last_progress = now
            self.out_of_reach = last_progress, distance
            return now - last_progress < 0.75
        return (snap.hostiles_at is not None and self.target in self.targets(snap)
                and (action.verify == "target_attack" or not action.evidence
                     or not self.unsafe_attack_destination(snap, action.evidence)))

    async def engage(self, snap, inventory):
        if self.retreating:
            return None
        self.update_equipment(snap, inventory)
        threats = self.threats(snap)
        direct = self.attack_only_targets(snap) if not threats else {}
        if snap.hostiles_at is None or self.engagement_danger(snap, threats, attack_only=bool(direct)):
            return None
        targets = direct if self.must_retreat(snap, threats) else self.targets(snap)
        if self.goal == "ghast" and snap.ghast_kill:
            _, ident, projectile, point = snap.ghast_kill
            if ident == self.target and projectile in self.reflected:
                self.kill = self.clock(), ident, point, snap.scope
                return None
        defeated = snap.defeated.get(self.target)
        if (self.goal and self.goal == self.target_kind != "ghast" and defeated and self.swing_at is not None
                and -0.2 <= defeated[0] - self.swing_at <= 2):
            self.kill = self.clock(), self.target, defeated[1], snap.scope
            return None
        if self.target is not None and self.target not in targets:
            if self.goal == "ghast" and self.reflected:
                self.kill = self.clock(), self.target, None, snap.scope
                return None
            if (self.goal and self.goal != "ghast" and self.target_kind == self.goal
                    and self.target not in hostile_entities(snap)
                    and self.swing and math.dist(snap.pos, self.swing) <= 5 and self.swing_at is not None
                    and self.clock() - self.swing_at <= KILL_CHECK_SECONDS):
                self.kill = self.clock(), self.target, self.swing, snap.scope
                return None
            self.clear_target()
        if snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        entities = hostile_entities(snap)
        choices = [self.target] if self.target is not None else sorted(targets, key=lambda ident: (
            entities[ident].get("name") != self.goal, entities[ident].get("name") in ATTACK_ONLY,
            math.dist(snap.pos, targets[ident]), ident))
        for ident in choices:
            kind = entities[ident].get("name")
            if kind == "ghast":
                return await self.engage_ghast(snap, ident, targets[ident])
            target = targets[ident]
            attack_only = kind in ATTACK_ONLY
            if attack_only:
                try:
                    async with asyncio.timeout(0.35):
                        action = await self.engagement_step(snap, ident, target, kind)
                except TimeoutError:
                    action = None
            else:
                action = await self.engagement_step(snap, ident, target, kind)
            if action is not None:
                self.target, self.target_name = ident, kind
                if attack_only:
                    return action
                offhand = inventory.get("offhand") or snap.status.get("offhand") or {}
                if offhand.get("name") != "shield" and count_items(inventory)["shield"]:
                    equip = Action("equip", {"item": "shield", "slot": "off-hand"}, "接战前把盾牌装备到副手",
                                   "offhand", "shield", evidence=stand_cell(snap), target_entity=ident)
                    if not self.probe.deferred(equip.name, action_key(equip)):
                        return equip
                if (action.verify == "target_attack" and not self.guard_ready
                        and (guard := shield_action(inventory, {"id": ident}, ms=SHORT_GUARD_MS))):
                    return replace(guard, summary="短暂举盾后反击", purpose="engagement_guard")
                return action
            if (self.target == ident and self.clock() >= self.next_swing
                    and (attack_only or not melee_spacing(kind) or math.dist(snap.pos, target) > ATTACK_REACH + 0.8)):
                self.clear_target()
        return None

    async def engage_ghast(self, snap, ident, target):
        if not self.active(snap):
            if not (await self.probe.floor_check(snap, stand_cell(snap))).safe:
                return None
            self.target, self.target_name = ident, "ghast"
        flight = self.ghast_flight(snap, shooter=ident)
        if flight and (action := self.reflect_fireball(flight)):
            return action
        if flight and flight.distance <= 3.3:
            if self.deflect_tried and self.deflect_tried[0] == flight.ident and self.clock() - self.deflect_tried[1] < 0.1:
                return None
            return await self.dodge_fireball(snap, flight)
        start, end = self.ghast_aim or (None, None)
        if start is None or math.dist(snap.pos, start) > 0.4 or math.dist(target, end) > 0.6:
            # The reflected projectile uses the player's direction on the server.
            # Pre-aim so the facing update is sent before the short melee window.
            x, y, z = target
            return Action("look", {"x": x, "y": y + 2, "z": z}, "先面向恶魂等待火球",
                          "ghast_aim", target_entity=ident)
        return None

    def reflect_fireball(self, flight, *, emergency=False):
        if not flight.aim or flight.ident in self.reflected or self.deflect_tried == (flight.ident, flight.at):
            return None
        if self.retreating and self.retreat_reflected:
            return None
        yaw, pitch = flight.aim
        return Action("control", {"yaw": yaw, "pitch": pitch, "hit": True, "wait": False, "ms": 50},
                      "朝恶魂方向回击火球", "ghast_deflect", emergency=emergency,
                      target_entity=flight.shooter, projectile=flight.ident)

    def reflection_receipt(self, action, snap, response):
        projectile = action.projectile
        if self.scope != snap.scope or projectile is None:
            return False
        flight = self.ghast_flight(snap, shooter=action.target_entity)
        self.deflect_tried = projectile, flight.at if flight else snap.at
        if not any((hit.get("entity") or {}).get("id") == projectile
                   and hit["entity"].get("name") == "fireball" for hit in response.get("hits", ())):
            return False
        self.reflected.add(projectile)
        return True

    async def clear_melee_lane(self, snap, feet, target):
        eye = feet[0], feet[1] + 1.62, feet[2]
        for height in (0.85, 0.5):
            aim = target[0], target[1] + height, target[2]
            blocks = await asyncio.gather(*(self.probe.block(snap, point) for point in ray_cells(eye, aim)))
            if all(block.get("name") in SHOT_CLEAR_BLOCKS for block in blocks):
                return True
        return False

    async def engagement_step(self, snap, ident, target, kind):
        origin = stand_cell(snap)
        distance = self.target_distance(snap, ident, target)
        spacing = melee_spacing(kind)
        attack_only = kind in ATTACK_ONLY
        in_reach = distance < ATTACK_REACH and origin not in self.attack_stands
        if in_reach and attack_only:
            in_reach = await self.clear_melee_lane(snap, snap.pos, target)
        if in_reach and self.clock() >= self.next_swing:
            self.out_of_reach = None
            limits = {"max_hits": 1, "timeout": 450} if attack_only else self.attack_limit(snap, ident, target, kind)
            return self.strike(snap, ident, limits)
        if in_reach and (attack_only or distance >= spacing - 0.15):
            return None
        scanned_distance = math.dist(snap.pos, target)
        steps = []
        backsteps = []
        x, y, z = origin
        paths = [(x + dx, y + dy, z + dz) for dx, dz in CARDINAL for dy in (0, 1, -1)]
        if not in_reach:
            for dx, dz in CARDINAL:
                for length in range(1, EVADE_MAX_STEPS + 1):
                    point = x + dx * length, y, z + dz * length
                    if (self.unsafe_attack_destination(snap, point, attack_only=attack_only)
                            or (not attack_only and math.dist(stand_position(point), target) >= distance - 0.2)):
                        break
                    if length > 1:
                        paths.append(point)
        for point in paths:
            if self.unsafe_attack_destination(snap, point, attack_only=attack_only):
                continue
            next_distance = math.dist(stand_position(point), target)
            if in_reach and next_distance > max(distance + 0.38, scanned_distance + 0.2):
                backsteps.append((next_distance < spacing, abs(next_distance - 2.95), point))
            if in_reach or point in self.attack_stands:
                continue
            if attack_only:
                can_approach = next_distance < ATTACK_REACH
            else:
                can_approach = (next_distance >= spacing - 0.2 or distance > ATTACK_REACH + 0.3) and (
                    next_distance < distance - 0.2 or (origin in self.attack_stands and next_distance < ATTACK_REACH))
            if can_approach:
                steps.append((next_distance < spacing - 0.2, abs(next_distance - 2.85), point))
        ordered = sorted(steps or backsteps)
        for offset in range(0, len(ordered), 3):
            points = [point for _, _, point in ordered[offset:offset + 3]]
            movements = await asyncio.gather(*(self.probe.evade_args(snap, point, running=not in_reach)
                                               for point in points))
            for point, args in zip(points, movements):
                if args and (not attack_only or await self.clear_melee_lane(snap, stand_position(point), target)):
                    summary = "挥击冷却中后撤一步" if in_reach else "沿已核对路线快速接近目标"
                    return Action("control", args, summary, "evade", evidence=point, target_entity=ident,
                                  purpose="" if in_reach else "combat_movement")
        return None

    def attack_receipt(self, action, snap, response):
        if self.scope != snap.scope:
            return
        ident = action.target_entity
        if action.purpose == "retreat_counter":
            hits = response.get("hits", 0)
            if hits:
                self.retreat_guarded = None
            self.next_retreat_swing = self.clock() + (response.get("interval_ms", 1250) / 1000 if hits else 0.20)
            if (self.goal and hits and response.get("killed") is True
                    and hostile_entities(snap).get(ident, {}).get("name") == self.goal):
                self.target, self.target_name = ident, self.goal
        if self.target != ident:
            return
        if response.get("stop_reason") == "blocked_by_wall":
            self.attack_stands.add(stand_cell(snap))
        hits = [hit for hit in response.get("hit_log", ()) if hit.get("entity_id") == self.target
                and hit.get("dist", math.inf) < 3.2 and hit.get("occluded") is not True]
        if hits and (point := position(hits[-1].get("target_pos"))):
            self.guard_ready = False
            self.swing = point
            interval = response.get("interval_ms", 1250)
            last_swing = hits[-1].get("t_ms", 0)
            self.swing_at = self.clock() - max(0, response.get("ms", 0) - last_swing) / 1000
            self.next_swing = self.swing_at + interval / 1000
        if self.goal and self.target_kind == self.goal and response.get("killed") is True:
            self.kill = self.clock(), self.target, self.swing, snap.scope

    async def kill_result(self, snap):
        started, ident, point, scope = self.kill
        if scope != snap.scope or self.probe.api.session != scope[0]:
            return "击杀待确认"
        evidence = snap.defeated.get(ident) if self.goal != "ghast" else None
        if evidence and self.swing_at is not None and -0.2 <= evidence[0] - self.swing_at <= 2:
            point = evidence[1]
        if not point or not snap.pos or math.dist(snap.pos, point) >= KILL_SEARCH_RADIUS:
            return "击杀待确认"
        result = await self.probe.api.observe("get_entities", {"types": [self.goal], "radius": KILL_SEARCH_RADIUS})
        if self.probe.api.session != scope[0]:
            return "击杀待确认"
        entities = result.get("entities")
        # The API returns only the 40 closest matches. Absence from a full list is inconclusive.
        if (isinstance(entities, list) and len(entities) < ENTITY_SCAN_LIMIT
                and all(isinstance(entity, dict) and type(entity.get("id")) is int and entity["id"] != ident
                        for entity in entities)):
            return "目标完成"
        return "击杀待确认" if self.clock() - started >= KILL_CHECK_SECONDS else None
