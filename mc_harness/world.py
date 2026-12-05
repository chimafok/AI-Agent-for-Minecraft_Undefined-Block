import asyncio
import math
import time
from collections import deque
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Mapping

from .api import GameError
from .inventory import count_items as count_items

ARROW_PRESSURE_SECONDS = 4.5
ARCHERS = {"skeleton", "stray", "bogged", "pillager", "parched"}
HOSTILE_SCAN_TYPES = ["hostile", "ghast", "phantom", "hoglin", "magma_cube", "slime", "shulker", "shulker_bullet"]
ARROW_FLIGHT_MAX_AGE = 0.70
LOW_FLOOR_HEIGHTS = {"soul_sand": 0.875}
RANGED_TIMING_MAX_AGE = 8.0


def position(value):
    if (isinstance(value, (tuple, list)) and len(value) == 3
            and all(type(n) in (float, int) and math.isfinite(n) for n in value)):
        return tuple(value)
    return None


def cell(pos):
    return tuple(map(math.floor, pos))


def low_floor_landing(pos, stand, floor):
    height = LOW_FLOOR_HEIGHTS.get(floor)
    return (pos is not None and height is not None and cell(pos)[::2] == stand[::2]
            and abs(pos[1] - (stand[1] - 1 + height)) <= 0.06)


def status_cell(status, pos=None):
    pos = position(status.get("pos")) if pos is None else pos
    if pos is None:
        return None
    feet = cell(pos)
    if status.get("on_ground") is True and (floor := status.get("low_floor")):
        x, y, z = feet
        stand = (x, y + 1, z)
        if low_floor_landing(pos, stand, floor):
            return stand
    return feet


def stand_cell(snap):
    return status_cell(getattr(snap, "status", {}), snap.pos)


def recorded_stand(before):
    if stand := before.get("stand"):
        return tuple(stand)
    return status_cell(before)


def stand_position(point):
    x, y, z = point
    return x + 0.5, y, z + 0.5


def dimension_name(name):
    return {"the_nether": "nether", "the_end": "end"}.get(name, name)


def freshen(value):
    if isinstance(value, dict):
        return MappingProxyType({key: freshen(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(map(freshen, value))
    return value


@dataclass(frozen=True)
class BowTiming:
    updated_at: float
    draw_at: float | None = None
    fired_at: float | None = None
    interval: float | None = None
    draw_duration: float = 0.95


@dataclass(frozen=True)
class BlazeVolley:
    updated_at: float
    charged_at: float | None = None
    fired_at: float | None = None
    shots: int = 0


@dataclass(frozen=True)
class GhastFlight:
    at: float
    ident: int
    shooter: int
    point: tuple
    direction: tuple
    distance: float
    aim: tuple | None
    aligned: bool


@dataclass(frozen=True)
class Snapshot:
    revision: int
    at: float
    scope: tuple
    status: Mapping
    cursor: int
    danger: int
    deaths: int
    hostiles: tuple = ()
    arrow_hit: tuple | None = None
    hostiles_at: float | None = None
    arrows: tuple = ()
    bows: Mapping = field(default_factory=dict)
    blazes: Mapping = field(default_factory=dict)
    ghast_flights: tuple = ()
    ghast_kill: tuple | None = None
    defeated: Mapping = field(default_factory=dict)
    hostile_scan_radius: float = 0
    shulker_bullets: tuple = ()

    @property
    def ready(self):
        return self.status.get("ready") is True and self.status.get("alive") is True

    @property
    def pos(self):
        return position(self.status.get("pos"))


class Observer:
    def __init__(self, api, *, interval=0.5, clock=time.monotonic):
        self.api = api
        self.interval = interval
        self.clock = clock
        self.history = deque(maxlen=5)
        self.changed = asyncio.Event()
        self.wake_status = asyncio.Event()
        self.wake_events = asyncio.Event()
        self.combat_polling = False
        self.hostile_radius = 14
        self.retreat_radius = 0
        self.ranged_watch = False
        self._published = asyncio.Event()
        self._inventory = None
        self._session = None
        self.cursor = 0
        self.danger = 0
        self.deaths = 0
        self.error = None
        self.cooldown_until = 0
        self._hostiles = (None, 0, ())
        self._hostile_scan_radius = 0
        self._arrows = {}
        self._bows = {}
        self._blazes = {}
        self._ghast_flights = {}
        self._ghast_kill = None
        self._defeated = {}
        self._arrow_hit = None

    @property
    def latest(self):
        return self.history[-1] if self.history else None

    def usable(self, snap):
        return (snap is not None and snap.ready and snap.pos is not None
                and snap.scope[0] == self.api.session and self.clock() - snap.at <= 2)

    async def inventory(self, snap):
        cached = self._inventory
        if cached is not None:
            scope, observed_at, inventory = cached
            if scope == snap.scope and self.clock() - observed_at < self.interval:
                return inventory
        inventory = await self.api.observe("inventory")
        latest = self.latest
        if latest and latest.scope == snap.scope and snap.scope[0] == self.api.session:
            self._inventory = snap.scope, self.clock(), inventory
        return inventory

    def invalidate_inventory(self):
        self._inventory = None

    def poll_combat(self, enabled):
        if enabled != self.combat_polling:
            self.combat_polling = enabled
            self.wake_status.set()

    async def status_after(self, scope, observed_after):
        try:
            async with asyncio.timeout(1.2):
                while True:
                    snap = self.latest
                    if snap and snap.scope != scope:
                        return {}
                    if self.usable(snap) and snap.at >= observed_after:
                        return snap.status
                    self.wake_status.set()
                    await self._published.wait()
        except TimeoutError:
            return {}

    async def wait_until_unsafe(self, scope, serial, unsafe):
        while True:
            snap = self.latest
            if not self.usable(snap) or snap.scope != scope or self.danger != serial or unsafe(snap):
                return
            await self._published.wait()

    def publish(self, status, stamp=None):
        previous = self.latest
        now = self.clock()
        death = status.get("last_death") or {}
        scope = (self.api.session, status.get("server"), dimension_name(status.get("dimension")), death.get("t"))
        if previous and previous.scope == scope:
            health, old_health = status.get("health"), previous.status.get("health")
            if isinstance(health, (int, float)) and isinstance(old_health, (int, float)) and health < old_health:
                self.danger += 1
        revision = previous.revision + 1 if previous else 1
        entity_scope, observed_at, hostiles = self._hostiles
        if entity_scope != scope or now - observed_at > 2:
            hostiles = ()
            observed_at = None
        bullets = tuple(entity for entity in hostiles if entity.get("name") == "shulker_bullet")
        if bullets:
            hostiles = tuple(entity for entity in hostiles if entity.get("name") != "shulker_bullet")
        shot = self._arrow_hit
        arrow_hit = shot[2] if shot and shot[0] == scope and now < shot[1] else None
        self._arrows = {ident: flight for ident, flight in self._arrows.items()
                        if flight[0] == scope and now - flight[1] <= ARROW_FLIGHT_MAX_AGE}
        if previous and previous.scope != scope:
            self._bows.clear()
            self._blazes.clear()
            self._ghast_flights.clear()
            self._ghast_kill = None
        self._bows = {ident: bow for ident, bow in self._bows.items() if now - bow.updated_at <= RANGED_TIMING_MAX_AGE}
        self._blazes = {ident: volley for ident, volley in self._blazes.items()
                        if now - volley.updated_at <= RANGED_TIMING_MAX_AGE}
        self._ghast_flights = {ident: flight for ident, flight in self._ghast_flights.items()
                               if now - flight.at <= 0.22}
        if self._ghast_kill and now - self._ghast_kill[0] > 3:
            self._ghast_kill = None
        self._defeated = {ident: (space, at, point) for ident, (space, at, point) in self._defeated.items()
                          if space == scope and now - at <= 3}
        self.history.append(Snapshot(
            revision, now if stamp is None else stamp, scope,
            freshen(dict(status)), self.cursor, self.danger, self.deaths, hostiles, arrow_hit, observed_at,
            tuple((ident, at, point, velocity) for ident, (_, at, point, velocity) in self._arrows.items()),
            MappingProxyType(dict(self._bows)),
            MappingProxyType(dict(self._blazes)),
            tuple(self._ghast_flights.values()), self._ghast_kill,
            MappingProxyType({ident: (at, point) for ident, (_, at, point) in self._defeated.items()}),
            self._hostile_scan_radius if observed_at is not None else 0,
            bullets,
        ))
        nearest = status.get("nearest_hostile") or {}
        shooters = ARCHERS | {"blaze", "ghast"}
        watch = nearest.get("name") in shooters or any(mob.get("name") in shooters for mob in hostiles)
        if watch != self.ranged_watch:
            self.ranged_watch = watch
            self.wake_events.set()
        self.changed.set()
        published, self._published = self._published, asyncio.Event()
        published.set()

    async def status_loop(self):
        while True:
            session = self.api.session
            if not self.api.token:
                await asyncio.sleep(self.interval)
                continue
            stamp = self.clock()
            try:
                status = await self.api.observe("status")
                error = None
            except GameError as exc:
                status, error = {}, exc.code
            if session == self.api.session and self.api.token:
                status = await self.check_low_floor(status)
            if session == self.api.session and self.api.token:
                self.error = error
                self.publish(status, stamp)
            held = status.get("held_controls") or {}
            delay = self.interval
            if self.combat_polling or "forward" in held.get("keys", ()):
                delay = min(delay, 0.09 if self.combat_polling else 0.12)
            try:
                async with asyncio.timeout(delay):
                    await self.wake_status.wait()
            except TimeoutError:
                pass
            self.wake_status.clear()

    async def check_low_floor(self, status):
        pos = position(status.get("pos"))
        if (pos is None or status.get("on_ground") is not True or status.get("in_vehicle")
                or status.get("in_water") or status.get("submerged") or status.get("in_lava")):
            return status
        x, y, z = cell(pos)
        if not any(abs(pos[1] - y - height) <= 0.06 for height in LOW_FLOOR_HEIGHTS.values()):
            return status
        try:
            async with asyncio.timeout(self.interval):
                block = await self.api.observe("get_block", {"pos": [x, y, z]})
        except (GameError, TimeoutError):
            return status
        name = block.get("name")
        if low_floor_landing(pos, (x, y + 1, z), name):
            return {**status, "low_floor": name}
        return status

    async def refresh_hostiles(self, snap):
        stamp = self.clock()
        radius = max(self.hostile_radius, self.retreat_radius)
        try:
            # Names supplement the minecraft-data hostile classification.
            result = await self.api.observe("get_entities", {"radius": radius, "types": HOSTILE_SCAN_TYPES})
        except GameError:
            return
        latest = self.latest
        if (self.usable(latest) and latest.scope == snap.scope and self.clock() - stamp <= 2
                and isinstance(result.get("entities"), (list, tuple))
                and (latest.hostiles_at is None or latest.hostiles_at <= stamp)):
            self._hostiles = (snap.scope, stamp, tuple(
                freshen(entity) for entity in result["entities"] if isinstance(entity, dict)))
            self._hostile_scan_radius = radius
            self.publish(latest.status, latest.at)

    async def entity_loop(self):
        while True:
            snap = self.latest
            if self.api.token and self.usable(snap):
                await self.refresh_hostiles(snap)
            fast = self.combat_polling or (self.latest and self.latest.shulker_bullets)
            await asyncio.sleep(min(self.interval, 0.18) if fast else self.interval)

    def track_arrow(self, event, snap):
        ident = event.get("id")
        if type(ident) is not int:
            return False
        if event["type"] == "arrow_gone":
            return self._arrows.pop(ident, None) is not None
        stamp = event.get("t")
        point = position(event.get("pos"))
        velocity = position(event.get("velocity"))
        if not (self.usable(snap) and type(stamp) in (int, float) and math.isfinite(stamp) and point and velocity):
            return False
        age = max(0, time.time() - stamp / 1000)
        if age > ARROW_FLIGHT_MAX_AGE:
            return False
        self._arrows[ident] = snap.scope, self.clock() - age, point, velocity
        return True

    def ranged_at(self, event, snap):
        stamp = event.get("t")
        if not self.usable(snap) or type(stamp) not in (int, float) or not math.isfinite(stamp):
            return None
        age = max(0, time.time() - stamp / 1000)
        return self.clock() - age if age <= RANGED_TIMING_MAX_AGE else None

    def track_bow(self, event, snap):
        kind = event["type"]
        ident = event.get("shooter" if kind == "arrow_flight" else "id")
        if type(ident) is not int:
            return False
        if kind == "bow_gone":
            return self._bows.pop(ident, None) is not None
        if (at := self.ranged_at(event, snap)) is None:
            return False
        bow = self._bows.get(ident, BowTiming(at))
        if kind == "bow_draw":
            drawing = event.get("drawing") is True
            if drawing == (bow.draw_at is not None):
                return False
            self._bows[ident] = replace(bow, updated_at=at, draw_at=at if drawing else None)
            return True
        gap = at - bow.fired_at if bow.fired_at is not None else None
        if gap is not None and gap < 0.2:
            return False
        interval = gap if gap is not None and 1.5 <= gap <= 5.5 else bow.interval
        charge = at - bow.draw_at if bow.draw_at is not None else 0
        duration = charge if 0.75 <= charge <= 1.5 else bow.draw_duration
        self._bows[ident] = BowTiming(at, fired_at=at, interval=interval, draw_duration=duration)
        return True

    def track_blaze(self, event, snap):
        ident = event.get("id")
        if type(ident) is not int:
            return False
        kind = event["type"]
        if kind == "blaze_gone":
            return self._blazes.pop(ident, None) is not None
        if (at := self.ranged_at(event, snap)) is None:
            return False
        volley = self._blazes.get(ident, BlazeVolley(at))
        if kind == "blaze_charge":
            if event.get("charging") is True:
                self._blazes[ident] = BlazeVolley(at, charged_at=at)
            elif volley.charged_at is not None:
                self._blazes[ident] = replace(volley, updated_at=at, charged_at=None)
            else:
                return False
        else:
            gap = at - volley.fired_at if volley.fired_at is not None else None
            if gap is not None and gap < 0.12:
                return False
            shots = min(3, volley.shots + 1) if gap is not None and gap <= 0.8 else 1
            self._blazes[ident] = BlazeVolley(at, volley.charged_at, fired_at=at, shots=shots)
        return True

    def track_ghast(self, event, snap):
        ident = event.get("id")
        kind = event["type"]
        if type(ident) is not int:
            return False
        if kind == "ghast_flight_gone":
            return self._ghast_flights.pop(ident, None) is not None
        at = self.ranged_at(event, snap)
        point = position(event.get("pos"))
        if at is None or not point:
            return False
        if kind == "ghast_reflection_kill":
            projectile = event.get("projectile")
            if type(projectile) is not int:
                return False
            self._ghast_kill = at, ident, projectile, point
            return True
        direction = position(event.get("direction"))
        distance = event.get("distance")
        shooter = event.get("shooter")
        if not direction or type(shooter) is not int or type(distance) not in (float, int) or not 0 <= distance <= 7:
            return False
        aim = event.get("aim")
        aim = tuple(aim) if (isinstance(aim, list) and len(aim) == 2
                             and all(type(v) in (float, int) and math.isfinite(v) for v in aim)) else None
        self._ghast_flights[ident] = GhastFlight(at, ident, shooter, point, direction, distance, aim,
                                                event.get("aligned") is True)
        return True

    async def event_loop(self):
        while True:
            session = self.api.session
            if self._session != session:
                self._session, self.cursor = session, 0
            if not self.api.token:
                await asyncio.sleep(self.interval)
                continue
            try:
                batch = await self.api.observe("events", {"since": self.cursor, "limit": 50})
            except GameError:
                await asyncio.sleep(self.interval)
                continue
            if session != self.api.session or not self.api.token:
                continue
            old_danger = self.danger
            ranged_changed = False
            for event in batch.get("events", ()):
                seq = event.get("seq")
                if type(seq) is not int or seq <= self.cursor:
                    continue
                if event.get("type") in {"hurt", "death"}:
                    self.danger += 1
                if (event.get("type") == "hurt" and event.get("source") == "arrow"
                        and self.usable(snap := self.latest) and snap.scope[0] == session):
                    source = event.get("source_entity") or {}
                    now = self.clock()
                    self._arrow_hit = (snap.scope, now + ARROW_PRESSURE_SECONDS, (source.get("id"), snap.pos))
                if event.get("type") == "death":
                    self.deaths += 1
                    self._arrow_hit = None
                if event.get("type") in {"death", "disconnected"}:
                    ranged_changed |= bool(self._arrows or self._bows or self._blazes or self._ghast_flights or self._ghast_kill)
                    self._arrows.clear()
                    self._bows.clear()
                    self._blazes.clear()
                    self._ghast_flights.clear()
                    self._ghast_kill = None
                if event.get("type") in {"arrow_flight", "arrow_gone"}:
                    ranged_changed |= self.track_arrow(event, self.latest)
                if event.get("type") in {"arrow_flight", "bow_draw", "bow_gone"}:
                    ranged_changed |= self.track_bow(event, self.latest)
                if event.get("type") in {"blaze_charge", "blaze_fireball", "blaze_gone"}:
                    ranged_changed |= self.track_blaze(event, self.latest)
                if event.get("type") in {"ghast_flight", "ghast_flight_gone", "ghast_reflection_kill"}:
                    ranged_changed |= self.track_ghast(event, self.latest)
                if event.get("type") == "target_defeated":
                    current = self.latest
                    if (type(ident := event.get("id")) is int and (point := position(event.get("pos")))
                            and (at := self.ranged_at(event, current)) is not None):
                        self._defeated[ident] = current.scope, at, point
                        ranged_changed = True
                if event.get("type") == "death_loop":
                    self.cooldown_until = self.clock() + 300
                self.cursor = seq
            last_seq = batch.get("last_seq")
            if type(last_seq) is int:
                self.cursor = last_seq
            snap = self.latest
            if snap and snap.scope[0] == session and (old_danger != self.danger or ranged_changed):
                self.publish(snap.status, snap.at)
                if ranged_changed and (self._arrows or self._bows or self._blazes or self._ghast_flights):
                    self.wake_status.set()
            if batch.get("has_more"):
                continue
            delay = min(self.interval, 0.04 if self.ranged_watch else 0.12) if self.combat_polling or self.ranged_watch else self.interval
            try:
                async with asyncio.timeout(delay):
                    await self.wake_events.wait()
            except TimeoutError:
                pass
            self.wake_events.clear()
