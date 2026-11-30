import asyncio
import math
import time
from dataclasses import dataclass, replace

from .actions import Action
from .drops import item_drops
from .inventory import count_items
from .probe import CARDINAL
from .safety import HOSTILE_REASONS, RANGED_REASONS, danger, nearby_threats, threat_reach, unsafe_destination
from .strategy import DEFENSE_WEAPONS, action_key, retreat_edge, shield_action
from .world import cell, position, stand_position

MOB_DROPS = {
    "zombie": {"rotten_flesh", "iron_ingot", "carrot", "potato", "music_disc_lava_chicken"},
    "spider": {"string", "spider_eye"},
    "skeleton": {"bone", "arrow"},
    "blaze": {"blaze_rod"},
    "wither_skeleton": {"bone", "coal", "wither_skeleton_skull"},
    "ghast": {"ghast_tear", "gunpowder"},
    "enderman": {"ender_pearl"},
}
NETHER_MOBS = {"blaze", "wither_skeleton"}
RETREAT_MOVEMENT = {"sprint", "evade", "burst", "move"}
ATTACK_REACH = 3.2
ATTACK_WINDOW_MS = 3200
MELEE_MOBS = {"zombie", "spider", "wither_skeleton", "enderman"}
MELEE_SPACING = {"zombie": 2.6, "spider": 2.8, "wither_skeleton": 2.8, "enderman": 2.9}
BOW_DODGE_LEAD = 0.55
BOW_SHIELD_LEAD = 0.58
BLAZE_WINDUP = 3.0
BLAZE_SHOT_GAP = 0.30
BLAZE_SHIELD_LEAD = 0.70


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
    def __init__(self, observer, probe, strategy, goal=None, *, clock=time.monotonic):
        self.observer = observer
        self.probe = probe
        self.strategy = strategy
        self.goal = goal
        self.clock = clock
        self.scope = None
        self.target = None
        self.kill = None
        self.kill_drop = None
        self.retreating = False
        self.reset_retreat()

    def reset_retreat(self):
        self.blocked_edges = set()
        self.pursuing = set()
        self.failed_edge = None
        self.direction = None
        self.no_separation = 0
        self.countered = False
        self.stalled = False
        self.tried_unchecked = False
        self.safe_since = None
        self.safe_scan = None
        self.safe_scans = 0
        self.seeking_cover = False
        self.in_cover = False

    def enter(self, snap):
        if self.scope != snap.scope:
            self.scope = snap.scope
            self.clear_target()
            self.kill = None
            self.kill_drop = None
            self.retreating = False
            self.reset_retreat()

    def clear_target(self):
        self.target = None
        self.attack_stands = set()
        self.swing = None
        self.drop_ids = set()
        self.next_swing = 0.0
        self.out_of_reach = None
        self.damage_serial = None
        self.bow_handled = None
        self.bow_moving_until = 0.0
        self.blaze_guarded_until = 0.0
        self.reflected = set()
        self.deflect_tried = None
        self.ghast_aim = None

    def start_retreat(self, snap, reason):
        self.retreating = True
        self.safe_since = None
        self.safe_scans = 0
        self.safe_scan = snap.hostiles_at
        self.seeking_cover |= reason in RANGED_REASONS or any(
            exposed is not False for _, _, exposed in self.probe.archer_lanes(snap))
        self.in_cover = False
        if reason in HOSTILE_REASONS:
            self.pursuing.update(ident for _, _, ident, _ in self.ranked(snap))

    def safe_to_resume(self, snap):
        now = self.clock()
        stamp = snap.hostiles_at
        if stamp is None:
            self.safe_since = self.safe_scan = None
            self.safe_scans = 0
            return False
        if self.seeking_cover and any(exposed is not False for _, _, exposed in self.probe.archer_lanes(snap)):
            self.safe_since = None
            self.safe_scan = stamp
            self.safe_scans = 0
            return False
        if self.safe_since is None:
            self.safe_since = now
        if stamp != self.safe_scan:
            self.safe_scan = stamp
            self.safe_scans += 1
        if self.safe_scans < 2 or now - self.safe_since < 2:
            return False
        self.retreating = False
        self.damage_serial = None
        self.reset_retreat()
        return True

    def ranked(self, snap):
        screened = self.probe.isolated_mobs(snap)
        screened.update(ident for ident, _, exposed in self.probe.archer_lanes(snap) if exposed is False)
        return nearby_threats(snap, screened=screened, pursuing=self.pursuing)

    def still_pursued(self, snap):
        return self.retreating and bool(self.pursuing & {ident for _, _, ident, _ in self.ranked(snap)})

    async def retreat_action(self, snap, inventory, reason):
        return await self.strategy.recover(snap, inventory, reason, combat=self)

    async def dodge_arrow(self, snap, arrow):
        return await self.lateral_dodge(snap, arrow.point, arrow.direction, arrow.ident)

    def ghast_flight(self, snap, *, shooter=None):
        return min(
            (flight for flight in snap.ghast_flights
             if self.clock() - flight.at < 0.14 and (shooter is None or flight.shooter == shooter)),
            key=lambda flight: flight.distance, default=None,
        )

    async def dodge_fireball(self, snap, flight):
        dx, _, dz = flight.direction
        length = math.hypot(dx, dz)
        if length < 0.1 or flight.distance > 6.2:
            return None
        x, _, z = flight.point
        bx, _, bz = snap.pos
        direction = dx / length, dz / length
        if abs((bx - x) * direction[1] - (bz - z) * direction[0]) > 1.4:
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
        handled = self.bow_handled
        if handled and handled.shooter == shooter and (handled.source == source and handled.anchor == anchor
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

    def blaze_guard(self, snap, *, extra_lead=0):
        if self.goal != "blaze" or not self.active(snap):
            return None
        volley = snap.blazes.get(self.target)
        target = self.targets(snap).get(self.target) if volley else None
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
                or until <= max(now + 0.12, self.blaze_guarded_until + 0.12)):
            return None
        if any(exposed is False for _, _, exposed in self.probe.archer_lanes(snap, shooters=((self.target, target),))):
            return None
        return BlazeGuard(self.target, release_at, until, volley.shots)

    def timed_defense(self, snap, *, extra_lead=0):
        if self.goal == "blaze":
            return self.blaze_guard(snap, extra_lead=extra_lead)
        return self.bow_shot(snap, extra_lead=extra_lead)

    def exposed_bow(self, snap, inventory):
        if not snap.bows or not shield_action(inventory, {"id": 0}):
            return None
        return min(
            (shot for ident in snap.bows if (shot := self.bow_shot(snap, shooter=ident))),
            key=lambda shot: shot.seconds, default=None,
        )

    def target_distance(self, snap, ident, target):
        nearest = snap.status.get("nearest_hostile") or {}
        distance = nearest.get("dist")
        if nearest.get("id") == ident and type(distance) in (int, float) and math.isfinite(distance):
            return distance
        return math.dist(snap.pos, target) if target else None

    def attack_limit(self, snap, ident, target):
        distance = self.target_distance(snap, ident, target)
        health = snap.status.get("health", 0)
        # Bound the time spent waiting inside the server's attack loop when we
        # may need the next input for a shield, sidestep or retreat.
        if (health <= 14 or self.timed_defense(snap, extra_lead=1.25)
                or (self.goal in MELEE_MOBS and distance < MELEE_SPACING[self.goal] + 0.3)
                or any(other != ident for _, _, other, _ in self.ranked(snap))):
            return {"max_hits": 1, "timeout": 450}
        return {"timeout": ATTACK_WINDOW_MS}

    def defend_blaze(self, inventory, guard):
        ms = max(100, round((guard.until - self.clock()) * 1000))
        if action := shield_action(inventory, {"id": guard.shooter}, ms=ms):
            return replace(action, summary="面向烈焰人举盾挡三连火球")
        return None

    async def lateral_dodge(self, snap, impact, direction, ident, *, hold=None):
        x, y, z = cell(snap.pos)
        ux, uz = direction
        px, _, pz = impact
        sx, _, sz = snap.pos
        current_side = (sx - px) * uz - (sz - pz) * ux
        steps = []
        for dx, dz in CARDINAL:
            if abs(dx * uz - dz * ux) < 0.65:
                continue
            for length in range(1, 4 if hold is not None else 3):
                point = x + dx * length, y, z + dz * length
                if not self.probe.inside(snap, point, 1) or unsafe_destination(snap, point, ignore=self.target):
                    break
                end = stand_position(point)
                side = (end[0] - px) * uz - (end[2] - pz) * ux
                if abs(side) < 0.85 or (abs(current_side) >= 0.15 and current_side * side < 0):
                    continue
                if self.probe.incoming_arrow(snap, end):
                    continue
                lanes = self.probe.archer_lanes(snap, end)
                covered = bool(lanes) and all(exposed is False for _, _, exposed in lanes)
                steps.append((not covered, length, -abs(side), point))
        controls = await asyncio.gather(*(self.probe.evade_args(snap, point) for _, _, _, point in steps))
        choices = [(exposed, max(0, (hold or 0) - args["ms"] / 1000), length, side, point, args)
                   for (exposed, length, side, point), args in zip(steps, controls) if args]
        if not choices:
            return None
        exposed, _, _, _, point, args = min(choices, key=lambda choice: choice[:-1])
        summary = "放箭前横移" if hold is not None else "横移躲箭"
        if not exposed:
            summary = f"向掩体{summary}"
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
        threats_before = self.threat_distances(before)
        threats_after = self.threat_distances(after)
        common = threats_before.keys() & threats_after.keys()
        separation = (min(threats_after[i] for i in common) - min(threats_before[i] for i in common)
                      if common else None)
        stalled = advance < 0.25
        self.stalled = stalled
        no_gain = separation is not None and separation < 0.1 and not self.in_cover
        self.no_separation = self.no_separation + 1 if no_gain else 0
        switched = (stalled and edge == self.failed_edge) or self.no_separation >= 2
        if switched:
            self.blocked_edges.add(edge)
            self.direction = None
            self.no_separation = 0
        self.failed_edge = edge if stalled else None
        return round(advance, 2), round(separation, 2) if separation is not None else None, switched

    def threat_distances(self, snap):
        return {ident: math.dist(snap.pos, coord) - threat_reach(snap, mob.get("name"), coord)
                for _, _, ident, mob in self.ranked(snap) if (coord := position(mob.get("pos"))) is not None}

    def equipped(self, snap, inventory):
        if self.goal == "ghast":
            return True
        held = (inventory.get("held") or snap.status.get("held") or {}).get("name", "")
        offhand = inventory.get("offhand") or snap.status.get("offhand") or {}
        names = count_items(inventory)
        if self.goal in NETHER_MOBS:
            weapons = {item for item in DEFENSE_WEAPONS if item.startswith(("iron_", "diamond_", "netherite_"))}
            return ((held in weapons or any(names[item] for item in weapons))
                    and (names["shield"] or held == "shield" or offhand.get("name") == "shield"))
        return held in DEFENSE_WEAPONS or any(names[item] for item in DEFENSE_WEAPONS)

    def targets(self, snap):
        entities = {mob["id"]: mob for mob in snap.hostiles if type(mob.get("id")) is int}
        nearest = snap.status.get("nearest_hostile") or {}
        ident = nearest.get("id")
        if type(ident) is int:
            entities[ident] = {**entities.get(ident, {}), **nearest}
        return {ident: pos for ident, mob in entities.items()
                if mob.get("name") == self.goal and (pos := position(mob.get("pos")))
                and math.dist(snap.pos, pos) <= (24 if self.goal == "ghast" else 14)
                and self.probe.inside(snap, pos, 2)}

    def active(self, snap):
        return self.scope == snap.scope and self.damage_serial is not None and not self.retreating

    def engagement_danger(self, snap, ident):
        protected_burn = self.goal == "blaze" and any(
            effect.get("name") == "fire_resistance" and effect.get("duration_s", 0) > 0
            for effect in snap.status.get("effects", ()))
        return danger(snap, self.probe, ignore=ident, protected_burn=protected_burn)

    def interrupted_by(self, snap, *, waiting_for_damage=False):
        if reason := self.engagement_danger(snap, self.target):
            return reason
        if snap.status.get("health", 0) <= 10:
            return "受伤"
        if snap.danger != self.damage_serial:
            attributed = self.observer.damage_from(snap, self.damage_serial, self.target)
            if attributed is False or (attributed is None and not waiting_for_damage):
                return "受伤"
        return None

    def can_continue(self, snap, action, *, in_flight=False):
        if self.target != action.target_entity or not self.active(snap):
            return False
        if self.interrupted_by(snap, waiting_for_damage=in_flight):
            return False
        if action.verify == "ghast_deflect":
            if in_flight:
                return True
            flight = self.ghast_flight(snap, shooter=self.target)
            return bool(flight and flight.ident == action.projectile and flight.aim)
        if action.verify == "ghast_aim":
            return self.target in self.targets(snap)
        if self.timed_defense(snap) or self.clock() < self.bow_moving_until:
            return False
        if in_flight and action.verify == "target_attack":
            distance = self.target_distance(snap, self.target, self.targets(snap).get(self.target))
            if (self.goal in MELEE_MOBS and distance is not None and distance < MELEE_SPACING[self.goal] - 0.15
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
                and (action.verify == "target_attack" or not unsafe_destination(snap, action.evidence, ignore=self.target)))

    async def engage(self, snap, inventory):
        if snap.hostiles_at is None or not self.equipped(snap, inventory):
            self.damage_serial = None
            return None
        targets = self.targets(snap)
        if self.goal == "ghast" and snap.ghast_kill:
            _, ident, projectile, point = snap.ghast_kill
            if ident == self.target and projectile in self.reflected:
                self.kill = self.clock(), ident, point, True, snap.scope
                return None
        if self.target is not None and self.target not in targets:
            if self.goal == "ghast" and self.reflected:
                self.kill = self.clock(), self.target, None, False, snap.scope
                return None
            if self.swing and math.dist(snap.pos, self.swing) <= 5:
                self.kill = self.clock(), self.target, self.swing, False, snap.scope
                return None
            self.clear_target()
        if not self.active(snap):
            minimum = 16 if self.goal in NETHER_MOBS else 14
            if snap.status.get("health", 0) < minimum:
                return None
        if not snap.status.get("on_ground") or snap.status.get("in_water") or snap.status.get("submerged"):
            return None
        choices = [self.target] if self.target is not None else sorted(
            targets, key=lambda ident: (math.dist(snap.pos, targets[ident]), ident))
        for ident in choices:
            if self.engagement_danger(snap, ident):
                continue
            if self.goal == "ghast":
                return await self.engage_ghast(snap, ident, targets[ident])
            target = targets[ident]
            action = await self.engagement_step(snap, ident, target)
            if action is not None:
                if self.target != ident or self.damage_serial is None:
                    self.damage_serial = snap.danger
                self.target = ident
                offhand = inventory.get("offhand") or snap.status.get("offhand") or {}
                if (self.goal in {"skeleton", "blaze"} and offhand.get("name") != "shield"
                        and count_items(inventory)["shield"]):
                    equip = Action("equip", {"item": "shield", "slot": "off-hand"}, "接战前把盾牌装备到副手",
                                   "offhand", "shield", evidence=cell(snap.pos), target_entity=ident)
                    if not self.probe.deferred(equip.name, action_key(equip)):
                        return equip
                return action
            if (self.target == ident and self.clock() >= self.next_swing
                    and (self.goal not in MELEE_MOBS or math.dist(snap.pos, target) > ATTACK_REACH + 0.8)):
                self.clear_target()
        return None

    async def engage_ghast(self, snap, ident, target):
        if not self.active(snap):
            if not (await self.probe.floor_check(snap, cell(snap.pos))).safe:
                return None
            self.drop_ids.update(entity.get("id") for entity in await self.probe.dropped_items(snap, radius=28))
            self.target, self.damage_serial = ident, snap.danger
        flight = self.ghast_flight(snap, shooter=ident)
        if flight and flight.aim and flight.ident not in self.reflected and self.deflect_tried != (flight.ident, flight.at):
            yaw, pitch = flight.aim
            return Action("control", {"yaw": yaw, "pitch": pitch, "hit": True, "wait": False, "ms": 50},
                          "朝恶魂方向回击火球", "ghast_deflect", target_entity=ident, projectile=flight.ident)
        # A crosshair opportunity may arrive just before contact. Keep the line only
        # while there is still room to sidestep if the native ray can't select the ball.
        if flight and flight.distance <= (3.3 if flight.aligned else 5.7):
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

    def reflection_receipt(self, action, snap, response):
        projectile = action.projectile
        if self.scope != snap.scope or self.target != action.target_entity or projectile is None:
            return False
        flight = self.ghast_flight(snap, shooter=self.target)
        self.deflect_tried = projectile, flight.at if flight else snap.at
        if not any((hit.get("entity") or {}).get("id") == projectile
                   and hit["entity"].get("name") == "fireball" for hit in response.get("hits", ())):
            return False
        self.reflected.add(projectile)
        return True

    async def engagement_step(self, snap, ident, target):
        origin = cell(snap.pos)
        distance = self.target_distance(snap, ident, target)
        scanned_distance = math.dist(snap.pos, target)
        spacing = MELEE_SPACING.get(self.goal, 0)
        steps = []
        backsteps = []
        has_exit = False
        points = [(origin[0] + dx, origin[1] + dy, origin[2] + dz)
                  for dx, dz in CARDINAL for dy in (0, 1, -1)]
        points = [point for point in points if not unsafe_destination(snap, point, ignore=ident)]
        movements = await asyncio.gather(*(self.probe.evade_args(snap, point) for point in points))
        for point, args in zip(points, movements):
            if not args:
                continue
            next_distance = math.dist(stand_position(point), target)
            has_exit |= next_distance > max(distance, scanned_distance) + 0.2
            if (distance < spacing - 0.15
                    and next_distance > max(distance + 0.38, scanned_distance + 0.2)):
                backsteps.append((next_distance < spacing, abs(next_distance - 2.95), point, args))
            if (point not in self.attack_stands and (next_distance >= spacing - 0.2 or distance > ATTACK_REACH + 0.3)
                    and (next_distance < distance - 0.2
                         or (origin in self.attack_stands and next_distance < ATTACK_REACH))):
                steps.append((next_distance < spacing - 0.2, abs(next_distance - 2.95) if spacing else next_distance,
                              point, args))
        if not has_exit:
            return None
        if backsteps:
            _, _, point, args = min(backsteps, key=lambda step: step[:3])
            return Action("control", args, "后撤一步拉开近战距离", "evade",
                          evidence=point, target_entity=ident)
        if distance < ATTACK_REACH and origin not in self.attack_stands:
            if self.clock() < self.next_swing:
                return None
            self.drop_ids.update(entity.get("id") for entity in await self.probe.dropped_items(snap))
            self.out_of_reach = None
            return Action("attack", {"entity_id": ident, "chase": False, "feedback": True,
                                     "stop_on": [], **self.attack_limit(snap, ident, target)},
                          "原地攻击指定目标", "target_attack", evidence=origin, target_entity=ident)
        if steps:
            _, _, point, args = min(steps, key=lambda step: step[:3])
            return Action("control", args, "沿已核对落脚点接近目标", "evade",
                          evidence=point, target_entity=ident)
        return None

    def attack_receipt(self, action, snap, response):
        if self.scope != snap.scope or self.target != action.target_entity:
            return
        if response.get("stop_reason") == "blocked_by_wall":
            self.attack_stands.add(cell(snap.pos))
        hits = [hit for hit in response.get("hit_log", ()) if hit.get("entity_id") == self.target
                and hit.get("dist", math.inf) < 3.2 and hit.get("occluded") is not True]
        if hits and (point := position(hits[-1].get("target_pos"))):
            self.swing = point
            interval = response.get("interval_ms", 1250)
            last_swing = hits[-1].get("t_ms", 0)
            self.next_swing = self.clock() + max(0, interval + last_swing - response.get("ms", 0)) / 1000
        if response.get("killed") is True:
            self.kill = self.clock(), self.target, self.swing, bool(self.swing), snap.scope

    async def kill_result(self, snap):
        started, _, point, has_receipt, scope = self.kill
        if scope != snap.scope or not has_receipt or not point:
            return "击杀待确认"
        drops = (await self.probe.dropped_items(snap, radius=28) if self.goal == "ghast"
                 else await self.probe.dropped_items(snap))
        for drop in item_drops(drops):
            if (drop.entity is not None and drop.entity not in self.drop_ids
                    and drop.name in MOB_DROPS[self.goal] and math.dist(drop.pos, point) <= 2.5):
                self.kill_drop = {"实体": drop.entity, "物品": drop.name, "坐标": drop.pos}
                return "目标完成"
        return "击杀待确认" if self.clock() - started >= 2 else None
