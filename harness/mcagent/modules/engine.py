"""Engine: wire the modules together and run the competition loop.

The loop never exits on an error.  The only normal ends are:
- the pinned goal item is in the bag (directed mode), or
- the operator stops the run.

Everything else — failures, crashes, dead ends — pauses and continues, because
the competition does not allow the agent to go offline.
"""
from __future__ import annotations

import time
import threading
import traceback

from ..api import MinecraftError, TransportError
from . import (api_action, combat, env as env_mod, failure, probe, resource, route as route_mod, safety,
               status as state_mod, thinking)
from .action_lock import ActionLock
from .blackboard import Blackboard


def liquify(value):
    """Render a number without a trailing .0."""
    if isinstance(value, float):
        return f"{value:.1f}".rstrip("0").rstrip(".")
    return "-" if value is None else str(value)


class Engine:
    def __init__(self, api, planner=None, *, goal_item: str | None = None,
                 goal_count: int = 1, max_steps: int = 10000,
                 max_seconds: float = 8 * 3600, max_action_seconds: float = 45.0,
                 sleep=time.sleep,
                 clock=time.monotonic, record=None, pretty: bool = False):
        self.api = api
        self.board = Blackboard()
        self.lock = ActionLock()
        self.runner = api_action.ActionRunner(api, sleep=sleep, clock=clock)
        self.failures = failure.FailureHandler(sleep=sleep, clock=clock)
        self.goal_item = goal_item
        self.goal_count = goal_count
        self.max_steps = max_steps
        self.max_seconds = max_seconds
        self.max_action_seconds = max_action_seconds
        self.sleep = sleep
        self.clock = clock
        self.record = record or (lambda row: None)
        self.pretty = pretty
        self.step = 0
        self.events_seq = 0
        self.model = None
        self.safety_monitor = None
        self.ore_scanner = None
        self.world = None
        self._model_pending = False
        import os as _os0
        self.username = _os0.environ.get("MC_AGENT_USERNAME", "Test_Bot")
        self.observer = None
        self.env = env_mod.Environment()
        self.route = None
        self._operator_stopped = False
        self._task = None
        self._snap = None
        self._last_failure = None
        self._last_pos = None
        # Progress watchdog: position + bag unchanged for many steps means the
        # loop is "succeeding" at actions that change nothing (find_blocks ran
        # 195 times while the bot stood still).  Failures never fire because
        # the actions DO succeed, so this watchdog is the only thing that can
        # break that loop.
        self._progress_sig = None
        self._progress_steps = 0
        self._stall_events = 0
        self._force_wander_until = 0.0
        self.resources = state_mod.ResourceCache(api)
        # Any of these change the bag, so the next decision must not trust the
        # cached counts (a stale cache made the agent craft planks it already
        # had 20 of).
        self._inv_changing_actions = {"craft", "craft_manual", "dig", "place",
                                      "smelt", "use_item", "equip", "drop",
                                      "window/act", "attack", "interact"}
        self._inv_dirty = True
        # Latest real status, refreshed right after every action.  The snapshot
        # is from the start of the tick, so between actions it is stale; the
        # swim/floating/combat checks read this instead.
        self._live_status = None
        self._bunker_failures = 0
        self._bunker_disabled_until = 0.0
        self.minimal = _os0.environ.get("MC_AGENT_MINIMAL", "") in (
            "1", "true", "yes")
        if planner is not None and not self.minimal:
            from .llm import ModelFallback
            self.model = ModelFallback(planner, sleep=sleep, clock=clock)

    # ---- main loop -------------------------------------------------------

    def run(self):
        if getattr(self, "observer", None) is None:
            try:
                self.observer = state_mod.LiveObserver(self.api, self.board)
                self.observer.start()
                self.record({"type": "live_observer", "why": "started"})
            except Exception:  # noqa: BLE001
                self.observer = None
        if self.safety_monitor is None:
            try:
                self.safety_monitor = safety.SafetyMonitor(
                    self.api, self.board, lock=self.lock)
                self.safety_monitor.start()
            except Exception:  # noqa: BLE001
                self.safety_monitor = None
        started = self.clock()
        # A fresh run starts from a clean slate: no remembered blocks, no
        # blacklists, no search stage from a previous (possibly different)
        # world.
        import os as _os
        _fresh = _os.environ.get("MC_AGENT_FRESH_START", "1") in ("1", "true", "yes")
        try:
            if not _fresh:
                raise RuntimeError("fresh start disabled")
            self.board.reset_for_new_position()
            with self.board._lock:
                for key in ("wander_failures", "swim_attempts",
                            "search_stage", "descend_spot_fails",
                            "live_status", "urgent"):
                    self.board.cache[key] = None
                self.board.cache["known_drops"] = []
                self.board.cache["scanned"].clear()
                self.board.cache["failed_targets"].clear()
                self.board.cache["loop_history"].clear()
            self.board.forget_all_stations()   # outside the lock block
            self.world = None
            self.ore_scanner = None
            self.record({"type": "fresh_start", "why": "caches cleared"})
        except Exception:  # noqa: BLE001
            pass
        if self.world is None:
            try:
                # The board has no snapshot yet at this point (the first tick
                # fills it), so ask the API directly - reading the board was
                # why the world model never started and the get_block sweep was
                # never used.
                st = self.api.observe("status", None) or {}
                pos = st.get("pos")
                if isinstance(pos, list) and len(pos) == 3:
                    self.world = probe.WorldModel(self.api, radius=5).start(pos)
                    self.record({"type": "world_model", "why": "started",
                                 "center": pos})
            except Exception:  # noqa: BLE001
                self.world = None
        while True:
            self.step += 1
            if self.step > self.max_steps:
                self.record({"type": "stop", "why": "step_budget",
                             "step": self.step})
                return "step_budget"
            if self.clock() - started > self.max_seconds:
                self.record({"type": "stop", "why": "time_budget",
                             "step": self.step})
                return "time_budget"
            # A preempt fired by the safety thread must be honoured before a
            # new action starts (the lock module has carried this flag unused).
            try:
                if self.lock.preempt_requested():
                    self.lock.clear_preempt()
                    self.record({"type": "preempt", "step": self.step,
                                 "blocked_s": round(
                                     self.lock.blocked_seconds(), 2)})
            except Exception:  # noqa: BLE001
                pass
            stop = self._stop_signal()
            if stop is not None:
                self.record({"type": "stop", "why": "emergency_stop",
                             "step": self.step, "signal": stop})
                self._show("停止", reason="外部 stop")
                return "emergency_stop"
            try:
                result = self.tick()
                if result == "complete":
                    return "complete"
            except (MinecraftError, TransportError) as exc:
                self._handle_failure("engine", failure.classify(exc))
            except Exception as exc:  # noqa: BLE001 - must never kill the run
                detail = traceback.format_exc()[-1200:]
                self.record({"type": "crash", "step": self.step,
                             "error": {"code": type(exc).__name__,
                                       "message": str(exc)[:300],
                                       "trace": detail}})
                self.sleep(2.0)

    # ---- one tick --------------------------------------------------------

    def tick(self):
        snap = state_mod.tick(self.api, self.board, since=self.events_seq,
                              step=self.step, resources=self.resources,
                              force_inventory=self._inv_dirty)
        self._snap = snap                  # everything below reads self._snap
        # OPERATOR STOP: absolutely first.  Nothing (watchdog, safety, tasks,
        # model, routes) may run when the operator asked to stop.
        stop = self._stop_signal()
        if stop:
            self.record({"type": "operator_stop", "step": self.step,
                         "signal": stop})
            self._show("C", 执行="STOP", 结果="操作员停止",
                       失败原因=str(stop.get("message") or stop))
            try:
                self.api.act("stop", {})
            except (MinecraftError, TransportError, ValueError):
                pass
            self._operator_stopped = True
            return None
        self._maybe_reset_for_move(snap)
        self._check_progress(snap)
        # REVIEW #1: Engine is the single arbiter.  Immediate danger and
        # combat outrank every task-level decision (model, existing route,
        # new route, candidates).  Without this a route with a next step every
        # tick starves the safety path and the bot never reacts to a mob.
        try:
            _urgent_threat = safety.evaluate(snap)
        except (MinecraftError, TransportError, ValueError):
            _urgent_threat = None
        if _urgent_threat is not None:
            if str(getattr(_urgent_threat, "level", "")) in ("none", ""):
                _urgent_threat = None
        if _urgent_threat is not None:
            # A "none"/low threat that produces no action must NOT swallow the
            # tick: that made every step return without planning anything.
            if self._engage_threat(snap, _urgent_threat):
                return None

        try:
            self.env.update((snap.data or {}).get("status") or {})
            # One shared context: every module holds the same api object, so
            # publishing the environment here is how they all see it.
            try:
                self.api.env = self.env
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            pass
        if self.world is None:
            # Late start (run() could not read the position): begin the
            # get_block sweep from the first real snapshot instead of never.
            pos = (snap.data.get("status") or {}).get("pos")
            if isinstance(pos, list) and len(pos) == 3:
                try:
                    self.world = probe.WorldModel(self.api, radius=5).start(pos)
                    self.record({"type": "world_model", "why": "started_late",
                                 "center": pos})
                except Exception:  # noqa: BLE001
                    self.world = None
            return None
        world = snap.data
        self.events_seq = max(self.events_seq,
                              (world.get("events") or {}).get("last_seq", 0))
        if self._goal_reached(world):
            self.record({"type": "complete", "step": self.step,
                         "goal_item": self.goal_item})
            return "complete"

        if self.step % 5 == 1:
            try:
                stations = probe.nearby_stations(self.api)
                self.board.set_stations(stations)
            except (MinecraftError, TransportError, ValueError):
                pass

        if self._model_pending:
            self._model_pending = False
            decision = None
            try:
                if self.model is not None:
                    decision = self.model.ask(
                        {"status": world.get("status"),
                         "inventory": world.get("inventory"),
                         "recent_failure": self._last_failure})
            except Exception:  # noqa: BLE001 - model must never kill the run
                decision = None
            if decision:
                action = decision.get("action")
                model_args = decision.get("args") or {}
                # "wait" is the model's way of saying "no idea": executing it
                # just burns steps, so fall through to the normal planner.
                if action == "wait":
                    action = None
                if action:
                    # Record the model's reasoning BEFORE acting: if the
                    # pre-check refuses the action, the log still shows what
                    # the model wanted (nothing is silently discarded).
                    self.record({"type": "model_decision", "step": self.step,
                                 "action": action, "args": model_args,
                                 "reason": decision.get("reason")})
                    self._show("B", 计划=f"模型：{action}", 理由="规则未覆盖",
                               参数=model_args)
                    self._run_locked("action", (action, model_args))
                    return None

        # Planned routes run first: their steps were validated during
        # planning (direction safe, target exists), so they outrank the
        # generic candidate list.
        if self.route is not None and not self.route.empty():
            step = self.route.next_step()
            if step is not None:
                self._show("B", 计划=f"路线：{self.route.kind}",
                           理由=self.route.reason, 参数=step.args)
                self._run_locked("action", step.as_tuple())
                return None
            self.route = None

        # Build a route when the task maps onto one of the planners.
        if self.route is None:
            try:
                self.route = self._plan_route_for(snap, self._task)
            except Exception:  # noqa: BLE001
                self.route = None
            if self.route is not None and not self.route.empty():
                step = self.route.next_step()
                if step is not None:
                    self.record({"type": "route", "step": self.step,
                                 "kind": self.route.kind,
                                 "reason": self.route.reason,
                                 "steps": len(self.route.steps)})
                    self._show("B", 计划=f"路线：{self.route.kind}",
                               理由=self.route.reason, 参数=step.args)
                    self._run_locked("action", step.as_tuple())
                    return None
            self.route = None

        # Stalled for too long: walk somewhere else before any other decision.
        # _wander() is an engine helper returning a REAL action tuple; running
        # "wander" as if it were an API action produced 83 invalid_decision
        # failures and no movement at all.
        if self.clock() < self._force_wander_until:
            step = self._wander(snap, self._task)
            if not step:
                # fall back to a real reposition: a forced wander that does
                # nothing is how the loop reached "no action at all".
                pos = (snap.data.get("status") or {}).get("pos")
                if isinstance(pos, list) and len(pos) == 3:
                    import random
                    dx, dz = random.choice(((1, 0), (-1, 0), (0, 1), (0, -1)))
                    step = ("move_to", {"pos": [int(pos[0]) + dx * 2,
                                                int(pos[1]),
                                                int(pos[2]) + dz * 2],
                                        "range": 1})
                else:
                    step = ("find_blocks",
                            {"types": ["oak_log", "birch_log",
                                       "spruce_log"], "radius": 32,
                             "limit": 8})
            self._show("B", 计划=f"{step[0]}（换位置）",
                       理由="no progress: move somewhere else",
                       参数=step[1] if len(step) > 1 else {})
            self._run_locked("action", step)
            return None

        urgent = self.board.pop_urgent()
        threat = urgent or safety.evaluate(snap)

        # Magma blocks burn 1 HP/s while stood on.  Treat them like a hazard
        # even though the block under us is solid.
        hazard_status = world.get("status") or {}
        # Standing on air (tree canopy, ledge, water surface): every downward
        # action is doomed until we get to the ground.  Probe the cell under
        # the feet directly instead of asking the server to dig air.
        try:
            here_pos = (self._snap.data.get("status") or {}).get("pos") \
                if self._snap is not None else None
            if isinstance(here_pos, list) and len(here_pos) == 3:
                below = self.api.observe(
                    "get_block",
                    {"pos": [int(here_pos[0]), int(here_pos[1]) - 1,
                             int(here_pos[2])]}) or {}
                below_name = str(below.get("name") or "")
                if below_name in ("air", "cave_air", "void_air"):
                    fell = self._drop_below(self._snap)
                    if fell:
                        self.record({"type": "drop_to_ground", "step": self.step,
                                     "why": "standing on air"})
                        return None
        except (MinecraftError, TransportError, ValueError):
            pass
        feet_block = str(hazard_status.get("feet") or "")
        if feet_block in ("magma_block", "magma", "lava", "flowing_lava"):
            here = hazard_status.get("pos") or [0, 64, 0]
            x, y, z = (int(v) for v in here)
            self._show("A", 观察=f"脚下是 {feet_block}（烫伤/危险）")
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                cell = [x + dx, y, z + dz]
                try:
                    block = self.api.observe("get_block",
                                             {"pos": cell}) or {}
                    name = str(block.get("name") or "")
                except (MinecraftError, TransportError, ValueError):
                    continue
                if name in ("air", "cave_air", "void_air", "lava", "water",
                            "magma_block", "flowing_lava", "flowing_water"):
                    continue
                self._show("B", 计划="离开烫伤方块", 理由=f"脚下是 {feet_block}",
                           参数={"to": cell})
                self._run_locked("navigate",
                                 ("move_to", {"pos": cell, "range": 0}))
                return None
            # No safe neighbour: jump up is still better than burning.
            self._run_locked("navigate",
                             ("control", {"forward": True, "jump": True,
                                          "yaw": 0, "ms": 400, "wait": True}))
            return None

        # Floating: nothing solid under the feet and not standing on anything
        # (a tree crown, a ledge, a mid-air spawn).  Step down on purpose
        # instead of digging whatever happens to be underfoot.
        fl_status = world.get("status") or {}
        on_ground = fl_status.get("on_ground")
        feet_name = str(fl_status.get("feet") or "")
        below_name = str(fl_status.get("below") or "")
        floating = (on_ground is False
                    and feet_name in ("air", "cave_air", "void_air")
                    and below_name in ("air", "cave_air", "void_air", ""))
        if floating:
            here = fl_status.get("pos") or [0, 64, 0]
            x, y, z = (int(v) for v in here)
            # Probe downward until something solid shows up: a 1-2 block step
            # is fine to drop, but a cave shaft or lava must never be walked
            # into, and that is invisible from the surface cell alone.
            depth = 0
            hazard = None
            for dy in range(1, 11):
                try:
                    block = self.api.observe("get_block",
                                             {"pos": [x, y - dy, z]}) or {}
                except (MinecraftError, TransportError, ValueError):
                    break
                name = str(block.get("name") or "")
                if name in ("air", "cave_air", "void_air"):
                    depth += 1
                    continue
                if name in ("lava", "water", "flowing_lava",
                            "flowing_water"):
                    hazard = name
                break
            self._show("A", 观察=f"浮空（脚下 {feet_name or '?'}，"
                                f"下方 {depth} 格后是 {hazard or '地面'}）")
            if hazard is not None:
                # Never drop into liquid: bridge to a neighbour instead.
                self._show("B", 计划="搭桥离开", 理由=f"下方是 {hazard}",
                           参数={"from": [x, y, z]})
                side = None
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    try:
                        cell = self.api.observe("get_block",
                                                {"pos": [x + dx, y - 1,
                                                         z + dz]}) or {}
                    except (MinecraftError, TransportError, ValueError):
                        continue
                    if str(cell.get("name") or "") not in (
                            "air", "cave_air", "void_air", "lava", "water"):
                        side = [x + dx, y - 1, z + dz]
                        break
                if side is not None:
                    self._run_locked("navigate", ("move_to",
                                                  {"pos": side, "range": 0}))
                return None
            if depth <= 3:
                # Shallow step down: dig the cell below and land on the floor.
                under = [x, y - 1, z]
                self._show("B", 计划="下到地面", 理由=f"下方只有 {depth} 格",
                           参数={"dig": under})
                self._run_locked("navigate", ("dig", {"pos": under,
                                                      "collect": True}))
                return None
            # Deep shaft: do NOT jump.  Bridge one block forward and walk that
            # way; the shaft stays where it is.
            self._show("B", 计划="绕开深井", 理由=f"下方是 {depth} 格深的洞",
                       参数={"from": [x, y, z]})
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                target = [x + dx, y, z + dz]
                try:
                    cell = self.api.observe("get_block",
                                            {"pos": target}) or {}
                except (MinecraftError, TransportError, ValueError):
                    continue
                if str(cell.get("name") or "") in ("air", "cave_air",
                                                   "void_air", ""):
                    self._run_locked("navigate",
                                     ("move_to", {"pos": target, "range": 0}))
                    return None
            return None

        # In water the walk controller only bobs in place; swim to the shore
        # before doing anything else.
        swim_status = self._live_status or world.get("status") or {}
        # The API status has no feet/head block fields, so probe them directly.
        # Everything below (water, magma, lava) depends on this being correct.
        probe_pos = swim_status.get("pos")
        if isinstance(probe_pos, list) and len(probe_pos) == 3:
            px, py, pz = (int(v) for v in probe_pos)
            for offset, key in ((-1, "feet"), (0, "head")):
                try:
                    cell = self.api.observe("get_block",
                                            {"pos": [px, py + offset, pz]}) or {}
                    swim_status[key] = str(cell.get("name") or "")
                except (MinecraftError, TransportError, ValueError):
                    pass
        # Water is judged ONLY from the block under the feet.  The oxygen bar
        # is 0-20 on this server (full = 20), so the old "oxygen < 300" check
        # was always true and the bot "swam" across dry land for whole runs.
        in_water = "water" in str(swim_status.get("feet") or "")
        if in_water:
            # Keep the observation line even on the swim shortcut, otherwise
            # the log has B/C lines with no context of where the bot was.
            wp = swim_status.get("pos")
            feet_now = str(swim_status.get("feet") or swim_status.get("head")
                           or "?")
            self._show("A", 观察=f"位置{wp} 在水里（feet={feet_now}） "
                                f"血{liquify(swim_status.get('health'))} "
                                f"氧气{liquify(swim_status.get('oxygen'))}")
            step = None
            try:
                from . import navigation
                step = navigation.swim_out(self.api, swim_status)
            except (MinecraftError, TransportError, ValueError):
                step = None
            if step:
                with self.board._lock:
                    attempts = int(self.board.cache.get("swim_attempts") or 0) + 1
                    self.board.cache["swim_attempts"] = attempts
                # Five fruitless swims means the water judgement is wrong (or
                # we are in a lake with no nearby shore): stop swimming and let
                # the normal planner act.
                if attempts <= 5:
                    self._show("B", 计划="游出水面", 理由=f"在水里（第{attempts}次）",
                               参数=step[1])
                    self._run_locked("navigate", step)
                    return None
        counts = (world.get("inventory") or {}).get("counts") or {}
        # Show whatever actually matters right now; a fixed key list hid the
        # logs and planks that the route was waiting for.
        if not counts:
            inventory = world.get("inventory") or {}
            counts = {}
            for item in inventory.get("items") or []:
                if isinstance(item, dict) and item.get("name"):
                    key = str(item["name"])
                    counts[key] = counts.get(key, 0) + int(item.get("count") or 0)
        key_items = {k: v for k, v in list(counts.items())[:8] if v}
        status_block = world.get("status") or {}
        # Readable columns for a human watching the run:
        #   [A] what the perception layer sees
        #   [B] what the planner decided to do and why
        #   [C] what the executor actually did
        pos = status_block.get("pos")
        if isinstance(pos, (list, tuple)) and len(pos) == 3:
            pos_text = "(%d, %d, %d)" % tuple(int(v) for v in pos)
        else:
            pos_text = "?"
        bag_text = "、".join(f"{k}x{v}" for k, v in (key_items or {}).items()) or "空"
        threat_text = (f"{threat.level}（{threat.score:.0f} 分，{threat.count} 只怪）"
                       if threat.level != "none" else "安全")
        lava_text = None
        if self.step % 4 == 1:
            try:
                lava = probe.lava_nearby(self.api, radius=10)
                if lava:
                    lava_text = f"岩浆 {lava.get('dist')} 格"
            except (MinecraftError, TransportError, ValueError):
                pass
        ents = world.get("entities")
        if isinstance(ents, dict):
            ents = ents.get("entities") or []
        ent_count = len(ents) if isinstance(ents, list) else "?"
        hostile_count = sum(1 for e in (ents or [])
                            if isinstance(e, dict)
                            and e.get("type") == "hostile")
        errors = world.get("errors") or {}
        err_text = (" 观察失败：" + "、".join(f"{k}" for k in errors)
                    if errors else "")
        self._show("A", 观察=f"位置{pos_text} 血{liquify(status_block.get('health'))} "
                            f"饥饿{liquify(status_block.get('food'))} "
                            f"背包[{bag_text}] 威胁={threat_text} "
                            f"实体{ent_count}个(敌对{hostile_count}){err_text}"
                            + (f" 危险：{lava_text}" if lava_text else ""),
                   原因=threat.reason or None)
        self.record({"type": "trace", "step": self.step, "threat": {
            "level": threat.level, "score": threat.score, "code": threat.code,
            "reason": threat.reason}})

        if threat.level == "high":
            action = self._combat_step(snap, threat)
            self._show("B", 计划=f"应对威胁：{action[0]}", 理由=threat.reason,
                       参数=action[1] if len(action) > 1 else None)
            self._run_locked("combat", action)
            return None

        # Resource cache: refreshed every 30s, or on demand right before an
        # action that consumes items.  This replaces the per-tick inventory
        # read that kept swinging between stale values.
        # The state module owns the snapshot: it fills the inventory from the
        # resource cache itself, so the engine never mutates a published one.
        self._inv_dirty = False
        counts = (snap.data.get("inventory") or {}).get("counts") or {}

        # Hand the cached world to the modules that can use it (gathering picks
        # a nearby log from it instead of issuing a fresh find_blocks).
        snap.world_model = self.world
        task = thinking.plan(snap, goal_item=self.goal_item)
        self._task = task
        self._watch_ore_scanner(snap, task)
        candidates = resource.candidates(snap, board=self.board, task=task)
        chosen = candidates[0] if candidates else None
        if chosen is None:
            work = self._work_step(snap, task)
            self._show("B", 计划=f"{work[0]}", 理由=task.reason or task.objective,
                       参数=work[1] if len(work) > 1 else None)
            self._run_locked("action", work)
            return None
        self._show("B", 计划=f"{chosen.action}", 理由=chosen.reason or task.reason,
                   优先级=round(chosen.priority), 参数=chosen.args)
        self._run_locked("action", (chosen.action, chosen.args))
        return None

    # TEST-ONLY operator command.  The competition must not react to chat
    # commands (any player could stop the bot), so this is opt-in through
    # MC_AGENT_TEST_STOP=1 and stays off in competition runs.
    _STOP_WORDS = ("stop", "停止", "停下", "别动了", "halt")

    def _stop_signal(self):
        """Operator emergency stop: chat command or API stop_signal."""
        try:
            result = self.api.observe("stop_signal")
        except Exception:  # noqa: BLE001 - endpoint may not exist
            result = None
        if isinstance(result, dict) and result.get("stop"):
            return result.get("signal") or {}
        import os as _os
        if _os.environ.get("MC_AGENT_TEST_STOP", "0") not in ("1", "true", "yes"):
            return None
        # Chat fallback (test only): read the newest events and look for a
        # stop word.
        try:
            events = self.api.observe("events", {"since": self.events_seq,
                                                 "limit": 20}) or {}
        except Exception:  # noqa: BLE001
            return None
        for event in events.get("events") or []:
            if not isinstance(event, dict):
                continue
            if str(event.get("type")) != "chat":
                continue
            who = str(event.get("username") or event.get("player")
                      or "operator")
            # Never obey our own chat lines: the bot echoing "stop" would stop
            # itself in a loop (20+ repeated lines seen in the video).
            if who == getattr(self, "username", "Test_Bot"):
                continue
            text = str(event.get("message") or event.get("text") or "").lower()
            if any(word in text for word in self._STOP_WORDS):
                return {"from": who, "message": text[:120]}
        return None

    # A/B/C in red/cyan/yellow: the three layers are easy to tell apart at a
    # glance while a run is scrolling.
    _COLORS = {"A": "\033[31m", "B": "\033[36m", "C": "\033[33m",
               "S": "\033[35m"}

    def _show(self, label, **fields):
        if not self.pretty:
            return
        import json as _json
        import textwrap
        row = {"type": label, **fields}
        try:
            self.record({"type": "console", **row})
        except Exception:
            pass
        color = self._COLORS.get(label, "")
        reset = "\033[0m" if color else ""
        try:
            line = _json.dumps(row, ensure_ascii=False)
            # Long observation lines are unreadable on one row: wrap them and
            # colour each tag so A/B/C/S stand apart while watching.
            for index, chunk in enumerate(textwrap.wrap(line, width=110) or [line]):
                prefix = f"{label}| " if index == 0 else "   "
                print(f"{color}{prefix}{chunk}{reset}", flush=True)
        except Exception:
            pass

    def _goal_reached(self, world) -> bool:
        if not self.goal_item:
            return False
        counts = (world.get("inventory") or {}).get("counts") or {}
        return counts.get(self.goal_item, 0) >= self.goal_count

    # ---- steps -----------------------------------------------------------

    def _combat_step(self, snap, threat):
        count = threat.count
        # A bunker that cannot be dug (open shaft under the feet) must not be
        # retried forever: disable it for a while and fall back to fighting or
        # running, otherwise the loop repeats the same failed action.
        bunker_ok = (self._bunker_failures < 2
                     or self.clock() >= self._bunker_disabled_until)
        if safety.wants_flee(threat, snap) or count > 3:
            self.record({"type": "decision", "step": self.step,
                         "action": "flee", "reason": threat.reason})
            action = combat.flee(self.api, snap, threat)
            if action[0] == "bunker" and not bunker_ok:
                # Cannot bunker: run away with control instead.
                return ("control", {"back": True, "sprint": True, "ms": 900,
                                    "wait": True})
            return action
        shield = bool(((snap.data.get("inventory") or {}).get("counts") or {})
                      .get("shield"))
        self.record({"type": "decision", "step": self.step,
                     "action": "fight", "reason": threat.reason})
        return combat.fight(self.api, snap, threat, shield=shield)

    def _work_step(self, snap, task):
        """No candidate from the resource module: fall back to mining/digging."""
        home = (snap.data.get("status") or {}).get("pos")
        counts = (snap.data.get("inventory") or {}).get("counts") or {}
        # A surface objective with nothing around (no tree in scan range) must
        # walk out to new terrain; digging the dirt under our feet was the old
        # fallback and it burned whole runs without gaining anything.
        if not self._objective_is_underground(task):
            # Before walking: the radius-5 model may already know a log right
            # next to us (runs walked past trees without chopping them).
            hit = None
            if self.world is not None and isinstance(home, list):
                try:
                    hit = self.world.find(
                        set(resource.BLOCKS_FOR.get("log") or ()),
                        origin=home, max_dist=8)
                except Exception:  # noqa: BLE001
                    hit = None
            if hit and resource.can_mine(hit["name"], counts):
                # The cached hit may be stale: verify the block right now
                # before committing to a dig (the 30s sweep is candidates
                # only, and decisions must be checked against the live world).
                live = None
                if self.world is not None:
                    try:
                        live = self.world.probe(hit["pos"])
                    except Exception:  # noqa: BLE001
                        live = hit["name"]
                if live and live not in ("air", "cave_air", "void_air",
                                         "unknown", ""):
                    return ("dig", {"pos": hit["pos"], "collect": True})
                return self._wander(snap, task)
            return self._wander(snap, task)
        if isinstance(home, list) and home[1] > 16:
            under = [int(home[0]), int(home[1] - 1), int(home[2])]
            try:
                if self.board.failure("dig", under) is not None:
                    # This cell was already refused (water/lava under it):
                    # never re-propose it, walk instead.
                    return self._wander(snap, task)
            except Exception:  # noqa: BLE001
                pass
            try:
                block = self.api.observe("get_block", {"pos": under}) or {}
                name = str(block.get("name") or "")
            except (MinecraftError, TransportError, ValueError):
                name = ""
            lava = None
            try:
                lava = probe.lava_nearby(self.api, radius=5)
            except (MinecraftError, TransportError, ValueError):
                pass
            if lava and (lava.get("dist") or 99) <= 3:
                return ("find_blocks",
                        {"types": list(resource.BLOCKS_FOR["log"]),
                         "radius": 48, "limit": 8})
            if not name:
                # The probe failed (chunk loading / API hiccup): digging blind
                # here is how the bot mined air.  Walk instead.
                return self._wander(snap, task)
            if name in ("air", "cave_air", "void_air"):
                # Standing on a slab/ledge/tree: the cell below is air.  Asking
                # find_blocks for "stone/dirt/grass" here searched the same
                # patch over and over (195 identical queries in one run) -
                # search does not fix a missing floor.  Fall, or walk away.
                if self._snap is not None and self._drop_below(self._snap):
                    self.record({"type": "drop_to_ground", "step": self.step,
                                 "why": "air underfoot in work step"})
                    return self._wander(snap, task)
                return self._wander(snap, task)
            if resource.can_mine(name, counts):
                return ("dig", {"pos": under, "collect": True})
            # Cannot dig the ground: the fallback used to issue that dig anyway
            # and the loop lived on wrong_tool.  Gather wood for a pickaxe.
            return ("find_blocks",
                    {"types": list(resource.BLOCKS_FOR["log"]),
                     "radius": 48, "limit": 8})
        return self._wander(snap, task)

    # ---- wandering (old strategy.wander_decision) -------------------------

    WANDER_STRIDE = 16

    _UNDERGROUND_STEPS = ("iron_ore", "raw_iron", "diamond", "coal",
                          "redstone", "gold_ore", "deepslate", "stone",
                          "cobblestone", "furnace", "smelt")

    def _objective_is_underground(self, task) -> bool:
        """True when the next route step only exists below the surface."""
        nxt = str((getattr(task, "needs", None) or {}).get("next") or "")
        if not nxt:
            return False
        return any(step in nxt for step in self._UNDERGROUND_STEPS)

    def _engage_threat(self, snap, threat) -> bool:
        """Cancel whatever is running and deal with the hostile.

        Review #1: a preempt must not just *request* the lock - it must tell
        the server to stop the current action, then take over with combat.
        """
        try:
            self.api.act("stop")
        except (MinecraftError, TransportError, ValueError):
            pass
        try:
            self.lock.release("action")
        except Exception:  # noqa: BLE001
            pass
        try:
            counts = ((snap.data or {}).get("inventory") or {}).get("counts") or {}
            enemy = threat.mob or {}
            dist = enemy.get("dist")
            low_hp = int((snap.data.get("status") or {}).get("health") or 20) <= 8
            if low_hp or (isinstance(dist, (int, float)) and dist < 4
                          and enemy.get("name") in ("creeper", "zombie",
                                                    "husk", "spider")):
                step = combat.flee(self.api, snap, threat)
            else:
                step = combat.fight(self.api, snap, threat,
                                    shield=combat.has_shield(counts))
            if step:
                self._run_locked("combat", step)
                return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _wander(self, snap, task=None):
        """Nothing to do nearby: head out and load new terrain.

        The old strategy had exactly this fallback; without it the loop sat in
        place re-asking find_blocks until the empty backoff expired.  It walks
        away from the origin so the trip grows instead of doubling back, and
        after three failures it digs out instead of walking into a wall again.
        """
        home = (snap.data.get("status") or {}).get("pos")
        counts = (snap.data.get("inventory") or {}).get("counts") or {}
        if not isinstance(home, list) or len(home) != 3:
            return ("find_blocks", {"types": ["stone", "dirt"], "radius": 32,
                                    "limit": 8})
        failures = 0
        with self.board._lock:
            failures = int(self.board.cache.get("wander_failures") or 0)
        if failures >= 3:
            # Every heading blocked: break out toward the objective's layer,
            # but NEVER dig a cell that is air.  The old version dug y+1
            # blindly, and on flat meadow that cell is air: the bot mined the
            # same empty block 40 times while standing still (seen in the
            # video).  Probe first, try the other vertical direction, then a
            # side dig, and walk away if nothing is diggable.
            wants_depth = self._objective_is_underground(task)
            for dy in ([-1, +1] if wants_depth else [+1, -1]):
                cell = [int(home[0]), int(home[1]) + dy, int(home[2])]
                try:
                    block = self.api.observe("get_block",
                                             {"pos": cell}) or {}
                    name = str(block.get("name") or "")
                except (MinecraftError, TransportError, ValueError):
                    name = ""
                if name in ("air", "cave_air", "void_air", ""):
                    continue
                if resource.can_mine(name, counts):
                    with self.board._lock:
                        self.board.cache["wander_failures"] = 0
                    return ("dig", {"pos": cell, "collect": True})
            for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                cell = [int(home[0]) + dx, int(home[1]), int(home[2]) + dz]
                try:
                    block = self.api.observe("get_block",
                                             {"pos": cell}) or {}
                    name = str(block.get("name") or "")
                except (MinecraftError, TransportError, ValueError):
                    name = ""
                if (name and name not in ("air", "cave_air", "void_air")
                        and resource.can_mine(name, counts)):
                    with self.board._lock:
                        self.board.cache["wander_failures"] = 0
                    return ("dig", {"pos": cell, "collect": True})
            # Nothing diggable: reset and walk elsewhere (no recursion).
            with self.board._lock:
                self.board.cache["wander_failures"] = 0
            step = self.WANDER_STRIDE
            ax = step if home[0] >= 0 else -step
            return ("move_to", {"pos": [int(home[0]) + ax, int(home[1]),
                                        int(home[2])], "range": 2})
        step = self.WANDER_STRIDE
        ax = step if home[0] >= 0 else -step
        az = step if home[2] >= 0 else -step
        offsets = ((ax, az), (ax, 0), (0, az))
        dx, dz = offsets[failures % len(offsets)]
        target = [int(home[0]) + dx, int(home[1]), int(home[2]) + dz]
        self.record({"type": "wander", "step": self.step, "target": target,
                     "failures": failures})
        self._show("B", 计划=f"探索 {dx:+d}/{dz:+d}", 理由="附近没有可用目标",
                   参数={"target": target})
        return ("move_to", {"pos": target, "range": 2})

    def _note_wander_result(self, action: str, outcome) -> None:
        """Count failed wanders so the fallback eventually digs out."""
        if action != "move_to":
            return
        ok = outcome.get("status") == "success"
        with self.board._lock:
            failures = int(self.board.cache.get("wander_failures") or 0)
            if ok:
                self.board.cache["wander_failures"] = 0
            else:
                self.board.cache["wander_failures"] = failures + 1

    # ---- position hygiene ------------------------------------------------

    _DROP_SAFE = 64   # blocks: anything shallower is a survivable fall

    def _drop_below(self, snap):
        """When standing on a small platform, jump down to the land below.

        Light "skyblock" test maps are floating platforms with solid ground
        20-30 blocks underneath.  Pathfinding gives up at the edge (stalled),
        so the only way out is to fall: the drop is survivable and the bot
        cannot progress while it insists on walking off an island.
        """
        pos = (snap.data.get("status") or {}).get("pos")
        if not isinstance(pos, list) or len(pos) != 3:
            return None
        x, y, z = (int(v) for v in pos)
        try:
            from . import probe
            floor = probe.floor_check(self.api, pos, depth=64)
        except (MinecraftError, TransportError, ValueError):
            return None
        hazard = floor.get("hazard")
        below = floor.get("below") or []
        depth = 0
        for entry in below:
            name = str(entry.get("name") or "")
            if name in ("air", "cave_air", "void_air"):
                depth += 1
            else:
                break
        # Water is a SAFE landing: no fall damage in water.  Only lava must
        # never be dropped into.
        if hazard in ("lava", "flowing_lava"):
            return None
        if 3 <= depth <= self._DROP_SAFE:
            self._show("B", 计划="跳到下方地面", 理由=f"脚下 {depth} 格是空气，下面是地",
                       参数={"fall": depth})
            self._run_locked("navigate",
                             ("control", {"forward": True, "jump": True,
                                          "ms": 600, "wait": True}))
            return True
        return None

    # ---- route planning --------------------------------------------------

    def _plan_route_for(self, snap, task):
        """Map the current task onto a route planner, or return None."""
        if task is None:
            return None
        nxt = str((getattr(task, "needs", None) or {}).get("next") or "")
        if not nxt:
            return None
        # mining depth for the next material
        layer = resource.ORE_Y.get(nxt)
        pos = (snap.data.get("status") or {}).get("pos")
        if layer is not None and isinstance(pos, list):
            if pos[1] > layer + 6:
                mode = "auto"
                if layer < -20:
                    mode = "staircase"
                if layer > 20 and pos[1] - layer > 20:
                    mode = "shaft"
                # Switch METHOD as failures accumulate:
                #   descend ok        -> auto
                #   descend failed 1x -> staircase (needs no floor)
                #   descend failed 2x -> jump (drop to the land below)
                try:
                    n = int((self.board.cache.get("method_fails:descend")
                             or {}).get("count") or 0)
                    if n >= 2:
                        mode = "jump"
                    elif n >= 1 or self.board.failure(
                            "descend", (0, 0, 0)) is not None:
                        mode = "staircase"
                except Exception:  # noqa: BLE001
                    pass
                return route_mod.plan("mine", self.api,
                                      snap.data.get("status"),
                                      target_y=layer, mode=mode)
        return None

    def _maybe_reset_for_move(self, snap) -> None:
        """A big position change invalidates every cached coordinate.

        Death respawns, teleports and long walks all move the bot hundreds of
        blocks; without this reset the planner kept digging at coordinates that
        were now unloaded (not_loaded) or simply wrong.
        """
        pos = (snap.data.get("status") or {}).get("pos")
        if not isinstance(pos, list) or len(pos) != 3:
            return
        here = (float(pos[0]), float(pos[1]), float(pos[2]))
        last = self._last_pos
        self._last_pos = here
        if last is None:
            return
        dist = ((here[0] - last[0]) ** 2 + (here[1] - last[1]) ** 2
                + (here[2] - last[2]) ** 2) ** 0.5
        if dist < 32:
            return
        self.board.reset_for_new_position()
        if self.world is not None:
            try:
                self.world.stop()
            except Exception:  # noqa: BLE001
                pass
            self.world = None
        if self.ore_scanner is not None:
            try:
                self.ore_scanner.stop()
            except Exception:  # noqa: BLE001
                pass
            self.ore_scanner = None
        # Sweep the new area NOW instead of waiting for the 30s cycle: the
        # first decisions after a teleport/long walk would otherwise rely on
        # stale or empty data.
        try:
            if self.world is not None:
                threading.Thread(target=self.world.sweep_once,
                                 args=(pos,),
                                 kwargs={"radius": 5},
                                 daemon=True).start()
        except Exception:  # noqa: BLE001
            pass
        # Start a fresh sweep from the new spot on the next tick.
        try:
            self.world = probe.WorldModel(self.api, radius=5).start(pos)
        except Exception:  # noqa: BLE001
            self.world = None
        self.record({"type": "position_reset", "step": self.step,
                     "moved": round(dist, 1), "pos": [int(v) for v in pos]})
        self._show("A", 观察=f"位置大幅变动 {dist:.0f} 格，缓存已清空并重新扫描")

    # ---- ore scanner -----------------------------------------------------

    ORE_TARGETS = {
        "iron_ore": ("iron_ore", "deepslate_iron_ore"),
        "raw_iron": ("iron_ore", "deepslate_iron_ore"),
        "diamond": ("diamond_ore", "deepslate_diamond_ore"),
    }

    def _watch_ore_scanner(self, snap, task) -> None:
        """Run the background ore sweep while the route is chasing ore.

        The competition build cannot see unexposed ore, so the scanner probes a
        small cube around the bot and turns hits into dig candidates.  It runs
        while the route's next step is an ore, and only one scanner exists: it
        starts at the current position and stops itself when found.
        """
        nxt = str((getattr(task, "needs", None) or {}).get("next") or "")
        targets = self.ORE_TARGETS.get(nxt)
        if targets is None:
            if self.ore_scanner is not None:
                self.ore_scanner.stop()
                self.ore_scanner = None
            return
        pos = (snap.data.get("status") or {}).get("pos")
        if not isinstance(pos, list) or len(pos) != 3:
            return
        if self.ore_scanner is None:
            try:
                self.ore_scanner = probe.OreScanner(
                    self.api, pos, targets, radius=5, board=self.board,
                    model=self.world).start()
            except Exception:  # noqa: BLE001 - scanner is an optimisation
                self.ore_scanner = None
            return
        hits = list(self.ore_scanner.hits)
        if hits:
            drops = []
            for hit in hits:
                hpos = hit.get("pos")
                if not isinstance(hpos, list) or len(hpos) != 3:
                    continue
                dist = ((hpos[0] - pos[0]) ** 2 + (hpos[1] - pos[1]) ** 2
                        + (hpos[2] - pos[2]) ** 2) ** 0.5
                drops.append({"name": str(hit.get("name") or "ore"),
                              "pos": hpos, "dist": round(dist, 1)})
            if drops:
                self.board.remember_drops(drops)
                self.record({"type": "ore_scan", "step": self.step,
                             "hits": drops[:5]})
        if self.ore_scanner.done:
            self.record({"type": "ore_scan_done", "step": self.step,
                         "found": len(hits)})
            self.ore_scanner.stop()
            self.ore_scanner = None

    # ---- execution -------------------------------------------------------

    def _prefetch(self, action: str, args: dict) -> None:
        """Warm the next step's data while the action blocks on the API.

        Runs on a throwaway thread; observation calls take no action lock, so
        this is genuinely parallel with the dig/move/walk in flight.
        """
        task = self._task
        nxt = str((getattr(task, "needs", None) or {}).get("next") or "")
        if not nxt:
            return
        if nxt in ("iron_ore", "raw_iron", "diamond", "stone", "coal"):
            types = list(resource.BLOCKS_FOR.get(nxt) or ())
        else:
            types = list(resource.BLOCKS_FOR.get("log") or ())
        if not types:
            return
        try:
            found = self.api.observe("find_blocks",
                                     {"types": types, "radius": 32,
                                      "limit": 8}) or {}
        except Exception:  # noqa: BLE001
            return
        blocks = found.get("blocks") or []
        if blocks:
            keep = tuple(resource.BLOCKS_FOR.get(nxt) or ())
            self.board.remember_drops(blocks, keep=keep)
            self.record({"type": "prefetch", "step": self.step,
                         "next": nxt, "count": len(blocks)})

    def _run_locked(self, kind: str, action_tuple) -> None:
        if not isinstance(action_tuple, tuple) or len(action_tuple) != 2:
            return
        action, args = action_tuple
        err = None
        if action in ("observe", "done"):
            return
        if not self.lock.acquire(kind, timeout=10.0):
            self.record({"type": "lock_timeout", "step": self.step,
                         "action": action})
            return
        timer = threading.Timer(self.max_action_seconds, self._watchdog,
                               args=(action,))
        timer.daemon = True
        timer.start()
        # The 30s cache is only for generating candidates.  Right before an
        # action we pay one read so the executor and the tool checks never act
        # on a stale bag.
        try:
            self.resources.get(force=True)
        except Exception:  # noqa: BLE001
            pass
        prefetcher = None
        if action in ("dig", "move_to", "control", "craft", "craft_manual"):
            prefetcher = threading.Thread(target=self._prefetch,
                                          args=(action, args or {}),
                                          daemon=True)
            prefetcher.start()
        try:
            outcome = self.runner.execute(action, args or {})
            if (outcome.get("status") == "success"
                    and getattr(self, "failures", None) is not None):
                try:
                    self.failures.note_success()
                except Exception:  # noqa: BLE001
                    pass
            if action == "find_blocks" and outcome.get("status") == "success":
                blocks = (outcome.get("result") or {}).get("blocks") or []
                if blocks:
                    # Rank the current route material above everything else so
                    # the cache cannot evict the block we are actually after.
                    keep = ()
                    nxt = str((getattr(self._task, "needs", None) or {})
                              .get("next") or "")
                    if nxt:
                        from . import resource as _res
                        keep = tuple(_res.BLOCKS_FOR.get(nxt) or ())
                    self.board.remember_drops(blocks, keep=keep)
                    # A successful search that keeps returning the same hit set
                    # is as useless as an empty one: the bot queried the same
                    # radius 195 times.  Count repeats and widen the radius so
                    # the next query is actually different.
                    try:
                        _args = args or {}
                        _sig = (tuple(sorted(_args.get("types") or ())),
                                _args.get("radius"))
                        _last = self.board.cache.get("last_find_sig")
                        _rep = int(self.board.cache.get("find_repeats") or 0)
                        _rep = _rep + 1 if _sig == _last else 0
                        self.board.cache["last_find_sig"] = _sig
                        self.board.cache["find_repeats"] = _rep
                        if _rep >= 2:
                            self.board.next_search_radius(
                                int(_args.get("radius") or 16))
                            self.board.cache["find_repeats"] = 0
                            self.record({"type": "find_widen", "step": self.step,
                                         "from_radius": _args.get("radius")})
                    except Exception:  # noqa: BLE001
                        pass
                    self.record({"type": "scan_result", "step": self.step,
                                 "count": len(blocks),
                                 "sample": blocks[:2],
                                 "drops": len(self.board.drops())})
                else:
                    # An empty find_blocks must not be retried every tick: note
                    # it so the planner switches strategy (explore) instead of
                    # querying the same spot forever.  The key carries the
                    # radius: an empty 16-block sweep says nothing about 48.
                    _swept = (args or {}).get("radius")
                    _key = ((_swept, 0, 0) if isinstance(_swept, int)
                            else (0, 0, 0))
                    self.board.remember_failure("find_blocks", _key, "empty")
                    self.board.remember_loop(action, "empty")
                    # An empty sweep must WIDEN the next one (16 -> 32 -> 48),
                    # otherwise every tick repeats the same 16-block miss.
                    try:
                        self.board.next_search_radius(_swept if isinstance(
                            _swept, int) else 16)
                    except Exception:  # noqa: BLE001
                        pass
            self._note_wander_result(action, outcome)
            # Take the error code BEFORE any branch that inspects it.  The
            # assignment used to sit 27 lines later, so every "was this dig
            # refused?" check read the initial None and the refused-dig
            # blacklist never fired (178 identical unsafe_floor digs).
            err = (outcome.get("error") or {}).get("code")
            if action in ("tunnel", "descend") and err:
                # Policy table decides which codes invalidate the heading.
                policy = failure.POLICY.get(err) or {}
                if "tunnel" in (policy.get("block") or ()):
                    try:
                        self.board.remember_failure("tunnel", (0, 0, 0), err)
                    except Exception:  # noqa: BLE001
                        pass
                    self.record({"type": "tunnel_blocked", "step": self.step,
                                 "code": err})
            if (action == "dig" and err == "wrong_tool"
                    and "pickaxe" in str(
                        (outcome.get("error") or {}).get("message") or "")):
                # No pickaxe: the route must craft one first, never dig stone
                # bare-handed (zero drops, seven no_drop digs in one run).
                self.record({"type": "need_pickaxe", "step": self.step})
            _dig_policy = {}
            if err:
                _dig_policy = failure.POLICY.get(err) or {}
            if action == "dig" and "dig" in (_dig_policy.get("block") or ()):
                # A refused dig is not retried: report it to the failure module
                # (already recorded in _handle_failure), remember the cell for
                # the backoff, AND drop it from the target cache so the planner
                # has to pick a different block next tick.
                cell = (args or {}).get("pos")
                if isinstance(cell, list) and len(cell) == 3:
                    try:
                        self.board.remember_failure("dig", cell, err)
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        self.board.forget_drop(cell)
                    except Exception:  # noqa: BLE001
                        pass
                    if self.world is not None:
                        try:
                            self.world.forget(cell)
                        except Exception:  # noqa: BLE001
                            pass
                    self.record({"type": "dig_refused", "step": self.step,
                                 "pos": cell, "code": err})
            if action == "dig":
                # The drop lands where the block was, usually one step away:
                # walk onto it or the item is never picked up (six "no_drop"
                # digs in a row left the bag without a single cobblestone).
                cell = (args or {}).get("pos")
                if isinstance(cell, list) and len(cell) == 3:
                    try:
                        # range 0: stand on the block cell itself.  Item
                        # pickup radius is tight (about one block), and a
                        # range=1 stop kept the cobblestone on the ground.
                        self._call("move_to", {"pos": cell, "range": 0,
                                               "timeout_ms": 3000})
                    except Exception:  # noqa: BLE001
                        pass
                # A tree drop often lands inside the leaf canopy: clear the
                # leaf block above the chopped log so the item can fall out.
                if (outcome.get("status") == "success"
                        and isinstance(cell, list) and len(cell) == 3):
                    above = [int(cell[0]), int(cell[1]) + 1, int(cell[2])]
                    try:
                        above_name = str((self.api.observe(
                            "get_block", {"pos": above}) or {}).get("name")
                            or "")
                    except (MinecraftError, TransportError, ValueError):
                        above_name = ""
                    if "leaves" in above_name:
                        self._call("dig", {"pos": above, "collect": True})
                # Either we broke it or it was not there any more; in both
                # cases the cached coordinate is useless now and keeping it
                # makes the planner dig the same air block forever.
                if (outcome.get("status") == "success"
                        or err in ("nothing_to_dig", "out_of_reach",
                                   "invalid_target", "not_diggable",
                                   "not_loaded", "too_far")):
                    pos = (args or {}).get("pos")
                    self.board.forget_drop(pos)
                    if err:
                        # Remember the spot too: forget_drop only cleans the
                        # scan cache, a fresh find_blocks would re-add it.
                        self.board.remember_failure("dig", pos, err)
            if outcome.get("status") != "success":
                error = outcome.get("error") or {}
                cause = str((error.get("details") or {}).get("cause") or "")
                if (error.get("code") in ("stalled", "path_not_found", "blocked")
                        and self._drop_below(self._snap)):
                    self.record({"type": "drop_to_ground", "step": self.step,
                                 "from": (self._snap.data.get("status") or {})
                                 .get("pos")})
                if cause == "hurt":
                    # Something is hitting us while we dig (mobs hidden in
                    # tall grass are invisible to the entity query).  React to
                    # the fight instead of retrying the same dig into our death
                    # - that is how two deaths in one run happened.
                    try:
                        threat = safety.evaluate(self._snap)
                        if threat.score >= 30:
                            combat.fight(self.api, self._snap, threat)
                        else:
                            combat.flee(self.api, self._snap, threat)
                        self.record({"type": "hurt_react", "step": self.step,
                                     "cause": "hurt",
                                     "threat": threat.score})
                    except Exception:  # noqa: BLE001
                        pass
                self._handle_failure(action, error, args)
            _res = outcome.get("result")
            self.record({"type": "action", "step": self.step,
                         "action": action, "args": args,
                         "status": outcome.get("status"),
                         "error": outcome.get("error"),
                         "result": (_res if isinstance(_res, (dict, list, str,
                                                             int, float))
                                    else None)})
            error = outcome.get("error") or {}
            result = outcome.get("status")
            reason = None
            if error:
                code = str(error.get("code") or "")
                message = str(error.get("message") or "")
                # The server already prefixes its own messages with the code
                # ("missing_ingredients: could not craft ..."); do not print it
                # twice.
                if message.startswith(code + ":"):
                    reason = message
                else:
                    reason = f"{code}: {message}" if message else code
            self._show("C", 执行=action, 参数=args,
                       结果=("成功" if result == "success" else "失败"),
                       失败原因=reason)
        finally:
            if prefetcher is not None:
                prefetcher.join(timeout=1.0)
            timer.cancel()
            try:
                live = self.api.observe("status", None)
                if isinstance(live, dict):
                    self._live_status = live
                    if self.world is not None:
                        cell = (args or {}).get("pos")
                        if isinstance(cell, list) and len(cell) == 3:
                            pass
            except (MinecraftError, TransportError, ValueError):
                pass
            if action in self._inv_changing_actions:
                self._inv_dirty = True
            if self.world is not None:
                cell = (args or {}).get("pos")
                if isinstance(cell, list) and len(cell) == 3:
                    try:
                        if action == "dig" and outcome.get("status") == "success":
                            self.world.update(cell, "air", source="action")
                            # A dug station is gone: drop it from the memory.
                            try:
                                for _name in self.board.STATION_NAMES:
                                    self.board.forget_station(_name, cell)
                            except Exception:  # noqa: BLE001
                                pass
                        elif (action == "dig" and err in ("nothing_to_dig",
                                                          "not_diggable")):
                            # The cell is air: cache that, otherwise the model
                            # keeps proposing a dig that can never work.
                            self.world.update(cell, "air", source="action")
                        elif action == "place" and outcome.get("status") == "success":
                            item = str((args or {}).get("item") or "block")
                            self.world.update(cell, item, source="action")
                            # Remember stations we place ourselves: walking
                            # out of scan range must not "forget" the table.
                            try:
                                self.board.remember_station(item, cell)
                            except Exception:  # noqa: BLE001
                                pass
                        elif action == "dig":
                            # failed dig: the cell may still be what we think
                            pass
                    except Exception:  # noqa: BLE001
                        pass
            self.lock.release(kind)

    def _watchdog(self, action: str) -> None:
        """Interrupt an action that has been running far too long.

        Waiting is the one thing the competition cannot afford: if a dig or a
        window call stalls, stop it so the loop keeps going instead of sitting
        on the same action for minutes.
        """
        try:
            self.api.act("stop", {})
        except Exception:  # noqa: BLE001 - the stop itself may time out
            pass
        self.record({"type": "watchdog", "step": self.step, "action": action,
                     "why": f"action ran longer than {self.max_action_seconds}s"})

    PROGRESS_STALL_STEPS = 12      # ticks of zero change before acting
    PROGRESS_HARD_STEPS = 24       # ticks of zero change before forcing a model call

    # Items whose count is a real subtask milestone (review #4: bag TOTAL is a
    # bad signal - smelting in place keeps the total flat while progressing,
    # and walking A->B->A makes the position look busy without progress).
    _MILESTONE_ITEMS = (
        "oak_log", "birch_log", "spruce_log", "jungle_log", "acacia_log",
        "dark_oak_log", "mangrove_log", "cherry_log", "pale_oak_log",
        "stone", "cobblestone", "raw_iron", "iron_ingot", "coal", "charcoal",
        "diamond", "diamond_ore", "iron_ore", "gold_ore", "redstone",
        "stick", "oak_planks", "crafting_table", "furnace", "torch",
        "wooden_pickaxe", "stone_pickaxe", "iron_pickaxe",
        "wooden_sword", "stone_sword", "iron_sword",
    )

    def _progress_signature(self, snap):
        """What actually means progress: the route step + milestone items.

        Before the first task exists there is no route step, so fall back to
        position + bag total - otherwise every tick compares the same empty
        signature and the watchdog fires on every step.
        """
        try:
            task = self._task
            nxt = str((getattr(task, "needs", None) or {}).get("next") or "")
            counts = ((snap.data or {}).get("inventory") or {}).get("counts") or {}
            marks = tuple(int(counts.get(n, 0) or 0)
                          for n in self._MILESTONE_ITEMS)
            if not nxt:
                pos = ((snap.data or {}).get("status") or {}).get("pos")
                bag = sum(int(v or 0) for v in counts.values())
                return ("?", marks, tuple(pos) if isinstance(pos, list) else None,
                        bag)
            return (nxt, marks)
        except (TypeError, ValueError):
            return None

    def _check_progress(self, snap) -> None:
        """Break "successful but nothing changes" loops.

        Every failure-based detector misses this case: find_blocks returns
        success 195 times while the bot stands still, so no policy fires and
        the model is never consulted.  Watching the world signature (position
        and total item count) is the only reliable signal.
        """
        sig = self._progress_signature(snap)
        if sig is None:
            return
        if sig != self._progress_sig:
            self._progress_sig = sig
            self._progress_steps = 0
            return
        self._progress_steps += 1
        n = self._progress_steps
        if n < self.PROGRESS_STALL_STEPS:
            return
        # --- soft break: drop the plan and force a different area ---
        self._stall_events += 1
        self._progress_steps = 0          # one event, not one per tick
        self.record({"type": "no_progress", "step": self.step,
                     "stalled_steps": n, "event": self._stall_events,
                     "pos": (getattr(self, "_snap", None) and
                             (self._snap.data.get("status") or {}).get("pos"))})
        self.route = None
        self._task = None
        # Clear the blacklists: the point is NOT to retry the same thing, it is
        # to move somewhere else entirely.  Clearing only drops the "do not
        # retry" marks, so the planner re-proposes the same spot; forcing a
        # wander for a few seconds physically relocates the bot.
        self._force_wander_until = self.clock() + 6.0
        try:
            self.board.cache["urgent"] = None
            self.board.cache["search_stage"] = None
        except Exception:  # noqa: BLE001
            pass
        # --- hard break: after the second stall event ask the model ---
        # (the per-tick counter resets on every event, so counting events is
        # what actually means "still stuck after trying to recover")
        if self._stall_events >= 2:
            self._model_pending = True
            self.record({"type": "no_progress_escalate", "step": self.step,
                         "why": "asked the model after repeated stalls"})

    def _failure_key(self, kind: str, args: dict):
        """Blacklist key for one (action, args) pair."""
        if kind in ("dig", "place", "interact"):
            pos = args.get("pos")
            if isinstance(pos, (list, tuple)) and len(pos) == 3:
                return tuple(int(v) for v in pos)
        if kind in ("move_to", "attack", "bunker"):
            pos = args.get("pos")
            if isinstance(pos, (list, tuple)) and len(pos) == 3:
                return tuple(int(v) for v in pos)
        if kind == "find_blocks":
            radius = args.get("radius")
            return (int(radius), 0, 0) if isinstance(radius, int) else (0, 0, 0)
        if kind == "tunnel":
            target = args.get("target")
            if isinstance(target, (list, tuple)) and len(target) == 3:
                return tuple(int(v) for v in target)
        return (0, 0, 0)

    def _handle_failure(self, action: str, error: dict,
                        args: dict | None = None) -> None:
        if action == "bunker":
            self._bunker_failures += 1
            self._bunker_disabled_until = self.clock() + 60.0
        if action == "smelt":
            # No point re-running the furnace trip when the bag disagrees with
            # the plan; back off and let the planner go mine some ore.
            self.board.remember_failure("smelt", (0, 0, 0),
                                        (error or {}).get("code") or "failed")
        if action == "descend" and (error or {}).get("code") in (
                "blocked", "stalled", "path_not_found", "nothing_to_dig"):
            # Vertical digging cannot proceed (no floor / island edge): falling
            # to the land below is the fastest way down.
            if self._drop_below(self._snap):
                self.record({"type": "drop_to_ground", "step": self.step,
                             "from": (self._snap.data.get("status") or {})
                             .get("pos")})
                return None
            # Nothing to fall to: after two refusals at this spot, step one
            # cell sideways and try digging down THERE.
            try:
                n = int(self.board.cache.get("descend_spot_fails") or 0) + 1
                self.board.cache["descend_spot_fails"] = n
            except Exception:  # noqa: BLE001
                n = 0
            here = (self._snap.data.get("status") or {}).get("pos")
            if n >= 2 and isinstance(here, list) and len(here) == 3:
                x, y, z = (int(v) for v in here)
                for dx, dz in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                    try:
                        nb = self.api.observe(
                            "get_block", {"pos": [x + dx, y, z + dz]}) or {}
                    except (MinecraftError, TransportError, ValueError):
                        continue
                    if str(nb.get("name") or "") in (
                            "air", "cave_air", "void_air", "water", "lava",
                            "flowing_water", "flowing_lava"):
                        continue
                    self.record({"type": "descend_relocate", "step": self.step,
                                 "to": [x + dx, y, z + dz]})
                    self._call("move_to", {"pos": [x + dx, y, z + dz],
                                           "range": 0,
                                           "timeout_ms": 3000})
                    self.board.cache["descend_spot_fails"] = 0
                    return None
        if action == "descend":
            # Fixed key on purpose: the backoff is about "descending is not
            # working right now", not about one exact coordinate.
            self.board.remember_failure("descend", (0, 0, 0),
                                        (error or {}).get("code") or "failed")
        plan = self.failures.handle(action, error, self.board, args=args)
        self._last_failure = {"action": action, "error": error, "plan": plan}
        # Remember which METHOD failed, not just which target: after repeated
        # failures the planner switches method instead of grinding the same
        # one (the user's point: "don't just fail, do it another way").
        try:
            key = f"method_fails:{action}"
            counts = self.board.cache.setdefault(key, {})
            n = int(counts.get("count") or 0) + 1
            counts["count"] = n
        except Exception:  # noqa: BLE001
            n = 0
        # Consume the policy's block list HERE, in one place.  Every candidate
        # generator already filters on board.failure(...), so writing the key
        # is what actually stops a refused target from being proposed again.
        # (Before this, plan["block"] was recorded in the log but never read:
        # the same stone cell was dug 46 times in a row.)
        try:
            code = (error or {}).get("code") or "failed"
            for kind in tuple((plan or {}).get("block") or ()):
                key = self._failure_key(kind, args or {})
                if kind == "descend":
                    key = (0, 0, 0)
                self.board.remember_failure(kind, key, code)
        except Exception:  # noqa: BLE001 - never let bookkeeping kill the loop
            pass
        if (plan or {}).get("kind") == "model":
            # Unclassified failure: ask the model on the next tick with the
            # freshly observed world.
            self._model_pending = True
        self.record({"type": "failure", "step": self.step, "action": action,
                     "error": error, "plan": plan})
        if plan.get("pause_s"):
            self.sleep(plan["pause_s"])
