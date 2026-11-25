import asyncio
import math
import time
from collections import Counter, deque
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from .api import GameError

ARROW_PRESSURE_SECONDS = 4.5


def position(value):
    if (isinstance(value, (tuple, list)) and len(value) == 3
            and all(type(n) in (float, int) and math.isfinite(n) for n in value)):
        return tuple(value)
    return None


def cell(pos):
    return tuple(map(math.floor, pos))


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


def count_items(inventory):
    result = Counter()
    for item in inventory.get("items") or ():
        name, count = item.get("name"), item.get("count")
        if isinstance(name, str) and type(count) is int and count > 0:
            result[name] += count
    return result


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
        self._published = asyncio.Event()
        self._inventory = None
        self._session = None
        self.cursor = 0
        self.danger = 0
        self.deaths = 0
        self.error = None
        self.cooldown_until = 0
        self._hostiles = (None, 0, ())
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
        death = status.get("last_death") or {}
        scope = (self.api.session, status.get("server"), dimension_name(status.get("dimension")), death.get("t"))
        if previous and previous.scope == scope:
            health, old_health = status.get("health"), previous.status.get("health")
            if isinstance(health, (int, float)) and isinstance(old_health, (int, float)) and health < old_health:
                self.danger += 1
        revision = previous.revision + 1 if previous else 1
        now = self.clock()
        entity_scope, observed_at, hostiles = self._hostiles
        if entity_scope != scope or now - observed_at > 2:
            hostiles = ()
        shot = self._arrow_hit
        arrow_hit = shot[2] if shot and shot[0] == scope and now < shot[1] else None
        self.history.append(Snapshot(
            revision, now if stamp is None else stamp, scope,
            freshen(dict(status)), self.cursor, self.danger, self.deaths, hostiles, arrow_hit,
        ))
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
                self.error = error
                self.publish(status, stamp)
            held = status.get("held_controls") or {}
            delay = min(self.interval, 0.12) if "forward" in held.get("keys", ()) else self.interval
            try:
                async with asyncio.timeout(delay):
                    await self.wake_status.wait()
            except TimeoutError:
                pass
            self.wake_status.clear()

    async def entity_loop(self):
        while True:
            snap = self.latest
            if self.api.token and self.usable(snap):
                stamp = self.clock()
                try:
                    result = await self.api.observe("get_entities", {"radius": 14, "types": ["hostile"]})
                except GameError:
                    pass
                else:
                    latest = self.latest
                    if (self.usable(latest) and latest.scope == snap.scope
                            and self.clock() - stamp <= 2):
                        self._hostiles = (snap.scope, stamp, tuple(
                            freshen(entity) for entity in result.get("entities", ()) if isinstance(entity, dict)))
                        self.publish(latest.status, latest.at)
            await asyncio.sleep(self.interval)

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
            for event in batch.get("events", ()):
                seq = event.get("seq")
                if type(seq) is not int or seq <= self.cursor:
                    continue
                if event.get("type") in {"hurt", "death"}:
                    self.danger += 1
                if (event.get("type") == "hurt" and event.get("source") == "arrow"
                        and self.usable(snap := self.latest) and snap.scope[0] == session):
                    source = event.get("source_entity") or {}
                    self._arrow_hit = (snap.scope, self.clock() + ARROW_PRESSURE_SECONDS,
                                       (source.get("id"), snap.pos))
                if event.get("type") == "death":
                    self.deaths += 1
                    self._arrow_hit = None
                if event.get("type") == "death_loop":
                    self.cooldown_until = self.clock() + 300
                self.cursor = seq
            last_seq = batch.get("last_seq")
            if type(last_seq) is int:
                self.cursor = last_seq
            snap = self.latest
            if snap and snap.scope[0] == session and old_danger != self.danger:
                self.publish(snap.status, snap.at)
            await asyncio.sleep(0 if batch.get("has_more") else self.interval)
