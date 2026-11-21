# MC Agent 框架文档（modules 模式，`ds/new-model`）

> 本文档描述 `harness/mcagent/modules/` 下新框架的实际实现。文末第 9 节是本次复查发现的问题清单。

---

## 1. 总览

```
┌──────────────────────────────────────────────────────────────────────┐
│  runner.py  (入口, CLI)                                              │
│  ├─ login / wait_for_session_ready  (最多 2 × 45s)                   │
│  └─ Engine(api, planner=None, ...).run()                             │
└──────────────────────────────────────────────────────────────────────┘
                                  │
                                  ▼
┌──────────────────────────────────────────────────────────────────────┐
│  Engine (engine.py)  ── 主循环 tick()                                │
│                                                                      │
│  1. status.tick()        → Snapshot（status/inventory/events）        │
│  2. _maybe_reset_for_move → 位置变了就清部分缓存                       │
│  3. _check_progress      → 进度看门狗（12 步无变化 → 强制换位置）       │
│  4. env.update()         → Environment（biome + 深度）                │
│  5. _run_locked(...)     → 一次只允许一个动作（ActionLock）            │
│        └─ api_action.ActionRunner.execute(action,args)               │
│              ├─ _precheck（11 种动作的前置检查）                       │
│              ├─ _execute_raw（dig/tunnel/descend/... 的分支）          │
│              └─ _ensure_envelope（统一 {status,result,error}）        │
│  6. 失败 → failure.FailureHandler.handle() → plan（retry/retarget/    │
│            replan/model/respawn）+ 黑名单写入                          │
│  7. 成功 → 更新 world model / 工作台记忆 / 库存缓存                    │
│                                                                      │
│  决策顺序（tick 内）：                                                │
│    操作员 stop → 岩浆/游泳/悬空 → 模型待决（_model_pending）           │
│    → 已规划路线（route）→ 规划新路线（_plan_route_for）               │
│    → 威胁（safety）→ 任务（thinking）→ 候选（resource）→ 兜底 wander  │
└──────────────────────────────────────────────────────────────────────┘
                                  │
        ┌─────────────┬───────────┴───────────┬──────────────┐
        ▼             ▼                       ▼              ▼
   thinking.py    resource.py            route.py       safety.py
   （任务链）      （候选生成）            （路线规划）    （威胁）
        │             │                       │              │
        └─────────────┴──────────┬────────────┴──────────────┘
                                 ▼
                     api_action.py（动作执行/契约）
                                 │
                                 ▼
                     api.py (MinecraftClient) ──► 本地桥接 127.0.0.1:18900
```

**并行线程**（主循环之外）：
| 线程 | 周期 | 职责 |
|---|---|---|
| `LiveObserver` (status.py) | 0.5s | 刷新 `board.cache["live_status"]` |
| `SafetyMonitor` (safety.py) | 0.5s | 威胁检测 + 操作员 stop + 紧急 preempt |
| `WorldModel` (probe.py) | 30s 扫描 | 半径 5 的 `get_block` 覆盖式扫描 |
| `_prefetch` (engine.py) | 每个动作期间 | 并行查库存/方块 |

---

## 2. 模块清单

### 2.1 `engine.py` — 编排器（最大、最核心）

**职责**
- 主循环 `run()` / 单步 `tick()`
- 动作锁（`ActionLock`：`action|combat|navigate` 三类）
- 动作执行 + 结果解析 + 失败分发
- 看门狗：动作超时（45s）、进度停滞、操作员 stop
- 缓存清理（`_maybe_reset_for_move`、`fresh_start`）

**输入**
- `api: MinecraftClient`
- `planner`（modules 模式下为 `None`，模型走 `llm.ModelFallback`）
- CLI 参数（goal_item/max_steps/max_seconds）
- 环境变量：`MC_AGENT_FRESH_START`、`MC_AGENT_TEST_STOP`、`MC_AGENT_USERNAME/PASSWORD`

**输出**
- JSONL 日志行（`type`: A/B/C/trace/action/failure/route/no_progress/...）
- `board`（Blackboard）状态、`world`（WorldModel）
- 运行结果字符串：`complete|step_budget|time_budget|emergency_stop`

**关键字段**
| 字段 | 说明 |
|---|---|
| `self.board` | 黑板（缓存/黑名单/工作台记忆） |
| `self.runner` | `ActionRunner` |
| `self.failures` | `FailureHandler` |
| `self.env` | `Environment`（biome+深度），同时挂到 `api.env` |
| `self.route` | 当前 `route.Route` |
| `self._task` | 上一个 `thinking.Task` |
| `self._snap` | 上一次快照 |
| `self._model_pending` | 是否该问模型 |
| `self._progress_sig/_progress_steps/_force_wander_until` | 进度看门狗 |

**tick 决策顺序**（重要）
1. `_stop_signal()` 操作员 stop
2. `_check_progress()`（12 步无变化 → 清路线 + 强制 wander 6s；24 步 → `_model_pending=True`）
3. 岩浆/游泳/悬空
4. `_model_pending` → 问模型 → 执行其决策（经 `_run_locked`）
5. `self.route` 有步骤 → 执行（路线已预检查）
6. `_plan_route_for(task)` → 生成路线（挖矿：descend/staircase/jump）
7. 威胁（safety）
8. `thinking.plan()` → Task → `resource.candidates()` → 候选选择 → 执行
9. 兜底 `_wander`

### 2.2 `thinking.py` — 任务规划（"该干什么"）

**职责**：把状态翻译成 `Task`（目标链）。

**输入**：`snapshot`、`goal_item`、`completed`
**输出**：`Task(objective, kind, steps, needs, priority, reason)`

**两种模式**
- `_directed`（有 `goal_item`）：走 `ITEM_ROUTES[goal]`，用 `step_count` 判断每个阶段满足度，从**最后满足的阶段**往后，产出 `needs["next"]`（如 `stone`、`iron_ore`）
- `_competition`（无 goal）：`progress.next_scoring()` 选最高分未完成成就

**关键点**
- `needs["next"]` 是**整个系统的路标**，`resource.route_candidates` 靠它决定挖什么
- `ITEM_ROUTES` 是静态路线表（log → table → pickaxe → stone → iron → diamond）

**问题**：`underground_alternative` 定义了但**没有被调用**（死代码）；`_competition` 在比赛模式下有效，但成就链不完整。

### 2.3 `resource.py` — 候选生成（"有哪些选项"）

**职责**：生成 `Candidate(action, args, priority, reason, kind)` 列表并排序。

**输入**：`snapshot`（含 `board`、`world_model`）、`task`
**输出**：`list[Candidate]`（按 priority 降序）

**候选来源（按优先级）**
| 优先级 | 候选 | 说明 |
|---|---|---|
| 92 | `craft_manual` | 有工作台位置时的 3x3 合成 |
| 91 | `craft` planks | 先备木板 |
| 90 | `craft` sticks / `eat` | 食物饥饿时 |
| 89 | `place` 工作台 | 附近无可用工作台时 |
| 88 | `craft`（仅 2x2）/`dig` 缓存命中 | `NEEDS_TABLE` 的配方禁止走 craft |
| 87 | `clearance` | 清理挡住目标的方块 |
| 86/88 | `route_candidates` 的 dig | 挖 `needs.next` 对应方块 |
| 85 | `descend` | 下降到矿层 |
| 84 | `smelt`（记忆的熔炉） | |
| 83 | `place`（bridge） | 搭桥（需下方有支撑） |
| 82 | `tunnel` | 挖 1x2 通道 |
| 75 | `dig` 缓存（cached_gather） | |
| 70-72 | `find_blocks` / 近处 dig | 兜底 |

**输入详情**
- `snapshot.data["status"]`：位置、血量、饥饿、biome
- `snapshot.data["inventory"]`：`counts`（items 重建）
- `snapshot.world_model`：WorldModel（半径 5）
- `snapshot.board`：黑板（`drops()` 缓存、`failure()` 黑名单、`usable_station()`）

**输出约束**
- 每个候选必须 `action` + `args`（dict）
- 优先级决定 tick 选择

**问题**（复查发现）
- `NEEDS_TABLE` 判定在 `route_candidates` 里，但 `tool_candidates` 也生成 craft（可能绕过）
- `cached_gather_candidates` 的 `valuable` 白名单**不含 dirt/grass**（这是对的，但 `find_blocks` 会返回它们）
- `bridge_candidates` 只在"下方有支撑"时生成（修过，正确）

### 2.4 `api_action.py` — 动作执行（"怎么执行"）

**职责**：所有动作的唯一执行入口 + 统一返回契约。

**输入**：`(action, args)`
**输出**：`{status: success|failed, result, error}`

**结构**
```
execute(action, args)
  └─ _ensure_envelope(action, _execute_raw(action, args))
        _execute_raw:
          ├─ _precheck(action, args)   # 11 种动作的前置检查
          └─ 动作分支:
             dig / place / move_to / attack / interact / equip / use_item
             craft / craft_manual / smelt
             tunnel（dig_tunnel，strategy=straight/stair/fishbone）
             descend（dig_toward 或 legacy 或 drop/jump）
             eat / bunker
```

**前置检查（`_precheck`）**
| 动作 | 检查内容 |
|---|---|
| dig | 目标可达、方块可读、非空气、非液体、工具匹配、脚下安全、掉落可达 |
| place | 目标格可放、**下方有支撑** |
| craft | 配方、材料、工作台（3x3） |
| craft_manual | 工作台位置、材料 |
| smelt | 熔炉、燃料、原料 |
| move_to | 路径存在、目标安全 |
| attack | 目标存在 |
| tunnel | 地形、洞穴、液体 |
| descend | 工具、脚下安全 |
| eat | 有食物 |

**出口契约（`_ensure_envelope`）**
- 非 dict → `failed(no_result)`
- 有 status 但非法 → `failed(bad_status)`
- 裸 payload（`tunnel`/`descend` 返回 `{dug,reached,stuck}`）→ **无进展 = `failed(no_progress)`**，否则 success
- 有 failed 但无 error → `failed(bad_error)`

**问题**
- `dig` 分支里内联了"目标在下方 → 调 `_descend`"（跨层调用，容易循环）
- `_descend` 有 3 条实现路径（dig_toward / legacy / drop），逻辑重叠
- `bunker` 的实现依赖 API 的 `bunker` 动作（桥接是否支持待确认）

### 2.5 `failure.py` — 失败策略（"失败了怎么办"）

**职责**：错误码 → 策略（retry/retarget/replan/model/respawn）+ 黑名单。

**输入**：`action`、`error`（`{code,message}`）、`board`、`args`
**输出**：`plan = {kind, pause_s, block, reason}`

**策略表（29+ 条）关键项**
| 错误码 | kind | block（拉黑动作） |
|---|---|---|
| `unsafe_floor` | retarget | dig/tunnel/descend |
| `cave_ahead` | retarget | tunnel/descend/dig |
| `nothing_to_dig` | retarget | **dig/descend/tunnel** |
| `blocked` | model | tunnel/descend/dig |
| `no_support` | retarget | place |
| `need_crafting_table` | retarget | craft |
| `stalled` | retry(max 1) | dig/move_to |
| `dead`/`not_connected` | respawn | — |
| `unknown` | 先 retarget，同码重复 2 次才 model | — |

**升级阶梯**
- 连续失败 1 次：禁止同参数重试
- 同码连续 2 次：拉黑 + 换动作（`HOPELESS` 码直接 model）
- 同码连续 3 次 / 连续失败 5 次：model

**输出被谁消费**（复查结论）
- `block` → `engine._handle_failure` 写入 `board.remember_failure(action, key, code)` ← **候选侧 8 处 `board.failure()` 过滤**（这次复查确认这条链是通的）

### 2.6 `blackboard.py` — 黑板（共享状态）

**职责**：跨模块共享的缓存 + 黑名单 + 记忆。

**关键结构**
| 键 | 类型 | 说明 |
|---|---|---|
| `cache["scanned"]` | dict | 已 `get_block` 的格子 |
| `cache["failed_targets"]` | dict | `(kind,pos) → (code,ts)`，TTL 60/120s |
| `cache["known_drops"]` | list | `find_blocks` 结果（≤64，排序：keep 优先 → y → dist） |
| `cache["known_stations"]` | dict | 功能方块记忆（31 种，去重，距离可用性 24 格） |
| `cache["loop_history"]` | list | 动作历史（≤20） |
| `cache["live_status"]` | dict | LiveObserver 写入 |
| `cache["urgent"]` | — | 安全线程置的紧急任务 |

**方法**
- `remember_failure(kind,pos,code)` / `failure(kind,pos)` / `forget_failure`
- `remember_drops(blocks, keep=)` / `drops()`（**keep 只排序，不丢弃**）
- `remember_station/forget_station/nearest_station/usable_station`（`STATION_NAMES` 来自 `stations.py`）
- `reset_for_new_position()` / `next_search_radius()` / `search_stage()`
- 锁：**RLock**（可重入，修过死锁）

### 2.7 `probe.py` — 世界感知

**职责**：低层方块查询、WorldModel、OreScanner、地形检查。

**输入**：`api`、坐标
**输出**：方块名/位置/距离

**关键函数**
| 函数 | 输入 | 输出 |
|---|---|---|
| `floor_check(api, pos, depth)` | 位置 | `{below:[{name}], hazard}` |
| `lava_nearby(api, pos)` | 位置 | bool |
| `nearby_stations(api, radius)` | 半径 | `{name: [{pos,dist}]}`（31 种方块） |
| `WorldModel.start(center)` | 中心 | 后台线程扫半径 5（30s/轮） |
| `WorldModel.get(cell)` | 格 | 方块名 |
| `WorldModel.find(names, origin, max_dist)` | 名字集 | `{name,pos,dist}` |
| `WorldModel.update(cell, name, source)` | 动作后更新 | — |
| `OreScanner` | — | 按距离探测并发现矿 |

**语义**：`get` 返回 `None`/`""` 表示未知；`"air"` 表示空气。

### 2.8 `status.py` — 状态快照

**职责**：每 tick 拉取 status/inventory/events，产出 `Snapshot`。

**输入**：`api`、`since`（事件序号）、`resources`（ResourceCache）
**输出**：`Snapshot.data = {status, inventory, events}`；`LiveObserver` 每 0.5s 刷新 `board["live_status"]`

**注意**
- `inventory.counts` 这个 build 是 **null** → 必须从 `items[]` 重建
- `status` **没有** `feet`/`head` 字段 → 必须 `get_block` 探测

### 2.9 `safety.py` — 安全

**职责**：威胁检测（怪物）+ 操作员 stop + 紧急打断。

**输入**：`snapshot`、`board`、`lock`
**输出**：`Threat(level, score, code, reason)` 或 `None`；`board.cache["urgent"]`

**威胁模型**：类型分 × 距离因子 × 数量（乘法）；`creeper` 加权最高

### 2.10 `combat.py` — 战斗

**职责**：按物种反应。
- `creeper`：距离 <4 → 后退
- `skeleton`：有盾 → 顶盾前进
- 其他：近战（冷却按武器）

**输入**：`snapshot`、`threat`
**输出**：动作元组 `(action, args)`

### 2.11 `navigation.py` — 导航

**职责**：游泳脱困、绕障。

**输入**：`api`、`status`
**输出**：动作元组

### 2.12 `route.py` — 路线规划（新）

**职责**：先规划整条路线再执行（预检查）。

**输入**：`api`、`status`、目标（位置/深度/kind）
**输出**：`Route(kind, steps=[Step(action,args,why,stop)], reason)`

**四种规划**
| kind | 输入 | 步骤 |
|---|---|---|
| `escape` | 威胁位置 | 8 方向地形检查 → sprint 方向 |
| `travel` | 目标位置 | 分段 8 格 + 绕障 |
| `mine` | `target_y`、mode=auto/staircase/shaft/jump/fishbone | 阶梯/竖井/跳落/鱼骨 |
| `collect` | 目标方块 | 接近 + dig |

**执行**：`engine.tick` 里 `route.next_step()`，每步走 `_run_locked`；`engine._plan_route_for(task)` 把 `needs.next` 映射成 mine 路线。

**问题**
- `escape`/`travel`/`collect` **尚未接入**（只有 `mine` 被 `_plan_route_for` 调用）
- `plan_mine` 的 `board` 黑名单检查在 engine 里（跨层）

### 2.13 `tunneling.py` — 挖掘原语（新）

**职责**：通用挖掘。
- `dig_toward(target)`：从当前位置挖直线到目标（自动垂直/水平），**卡住 3 次即停**
- `dig_tunnel(path)`：按策略挖通道（straight/stair/fishbone），**洞穴检查（biome 优先，3 格连续 air）**

**输入**：`self`（ActionRunner）、目标
**输出**：`{dug, reached, stuck?}`（裸 payload，由 `_ensure_envelope` 整形）

**问题**
- 洞穴判断用"被挖格深度 vs 海平面"，但 `env` 可能为 None（ActionRunner 从 `api.env` 取）
- `dig_tunnel` 的 `spacing`/`fishbone` 参数未完全实现

### 2.14 `env.py` — 环境模型（新）

**职责**：biome + 深度 → 层（surface/underground/cave/deep）。

**输入**：`status`（pos/biome）
**输出**：`Environment`（`layer`、`in_cave()`、`on_surface()`、`underground()`、`depth_below_sea()`）

**共享方式**：`engine` 每 tick `env.update()` 并挂到 `api.env`，ActionRunner 从 `api.env` 读。

**问题**
- 若 `MC_AGENT_API_URL` 的 status 无 `biome`（某些 build），只能靠 Y 判断
- `SEA_LEVEL=63` 是硬编码

### 2.15 `stations.py` — 功能方块清单（新）

**职责**：单一事实源。
- `WORKSTATIONS`（21 种）：工作台/熔炉/高炉/烟熏炉/铁砧/附魔台/酿造台/切石机/锻造台/织布机/制图台/制箭台/砂轮/堆肥桶/炼药锅/钟...
- `LANDMARKS`（10 种）：床/箱子/木桶/末影箱/信标/传送门/重生锚...
- `USABLE_DIST = 24`（走过去值得的距离）

### 2.16 `llm.py` — 模型兜底

**职责**：调用 DeepSeek `chat/completions`，把失败上下文发过去，解析 `{action,args,reason}`。

**输入**：`{status, inventory, recent_failure}`
**输出**：`{action, args, reason}` 或 `None`
**限频**：10s；**超时**：12s（原 3s，比 DeepSeek 正常延迟短，导致模型永远返回 None——已修）

**问题**（复查重点）
- 真实跑里 `model_decision=0`（叫了 6 次没返回决策）→ **需要确认 LLM 调用是否真的成功**（API key/网络/解析）

### 2.17 `api.py` / `direct_executor.py` / `runner.py`

- `api.py`：HTTP 客户端（envelope 解析、retry、**token 自动重登**）
- `direct_executor.py`：动作 → API 调用（`observe/act`），返回 `{status,result,error}`
- `runner.py`：CLI 入口（登录、构建 Engine、日志文件）

---

## 3. 数据流（一个 tick 的完整例子）

```
tick:
  snap = status.tick()                      # {status:{pos,health,food,biome}, inventory, events}
  _check_progress(snap)                     # 12 步无变化 → 强制 wander
  env.update(snap.status); api.env = env
  task = thinking.plan(snap, goal_item)     # Task(needs.next="stone")
  cands = resource.candidates(snap, board, task)   # [descend 83, dig 88, find_blocks 70...]
  best = cands[0]
  outcome = runner.execute(best.action, best.args) # _precheck → _execute_raw → _ensure_envelope
  if failed: plan = failures.handle(...); 写黑名单; 可能 _model_pending
  if success: world.update / remember_station / remember_drops
```

---

## 4. 关键机制

### 4.1 动作锁
`ActionLock(kind)`：同一时刻只允许一个动作；`_run_locked` 拿锁 → 执行 → 释放；watchdog 45s 超时 → `api.act("stop")`。

### 4.2 返回契约
所有动作必须返回 `{status, result, error}`；`_ensure_envelope` 在唯一出口强制整形（裸 payload → 无进展判失败）。

### 4.3 失败 → 换方法
失败策略表 + 黑名单 + 升级阶梯（同码 2 次换动作，3 次问模型）。

### 4.4 进度看门狗
位置+背包签名连续 12 步不变 → 清路线 + 强制 `_wander()` 真实动作 6s；24 步 → 问模型。**这是唯一能打断"成功但没动"的机制**。

### 4.5 环境模型
biome + 深度 → `cave/surface/underground/deep`，通过 `api.env` 共享。

### 4.6 功能方块记忆
放置记录（31 种）、挖掉删除、距离 ≤24 可用；扫描合并、永不覆盖。

---

## 5. 模块协作（谁调谁）

| 调用方 | 被调用 | 用途 |
|---|---|---|
| engine | status / probe / env / thinking / resource / route / safety / combat / failure / api_action | 主流程 |
| resource | blackboard / probe(WorldModel) / stations | 生成候选 |
| route | probe | 地形检查 |
| api_action | probe / env(api.env) / tunneling | 动作执行 |
| failure | blackboard | 黑名单 |
| safety | api / blackboard / lock | 威胁/stop |
| llm | api(仅 HTTP) | 模型兜底 |

---

## 6. 配置 / 环境变量

| 变量 | 作用 |
|---|---|
| `MC_AGENT_API_URL` | 桥接地址（默认**远程**，本地必须显式设置！） |
| `MC_AGENT_USERNAME/PASSWORD` | 登录 |
| `MC_AGENT_TEST_STOP` | 聊天 stop 词（**仅测试**） |
| `MC_AGENT_FRESH_START` | 1=清缓存，0=保留 |
| `LLM_BASE_URL/API_KEY/MODEL` | 模型兜底 |

---

## 7. 日志格式（JSONL）

| type | 含义 |
|---|---|
| A | 观察（位置/血/饥饿/背包/威胁） |
| B | 计划（动作/理由/优先级/参数） |
| C | 执行结果（成功/失败原因） |
| action/failure | 动作与失败（含 plan） |
| route | 路线规划 |
| no_progress / no_progress_escalate | 进度看门狗 |
| model_decision | 模型决策 |
| crash | 未捕获异常 |
| stop | 结束（原因/步数） |

---

## 8. 测试

| 测试 | 内容 |
|---|---|
| `tests/test_action_contract.py` | 14 种动作的返回契约（必须有 status，失败必须有 error） |
| `tests/test_progress_watchdog.py` | 9 个现象级回归测试（看门狗触发/重置/升级 + 策略表 block） |
| 其他 | 历史单测，共 **371 个** |

---

## 9. 复查发现的问题（重要）

### 🔴 高优先级（会导致"不动/空转"）
1. ~~**`llm.py` 真实调用无决策**~~ **已修**：根因是 `timeout_s=3.0`，比 DeepSeek 的 2-8s 延迟还短，每次都超时返回 None。改为 12s。
2. **`route.py` 的 escape/travel/collect 未接入**：只有 `plan_mine` 被调用；逃跑仍走 `combat.flee`（不走 `route.plan_escape`）。
3. **`engine._plan_route_for` 只处理"低于目标层"**：`pos.y > layer+6` 才规划 mine；若已到层，直接走候选（鱼骨未用上）。
4. **`tunneling.dig_toward` 的行为依赖 `api.env`**：ActionRunner 从 `api.env` 取（engine 每 tick 设置）；若独立测试/其他入口，env 为 None → 走保守分支（已修，但仍脆弱）。
5. **`thinking.underground_alternative` 死代码**：定义了没调用。

### 🟡 中优先级（浪费/重复）
6. ~~**`resource.route_candidates` 与 `tool_candidates` 的 craft 重叠**~~ **已修**：`tool_candidates` 现在先查可用的工作台，没有就不生成 3x3 工具的 craft。
7. **`find_blocks` 的结果会返回 dirt/grass**（`BLOCKS_FOR` 的 stone 只有 stone/cobblestone，但某些 gather 会请求组合），`cached_gather_candidates` 的 `valuable` 白名单会过滤掉——**行为正确但浪费一次搜索**。
8. **`status` 的 `feet/head` 缺失**导致每次都要 `get_block` 探测脚下（额外 API 调用）。
9. **`blackboard.cache["urgent"]` 是单槽**：安全线程与 planner 可能互相覆盖。

### 🟢 低优先级（清理）
10. **旧框架残留**：`executor.py`/`watch.py`/`exploration.py`/`skills/*`/`escape.py`/`quick_actions.py` 仍存在但 modules 模式不执行（应归档）。
11. **`legacy` 路径**：`_descend_legacy`、`_descend_inner` 三路径并存。
12. **`ResourceCache`/`state_mod` 命名**：`status` 模块导入为 `state_mod`，易混淆。

### ✅ 已确认正确的链路
- 失败策略 `block` → 黑名单 → 候选过滤（8 处）**通**
- `_ensure_envelope` 契约（裸 payload → no_progress）**通**
- 工作台记忆（放置/挖掉/扫描合并/距离）**通**
- 进度看门狗（12 步触发 wander、24 步叫模型）**通**（单测验证）
- 死锁（黑板 RLock）**通**
- token 自动重登 **通**

---

## 10. 已知局限（诚实说明）

1. **LLM 是最后手段**，且当前**可能不工作**（第 9.1 条）。
2. **没有 A* 寻路**：靠服务端 `move_to` + 分段绕障。
3. **挖矿策略未验证**：阶梯/竖井/鱼骨都实现了，但真实环境中尚未跑通"稳定下到 Y<50 并收集石头"。
4. **地图知识只有半径 5**（WorldModel），远处靠 `find_blocks`。
5. **比赛模式（无 goal_item）**的成就链不完整。
