"""Safety module: continuous threat scoring and preemption.

Runs every few hundred milliseconds from its own thread and produces a Threat.
A high threat asks the action lock to preempt the current action and hands
control to combat or navigation.  Scoring follows the design doc: distance,
mob type (all mobs, not just four), count, own health and gear, and half
weight when line of sight is blocked.
"""
from __future__ import annotations

import threading

from dataclasses import dataclass

from . import probe


# Full mob table: unknown mobs default to 15.
TYPE_SCORE = {
    "creeper": 40, "skeleton": 30, "stray": 30, "wither_skeleton": 35,
    "zombie": 20, "husk": 20, "drowned": 25, "zombie_villager": 20,
    "spider": 15, "cave_spider": 20, "silverfish": 15, "endermite": 15,
    "enderman": 25, "witch": 30, "pillager": 35, "vindicator": 40,
    "evoker": 45, "ravager": 50, "illusioner": 40, "vex": 25,
    "piglin_brute": 50, "zoglin": 45, "hoglin": 40, "piglin": 25,
    "blaze": 35, "ghast": 30, "magma_cube": 20, "slime": 15,
    "phantom": 25, "shulker": 30, "guardian": 25, "elder_guardian": 45,
    "warden": 100, "wither": 150,
    # The ender dragon is an objective, not a reason to flee: the end dimension
    # is fought, not escaped.  Score it as background pressure only.
    "ender_dragon": 0,
}

# Passive or neutral mobs we must not anger by accident (sweep attacks).
NEUTRAL = {"piglin", "zombified_piglin", "enderman", "iron_golem",
           "bee", "panda", "polar_bear", "wolf", "llama"}


@dataclass
class Threat:
    level: str = "none"          # none | low | mid | high
    score: float = 0.0
    code: str = "continue"       # continue | observe | fight | flee | retreat
    mob: dict | None = None
    count: int = 0
    reason: str = ""


def _has_weapon(counts: dict) -> bool:
    return any(counts.get(name) for name in
               ("netherite_sword", "diamond_sword", "iron_sword", "stone_sword",
                "wooden_sword", "netherite_axe", "diamond_axe", "iron_axe"))


def _sight_blocked(api, home, mob_pos) -> bool:
    if api is None or not mob_pos:
        return False
    try:
        return bool(probe.line_of_sight(api, home, mob_pos).get("blocked"))
    except Exception:
        return False


def _distance_factor(dist: float) -> float:
    """1.0 at melee range, dropping off with distance (multiplicative)."""
    if dist < 3:
        return 2.0
    if dist < 6:
        return 1.5
    if dist < 10:
        return 1.0
    if dist < 16:
        return 0.5
    return 0.2


def _count_factor(count: int) -> float:
    """More mobs multiply the pressure, but with diminishing returns."""
    if count <= 1:
        return 1.0
    if count <= 3:
        return 1.5
    if count <= 6:
        return 1.8
    return 2.2


def evaluate(snapshot, *, api=None, check_sight: bool = False) -> Threat:
    """Score nearby mobs as type x distance x count (multiplicative).

    The three factors combine by multiplication rather than addition: a single
    creeper in melee range must outweigh a dozen zombies on the horizon, and an
    additive count term used to turn far-away crowds into a false "high".
    """
    if snapshot is None:
        return Threat()
    world = snapshot.data
    status = world.get("status") or {}
    counts = (world.get("inventory") or {}).get("counts") or {}
    home = status.get("pos")
    health = status.get("health")
    health = health if isinstance(health, (int, float)) else 20
    armed = _has_weapon(counts)

    raw_entities = world.get("entities") or []
    if isinstance(raw_entities, dict):
        raw_entities = raw_entities.get("entities") or []
    hostiles = []
    for entity in raw_entities:
        if not isinstance(entity, dict):
            continue
        if entity.get("type") != "hostile" and entity.get("name") not in TYPE_SCORE:
            continue
        dist = entity.get("dist")
        dist = dist if isinstance(dist, (int, float)) else 99
        if dist > 16:
            continue
        hostiles.append(entity)
    if not hostiles:
        for event in (world.get("events") or {}).get("events") or []:
            if event.get("type") == "hurt":
                # Damage with nothing visible is usually fall/fire/suffocation,
                # not a fight: keep it a weak signal (10% of the old 45) so the
                # bot does not stop working over ambient damage.
                return Threat("low", 9, "observe", None, 0,
                              "took damage but no mob in sight")
        return Threat()

    # Danger per mob = species score x distance factor.
    per_mob = []
    for mob in hostiles:
        name = str(mob.get("name") or "unknown")
        dist = mob.get("dist")
        dist = dist if isinstance(dist, (int, float)) else 99
        danger = TYPE_SCORE.get(name, 15) * _distance_factor(dist)
        if health < 10:
            danger += 25          # low health raises every mob's danger
        if armed:
            danger *= 0.85        # a weapon softens the pressure a little
        if name == "enderman":
            danger *= 0.3         # never provoke an enderman
        if check_sight and home and _sight_blocked(api, home, mob.get("pos")):
            danger *= 0.6
        per_mob.append((danger, dist, mob))

    best = max(per_mob, key=lambda item: item[0])
    threat_score = best[0] * _count_factor(len(hostiles))
    level, code = _level(threat_score)
    nearest = min(hostiles, key=lambda m: m.get("dist") or 99)
    if nearest.get("name") == "creeper" and (nearest.get("dist") or 99) < 4:
        level, code = "high", "flee"
    reason = (f"{len(hostiles)} hostile(s), nearest {nearest.get('name')} at "
              f"{nearest.get('dist')} blocks")
    return Threat(level=level, score=threat_score, code=code, mob=nearest,
                  count=len(hostiles), reason=reason)


def _level(score: float):
    if score < 30:
        return "none", "continue"
    if score <= 60:
        return "mid", "observe"
    return "high", "fight"


def wants_flee(threat: Threat, snapshot, *, food_low: bool = False) -> bool:
    """Flee when badly wounded, outnumbered, or facing ranged/explosive mobs."""
    if threat.level != "high":
        return False
    status = (snapshot.data.get("status") or {}) if snapshot else {}
    health = status.get("health")
    health = health if isinstance(health, (int, float)) else 20
    name = str((threat.mob or {}).get("name") or "")
    if name in ("ender_dragon", "wither"):
        return False            # boss fights are the objective, do not flee
    explosive_or_ranged = name in ("creeper", "skeleton", "stray", "blaze",
                                   "witch", "ghast", "pillager", "evoker")
    if health < 10 and explosive_or_ranged:
        return True
    if threat.count > 3:
        return True
    return False


class SafetyMonitor(threading.Thread):
    """Continuous danger watch that can preempt whatever the loop is doing.

    The tick-level check only runs between actions, so a long dig or a walk
    into a creeper was invisible until it finished.  This thread polls the
    nearby entities every 0.5s and, on a high threat, records it and fires
    /stop to break the running action immediately.
    """

    def __init__(self, api, board, *, interval: float = 0.5, radius: int = 16,
                 lock=None):
        super().__init__(name="safety-monitor", daemon=True)
        self.api = api
        self.board = board
        self.lock = lock
        self.interval = interval
        self.radius = radius
        self._stop_event = threading.Event()
        self.last_threat = None

    def stop(self) -> None:
        self._stop_event.set()

    _STOP_WORDS = ("stop", "停止", "停下", "别动了", "halt")

    def _operator_stop(self):
        import os
        if os.environ.get("MC_AGENT_TEST_STOP", "0") not in ("1", "true", "yes"):
            return None
        try:
            events = self.api.observe("events", None) or {}
        except Exception:  # noqa: BLE001
            return None
        for event in (events.get("events") or []):
            if not isinstance(event, dict) or event.get("type") != "chat":
                continue
            text = str(event.get("message") or event.get("text") or "").lower()
            if any(word in text for word in self._STOP_WORDS):
                return {"from": event.get("username") or "operator",
                        "message": text[:120]}
        return None

    def run(self) -> None:  # noqa: D401 - thread body
        while not self._stop_event.is_set():
            # The operator's stop outranks every threat rule: latch it and
            # break whatever action is running at the server.
            stop = self._operator_stop()
            if stop:
                self.board.set_urgent(stop)
                if self.lock is not None:
                    try:
                        self.lock.request_preempt()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    self.api.act("stop", {})
                except Exception:  # noqa: BLE001
                    pass
                return
            try:
                result = self.api.observe("get_entities",
                                          {"radius": self.radius}) or {}
                entities = result.get("entities") or []
                threat = evaluate(ThreatSnapshot(entities))
                self.last_threat = threat
                if threat.level == "high":
                    self.board.set_urgent(threat)
                    # Ask the current holder to stand down AND break the
                    # running action at the server: the two together are what
                    # actually stops a dig halfway through.
                    if self.lock is not None:
                        try:
                            self.lock.request_preempt()
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        self.api.act("stop", {})
                    except Exception:  # noqa: BLE001 - stop may race a timeout
                        pass
            except Exception:  # noqa: BLE001 - a watcher must never die
                pass
            self._stop_event.wait(self.interval)


class ThreatSnapshot:
    """Minimal snapshot shim so evaluate() can score a raw entity list."""

    def __init__(self, entities):
        self.data = {"status": {"health": 20}, "inventory": {"counts": {}},
                     "entities": entities, "events": {"events": []}}
