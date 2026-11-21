"""Blackboard: the single place all modules read world state from.

The state module publishes a new snapshot every tick; read-only modules take a
reference-counted view so a snapshot is never overwritten while someone is
reading it.  Five slots form a small ring: publishing picks the oldest slot
that nobody is reading, so writers never block readers and readers never see a
half-updated world.
"""
from __future__ import annotations

import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import Any


SLOTS = 5
STALE_SECONDS = 2.0


@dataclass
class Snapshot:
    data: dict
    stamp: int
    published_at: float
    readers: int = 0

    @property
    def stale(self) -> bool:
        """A snapshot older than this should be refreshed before acting."""
        return (time.monotonic() - self.published_at) > STALE_SECONDS


class Blackboard:
    """Thread-safe snapshot ring plus a shared cache for probe results."""

    def __init__(self, slots: int = SLOTS):
        self._slots: list[Snapshot | None] = [None] * slots
        self._stamp = 0
        self._lock = threading.RLock()   # re-entrant: helpers call each other
        # Shared caches (state module owns writes; everyone may read).
        self.cache: dict[str, Any] = {
            "scanned": set(),          # cells already probed by the ore scanner
            "failed_targets": {},      # (kind, pos) -> (code, at)
            "known_stations": {},      # name -> [pos, ...]
            "known_drops": [],
        "urgent": None,
        "search_stage": 0,         # [{name, pos, dist}]
            "completed": set(),        # finished objective ids
            "loop_history": [],        # recent (action, error) for loop detection
        }

    # ---- snapshot ring ---------------------------------------------------

    def publish(self, data: dict) -> Snapshot:
        """Publish an immutable copy of the world. Never blocks on readers."""
        with self._lock:
            self._stamp += 1
            snap = Snapshot(data=deepcopy(data), stamp=self._stamp,
                            published_at=time.monotonic())
            slot = self._pick_slot_locked()
            self._slots[slot] = snap
            return snap

    def _pick_slot_locked(self) -> int:
        free = [i for i, slot in enumerate(self._slots)
                if slot is None or slot.readers == 0]
        if not free:
            # Every snapshot is being read right now: reuse the oldest anyway so
            # the writer never deadlocks.  Readers keep their own copy of the
            # data object, so they still see a consistent world.
            return min(range(len(self._slots)),
                       key=lambda i: self._slots[i].stamp)
        # Prefer empty slots, then the oldest snapshot.
        empty = [i for i in free if self._slots[i] is None]
        if empty:
            return empty[0]
        return min(free, key=lambda i: self._slots[i].stamp)

    def release(self, snap: Snapshot | None) -> None:
        if snap is None:
            return
        with self._lock:
            snap.readers = max(0, snap.readers - 1)

    def stamp(self) -> int:
        with self._lock:
            return self._stamp

    # ---- caches ----------------------------------------------------------

    def remember_scan(self, cell) -> None:
        with self._lock:
            self.cache["scanned"].add(tuple(cell))

    def scanned(self, cell) -> bool:
        with self._lock:
            return tuple(cell) in self.cache["scanned"]

    def clear_scans(self) -> None:
        """Called when the goal changes: old probes are no longer useful."""
        with self._lock:
            self.cache["scanned"].clear()

    def remember_failure(self, kind: str, pos, code: str) -> None:
        with self._lock:
            self.cache["failed_targets"][(kind, tuple(pos))] = (code, time.monotonic())

    def failure(self, kind: str, pos) -> str | None:
        """A failure younger than its TTL.

        Empty lookups keep their 60s backoff, but "find_blocks returned
        nothing" needs a longer rest than a single bad dig or the loop re-asks
        every tick.
        """
        with self._lock:
            entry = self.cache["failed_targets"].get((kind, tuple(pos)))
            if entry is None:
                return None
            code, when = entry
            ttl = 120 if code == "empty" else 60
            if time.monotonic() - when > ttl:
                self.cache["failed_targets"].pop((kind, tuple(pos)), None)
                return None
            return code

    def remember_drops(self, blocks, keep=None) -> None:
        """Merge scan hits into the drop cache.

        Deduplicated by position and ordered with the task first: blocks whose
        name is in ``keep`` (the material the current route needs) always rank
        above everything else, then bottom-up so a tree trunk is chopped from
        its lowest log.  Without the keep term a busy radius pushed the route
        target out of the (then 32-slot) cache - the "weird blocks crowd out
        the important ones" problem.
        """
        wanted = set(keep or ())
        with self._lock:
            merged = {}
            for block in list(blocks) + list(self.cache["known_drops"]):
                pos = block.get("pos")
                if not pos or len(pos) != 3:
                    continue
                merged[tuple(int(v) for v in pos)] = block

            def rank(block):
                name = str(block.get("name") or "")
                task_first = 0 if name in wanted else 1
                return (task_first, block["pos"][1], block.get("dist") or 99)

            ordered = sorted(merged.values(), key=rank)
            self.cache["known_drops"] = ordered[:64]

    def forget_drop(self, pos) -> None:
        """Drop a remembered hit that is already gone (air / already dug)."""
        if not pos or len(pos) != 3:
            return
        key = tuple(int(v) for v in pos)
        with self._lock:
            self.cache["known_drops"] = [
                b for b in self.cache["known_drops"]
                if tuple(b.get("pos") or ()) != key]

    def drops(self) -> list:
        with self._lock:
            return list(self.cache["known_drops"])

    def next_search_radius(self, radius: int) -> int:
        """Remember how far the last search reached so the next one widens."""
        with self._lock:
            stage = int(self.cache.get("search_stage") or 0)
            self.cache["search_stage"] = stage + 1
            return radius

    def search_stage(self) -> int:
        with self._lock:
            return int(self.cache.get("search_stage") or 0)

    def scan_generation(self) -> int:
        """Monotonic world generation: scans from an older one are ignored."""
        with self._lock:
            return int(self.cache.get("scan_gen") or 0)

    def bump_generation(self) -> int:
        """Called on respawn / dimension change: invalidate every old scan."""
        with self._lock:
            gen = int(self.cache.get("scan_gen") or 0) + 1
            self.cache["scan_gen"] = gen
            self.cache["scanned"].clear()
            self.cache["known_drops"] = []
            return gen

    def reset_for_new_position(self) -> None:
        """Drop every cache that only made sense around the old position.

        After a big move (death, long walk) the scan cells, remembered drops
        and station list describe another part of the world; keeping them is
        what made the loop dig at coordinates 300 blocks behind it.
        """
        # Review #3: bump the generation so any in-flight sweep result is
        # discarded instead of resurrecting blocks from the old position.
        self.bump_generation()
        with self._lock:
            self.cache["scanned"].clear()
            self.cache["failed_targets"].clear()
            self.cache["known_drops"] = []
            self.cache["known_stations"] = {}
            self.cache["loop_history"] = []

    def set_urgent(self, threat) -> None:
        """Safety thread flags an immediate threat; the loop preempts on it."""
        with self._lock:
            self.cache["urgent"] = threat

    def pop_urgent(self):
        with self._lock:
            threat = self.cache.get("urgent")
            self.cache["urgent"] = None
            return threat

    def urgent(self):
        with self._lock:
            return self.cache.get("urgent")

    # ---- tool-block stations (crafting table / furnace / chest) -----------
    # A placed station stays valid until it is dug or the board is reset; a
    # scan only ADDS to the list.  The old overwrite dropped the table the bot
    # had placed itself as soon as it walked out of scan range ("no crafting
    # table within 32 blocks" right after crafting one).

    from .stations import (ALL_REMEMBERED as STATION_NAMES,
                           USABLE_DIST as STATION_USABLE_DIST)
    STATION_LIMIT = 12

    def remember_station(self, name: str, pos) -> None:
        if name not in self.STATION_NAMES:
            return
        if not (isinstance(pos, (list, tuple)) and len(pos) == 3):
            return
        cell = [int(v) for v in pos]
        with self._lock:
            entries = list(self.cache["known_stations"].get(name) or [])
            cells = []
            for entry in entries:
                epos = entry.get("pos") if isinstance(entry, dict) else entry
                if not (isinstance(epos, (list, tuple)) and len(epos) == 3):
                    continue
                if [int(v) for v in epos] == cell:
                    return
                cells.append(epos)
            cells.append(cell)
            self.cache["known_stations"][name] = cells[-self.STATION_LIMIT:]

    def forget_station(self, name: str, pos) -> None:
        if name not in self.STATION_NAMES:
            return
        if not (isinstance(pos, (list, tuple)) and len(pos) == 3):
            return
        cell = [int(v) for v in pos]
        with self._lock:
            kept = []
            for entry in self.cache["known_stations"].get(name) or []:
                epos = entry.get("pos") if isinstance(entry, dict) else entry
                if (isinstance(epos, (list, tuple)) and len(epos) == 3
                        and [int(v) for v in epos] == cell):
                    continue
                kept.append(entry)
            self.cache["known_stations"][name] = kept

    def forget_all_stations(self, name: str | None = None) -> None:
        with self._lock:
            if name is None:
                self.cache["known_stations"] = {}
            else:
                self.cache["known_stations"].pop(name, None)

    def nearest_station(self, name: str, pos):
        """Closest remembered station -> (pos, dist) or (None, None)."""
        if not (isinstance(pos, (list, tuple)) and len(pos) == 3):
            return None, None
        best, best_d = None, None
        for entry in self.cache["known_stations"].get(name) or []:
            epos = entry.get("pos") if isinstance(entry, dict) else entry
            if not (isinstance(epos, (list, tuple)) and len(epos) == 3):
                continue
            d = (((epos[0] - pos[0]) ** 2 + (epos[1] - pos[1]) ** 2
                  + (epos[2] - pos[2]) ** 2) ** 0.5)
            if best_d is None or d < best_d:
                best, best_d = [int(v) for v in epos], d
        return best, best_d

    def usable_station(self, name: str, pos, max_dist: float | None = None):
        """Nearest station close enough to be worth walking to."""
        limit = self.STATION_USABLE_DIST if max_dist is None else max_dist
        cell, dist = self.nearest_station(name, pos)
        if cell is None or dist is None or dist > limit:
            return None, dist
        return cell, dist

    def set_stations(self, stations) -> None:
        """Merge a world scan into the remembered stations (never drop old)."""
        for name, entries in (stations or {}).items():
            if name not in self.STATION_NAMES:
                continue
            for entry in entries or []:
                pos = entry.get("pos") if isinstance(entry, dict) else entry
                self.remember_station(name, pos)

    def stations(self) -> dict:
        with self._lock:
            return dict(self.cache["known_stations"])

    def remember_loop(self, action, error_code) -> None:
        with self._lock:
            history = self.cache["loop_history"]
            history.append((action, error_code))
            del history[:-20]

    def loop_history(self) -> list:
        with self._lock:
            return list(self.cache["loop_history"])

    def read_latest(self) -> Snapshot | None:
        with self._lock:
            latest = None
            for snap in self._slots:
                if snap is not None and (latest is None or snap.stamp > latest.stamp):
                    latest = snap
            if latest is not None:
                latest.readers += 1
            return latest

    def reset_search_stage(self) -> None:
        with self._lock:
            self.cache["search_stage"] = 0


