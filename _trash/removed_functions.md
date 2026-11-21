# 已删除函数记录（可恢复）

> 规则：任何删除先记录到这里，**不直接删源码**。恢复方式见每节末尾。

## `api_action.py` → `_tool_ok`
**删除原因**：别名，功能与 _check_dig 重复

```python
    def _tool_ok(self, args) -> dict | None:
        """Backwards-compatible alias for the dig pre-check."""
        return self._check_dig(args)

```

## `api_action.py` → `_tool_ok_legacy`
**删除原因**：已把 equip 逻辑合并进 _check_dig

```python
    def _tool_ok_legacy(self, args) -> dict | None:
        """Make sure the right pickaxe is in hand before a dig.

        Bare hands on stone produce no drop at all, so this checks the bag for
        a good-enough pickaxe and equips the best one first; when the bag has
        none the dig is refused with wrong_tool so the planner crafts one.
        """
        if args.get("force"):
            return None
        pos = args.get("pos")
        if not pos:
            return None
        try:
            inv = self.api.observe("inventory") or {}
            counts = self._live_counts()
            block = self.api.observe("get_block", {"pos": pos})
        except Exception:
            return None
        name = str((block or {}).get("name") or "")
        if not name:
            return None
        # Air is the classic nothing_to_dig loop: the tool check passed, the
        # dig was sent, the server answered "no block there".  Refuse it here.
        if name in ("air", "cave_air", "void_air"):
            return _failed("nothing_to_dig", f"air at {pos}")
        # Standing next to lava while digging is how the first run burned to
        # death; refuse the dig and let the planner pick another spot.
        try:
            from . import probe
            lava = probe.lava_nearby(self.api, radius=5)
        except (MinecraftError, TransportError, ValueError):
            lava = None
        if lava and (lava.get("dist") or 99) <= 3:
            return _failed("lava_nearby",
                           f"lava {lava.get('dist')} blocks away at "
                           f"{lava.get('pos')}")
        from . import resource
        need = resource.required_tool(name)
        if need is None:
            return None
        if not resource.can_mine(name, counts):
            return {"status": "failed", "error": {"code": "wrong_tool",
                    "message": f"digging {name}
        # (merged from _tool_ok_legacy) Bare hands produce no drop: if the bag
        # has a good enough pickaxe but another item is held, equip it first.
        try:
            need = resource.required_tool(name)
            if need:
                held = str((self.api.observe("inventory", None)
                            or {}).get("held", {}).get("name") or "")
                if held != need:
                    self._call("equip", {"item": need})
        except (MinecraftError, TransportError, ValueError):
            pass needs {need}", "needed": need}}
        held = str((inv.get("held") or {}).get("name") or "")
        if held == need or held in ("iron_pickaxe", "diamond_pickaxe",
                                    "netherite_pickaxe"):
            return None
        try:
            self.api.act("equip", {"item": need})
        except Exception:
            return None
        return None




```

## `blackboard.py` → `read_latest`
**删除原因**：引用已不存在的 _slots（旧多槽设计）

```python
    def read_latest(self) -> Snapshot | None:
        with self._lock:
            latest = None
            for snap in self._slots:
                if snap is not None and (latest is None or snap.stamp > latest.stamp):
                    latest = snap
            if latest is not None:
                latest.readers += 1
            return latest

```

## `blackboard.py` → `reset_search_stage`
**删除原因**：用户决定不重置搜索阶段，搜索交给 WorldModel/OreScanner

```python
    def reset_search_stage(self) -> None:
        with self._lock:
            self.cache["search_stage"] = 0


```

## `combat.py` → `_yaw_from`
**删除原因**：_yaw_to 的纯别名

```python
def _yaw_from(home, mob):
    return _yaw_to(home, mob)
```

## `env.py` → `depth_below_sea`
**删除原因**：坐标已有 Y，63-Y 可随时算，无独立价值

```python
    def depth_below_sea(self) -> int | None:
        if self.pos is None:
            return None
        return SEA_LEVEL - int(self.pos[1])



```

## `resource.py` → `at_surface`
**删除原因**：与 env.on_surface 重复（保留 env 版）

```python
def at_surface(pos) -> bool:
    return isinstance(pos, (list, tuple)) and len(pos) == 3 and pos[1] >= SEA_LEVEL - 8
```

## `control_nav.py` → `yaw_to_centre`
**删除原因**：瞄准改用 `/look {x,y,z}` 坐标，不再需要手算 yaw

```python
def yaw_to_centre(src, dst) -> float:
    dx = (float(dst[0]) + 0.5) - float(src[0])
    dz = (float(dst[2]) + 0.5) - float(src[2])
    return math.degrees(math.atan2(-dx, dz))
```

## `control_nav.py` → `_move_to_point`
**删除原因**：move_to 改为闭环直朝最终目标，逐 waypoint 函数不再需要

```python
    def _move_to_point(self, target, deadline) -> dict:
        stuck = 0
        last = self._pos()
        while self.r.clock() < deadline:
            pos = self._pos()
            if pos is None:
                return _failed("no_position", "status has no position")
            if dist_h(pos, target) < ARRIVE_DIST:
                # horizontal arrival; height is handled by _change_level
                return {"status": "success", "result": {"arrived": True}}
            if last is not None and dist_h(pos, last) < STUCK_DIST:
                stuck += 1
            else:
                stuck = 0
                last = pos
            if stuck >= STUCK_ROUNDS:
                self._unstuck(pos, target)
                stuck = 0
            # a waypoint several blocks above/below: climb/dig to it first,
            # but with its own short budget so a stuck hill cannot eat the
            # whole move timeout
            if abs(int(round(target[1])) - int(round(pos[1]))) > 1:
                self._change_level(int(round(target[1])), target,
                                   min(15.0, max(3.0,
                                                 deadline - self.r.clock())))
            # aim straight ahead with control's own yaw/pitch
            self._look_at([target[0], target[1] + 1, target[2]])
            ahead = self._ahead_cell(pos, self._eye_yaw())
            jump = False
            if ahead is not None and _block(self.api, ahead) not in AIR:
                jump = True
            self._control(forward=True, sprint=not jump, jump=jump,
                          ms=STEP_MS, wait=True)
        return _failed("move_timeout", "did not arrive in time")
```

## `control_nav.py` → `_change_level`
**删除原因**：A* 规划后每步 dy<=1，不再需要长距离爬坡处理器

```python
    def _change_level(self, target_y: int, target, timeout_s) -> dict:
        """Move to another Y: staircase down (dig) or jump/place up."""
        deadline = self.r.clock() + (timeout_s or 60.0)
        while self.r.clock() < deadline:
            pos = self._pos()
            if pos is None:
                return _failed("no_position", "status has no position")
            cur = int(pos[1])
            if cur == target_y:
                return {"status": "success", "result": {"level": cur}}
            down = target_y < cur
            if down and (cur - target_y) <= 3:
                # safe short fall: hop off the edge facing the target
                _, yaw = self._heading_cell(pos, target)
                self._control(forward=True, jump=True, yaw=yaw,
                              ms=STEP_MS, wait=True)
                continue
            if (not down) and (target_y - cur) == 1:
                _, yaw = self._heading_cell(pos, target)
                self._control(forward=True, jump=True, yaw=yaw,
                              ms=STEP_MS, wait=True)
                continue
            if down:
                # dig a staircase step: clear the cell in front at our feet
                # level and the one below, then walk into it
                below, yaw = self._heading_cell(pos, target, down=-1)
                ahead, _ = self._heading_cell(pos, target)
                for cell in (below, ahead):
                    name = _block(self.api, cell)
                    if name in AIR:
                        continue
                    out = self.dig(cell, max_s=5.0)
                    if out.get("status") != "success":
                        return out
                self._control(forward=True, jump=True, yaw=yaw,
                              ms=STEP_MS, wait=True)
            else:
                # Climbing: open a step in front (dig the cell at our feet
                # level and the one above it), then jump up.  Digging a stair
                # needs no materials, which matters between two hills.
                ahead, yaw = self._heading_cell(pos, target)
                above = [ahead[0], ahead[1] + 1, ahead[2]]
                cleared = True
                for cell in (ahead, above):
                    name = _block(self.api, cell)
                    if name in AIR:
                        continue
                    out = self.dig(cell, max_s=6.0)
                    if out.get("status") != "success":
                        cleared = False
                        break
                if not cleared:
                    # cannot dig the step: try placing a block under us
                    counts = self._counts()
                    material = resource.best_stack_block(
                        _CountsSnapshot(counts))
                    placed = None
                    if material and resource.has_placement_support(
                            lambda c: _block(self.api, c), ahead):
                        placed = self._call("place", {"item": material,
                                                      "pos": ahead})
                    if not placed or placed.get("status") != "success":
                        self._control(left=True, ms=STEP_MS, wait=True)
                        continue
                self._control(forward=True, jump=True, yaw=yaw,
                              ms=STEP_MS, wait=True)
        return _failed("level_timeout", f"could not reach y={target_y}")
```

## `control_nav.py` → `_loop_walk`
**删除原因**：无路可走时改用挖隧道（_tunnel_to），闭环兜底不再需要

```python
    def _loop_walk(self, real, deadline):
        """Fallback when no standable route exists: closed loop + dig/bridge."""
        while self.r.clock() < deadline:
            if self._stop_requested():
                return _failed("stopped", "operator stop")
            pos = self._pos()
            if pos is None:
                return _failed("no_position", "status has no position")
            if dist_h(pos, real) <= ARRIVE_DIST and abs(
                    int(pos[1]) - int(real[1])) <= 1:
                return {"status": "success", "result": {"arrived": True}}
            stuck = getattr(self, "_stuck_count", 0)
            self._stuck_count = stuck + 1
            if self._stuck_count >= STUCK_ROUNDS:
                self._unstuck(pos, real)
                self._stuck_count = 0
                continue
            aim_yaw = look_angles(pos, [real[0], real[1] + 1, real[2]])[0]
            ahead = self._ahead_cell(pos, aim_yaw)
            jump = False
            if ahead is not None and _block(self.api, ahead) not in AIR:
                jump = True
            self._walk([real[0], real[1] + 1, real[2]], jump=jump)
        pos = self._pos()
        short = dist_h(pos, real) if pos else -1
        return _failed("move_timeout", f"closed loop {short:.1f} blocks short")
```
