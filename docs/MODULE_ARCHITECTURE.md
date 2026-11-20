# 多模块架构设计 v2（B 组，2026-11-20）

> 目标：8 小时比赛，分数最高。脚本驱动为主，大模型仅兜底。
> 参考：GRUE、Behavior Tree + State Machine、Blackboard、原版生存玩家经验、
> Mineflayer/Mindcraft。本文档整合了全部讨论结论。

---

## 〇、核心目标

**比赛 = 分数最高**，不是"完成某个任务"。

```
分数来源：
  1. 成就进度（60 分权重）——每个 advancement 完成得一档分
  2. 难度分级（40 分权重）——难度 1-5 = 5/15/30/60/100 分
策略：
  - 优先做「高分 / 低风险 / 短路径」的成就
  - 8 小时比赛：前 30 分钟建基础，中间 7 小时刷成就
  - 不死 > 刷分（死亡掉装备 = 巨大损失）
```

**自定义任务模式**（调试用）：
```
--goal-item <item>   定向任务（钻石/铁锭/生存）
--goal-advancement <id>  指定成就
默认（无参数）= 比赛模式（按分数选成就）
```

---

## 一、总体架构（13 模块）

```
┌────────────────────────────────────────────────┐
│  Blackboard 快照池                               │
│  snapshots[5] 环缓冲 + 引用计数                  │
│  cache: 已扫描 / 已失败 / 已知位置               │
└────────────────────────────────────────────────┘
     ▲ 写（状态模块）        │ 读（其他模块）
     │                      ▼
┌────────────────────────────────────────────────┐
│  并行只读线程池                                  │
│  状态 / 探测世界 / 资源 / 进度判断 / 思考(规划)   │
└────────────────────────────────────────────────┘
     │ 产出候选行动
     ▼
┌────────────────────────────────────────────────┐
│  仲裁器 Arbitrator                              │
│  安全模块（抢占）/ 战斗 / 寻路修正 / 目标行动    │
└────────────────────────────────────────────────┘
     │ 选定唯一行动
     ▼
┌────────────────────────────────────────────────┐
│  动作锁（独占，三互斥）                          │
│  前置确认 → API 执行 → 后置确认                  │
└────────────────────────────────────────────────┘
     │ 失败
     ▼
┌────────────────────────────────────────────────┐
│  失败处理器（检测进程 + 后置确认合并，永不退出） │
└────────────────────────────────────────────────┘
     │ 无法解决
     ▼
┌────────────────────────────────────────────────┐
│  大模型模块（qwen/deepseek，限流兜底）           │
└────────────────────────────────────────────────┘
```

**三原则**：
1. 单一写入者（状态模块写快照）
2. 仲裁器唯一决策
3. 动作锁串行（挖矿/战斗/跑路互斥），安全可抢占

---

## 二、快照池（Blackboard）

```python
class Snapshot:
    data: dict        # status/inventory/blocks/entities/events/advancements
    readers: int      # 引用计数
    stamp: int        # 版本号（单调递增）
    stale: bool       # 超过 2 秒标记过期

class Blackboard:
    slots = [None] * 5

    def publish(self, data) -> Snapshot:
        """找 readers == 0 的槽位覆盖最旧的；无空闲等待。"""

    def read_latest(self) -> Snapshot:
        """拿最新快照，readers += 1。"""
```

**辅助缓存**（写入时才更新，读取 O(1)）：
```python
cache = {
    "scanned": set(),          # 已扫描的坐标（不重复扫）
    "failed_targets": dict(),  # 失败目标 → 原因/时间（60 秒过期）
    "known_stations": dict(),  # 已知工作站位置
    "known_drops": list(),     # 已知掉落物
}
```

---

## 三、13 个模块

### 3.1 状态模块（唯一写快照）

**功能**：每轮观察，产出快照。

| API | 用途 |
|---|---|
| `GET /status` | pos/health/food/saturation/oxygen/in_water/on_ground/nearest_hostile/last_death/busy |
| `GET /inventory` | items（durability/enchantments）/armor/held/empty_slots |
| `POST /events` | hurt（source_entity）/death（dropped_items_at）/pickup/death_loop |
| `POST /advancements` | 成就进度（比赛分数来源） |

**输出**：`Snapshot`

---

### 3.2 探测世界模块（只读，并行）

**功能**：按需查询世界；异步扫描矿。

| API | 用途 |
|---|---|
| `POST /find_blocks` | 找方块（树/矿/工作站/食物）；**只暴露** |
| `POST /get_block` | 单方块查询（floor_check/harvest_check/墙坑判定） |
| `POST /get_entities` | 实体（怪物/掉落物/动物） |
| `POST /window/view` | 容器内容（熔炉进度/箱子） |

**异步扫描器**（矿）：
```python
class OreScanner:
    """后台线程：get_block 扫 16 格立方体，不阻塞主线程。"""
    def scan_batch(self, n=200):   # 每批 200 格（2-4 秒）
    def results(self):             # 已扫结果（异步更新）
    # cache：已扫过的坐标不重复
    # 找到目标矿 → 清空 cache（目标变了）
```

**特殊任务**：
```python
probe(kind="floor_check")   # 脚下 3-5 格（空气/水/岩浆）
probe(kind="wall_check")    # 前方 3 格是否 solid
probe(kind="pit_check")     # 前方 2 格是否 air + 下方
probe(kind="station")       # 附近工作台/熔炉/箱子
probe(kind="line_of_sight") # 与怪物之间是否有遮挡
probe(kind="shore")         # 岸边判定（脚下 2 格 solid）
```

**混合扫矿策略**（讨论结论：get_block 优先，鱼骨兜底）：
```
1. 异步 get_block 扫 8-16 格半径（2-80 秒，不阻塞主线程）
2. 找到矿 → 挖（找到就清空扫描缓存）
3. 没找到 → 鱼骨挖矿兜底（覆盖长距离）
   - 铁/煤：Y=14 附近
   - 钻石/红石：Y=-54 附近（深板岩层）
4. 鱼骨每挖 5 格 → 再扫一次 8 格（暴露新矿）
```
鱼骨只在前面的扫描失败后用；扫描本身不占动作锁，和挖矿并行。

---

### 3.3 资源模块（只读，并行）

**功能**：根据任务产出候选行动。

| API | 用途 |
|---|---|
| `POST /find_blocks` | 找资源 |
| `POST /get_block` | 挖前检查（`harvest_tool_ok`） |
| `GET /inventory` | 材料检查 |
| `POST /craft` | 合成（候选） |
| `POST /window/act` | 熔炼（候选） |

**垫脚方块权重**（只算背包 + 32 格，不遍历全场）：
```python
def stack_score(block_name):
    score = 0
    score += 20 if hardness 低          # 易挖
    score += 15 if 背包数量多            # 现成
    score += 10 if 后续任务需要           # 石头挖矿时要留
    score += 10 if 获取难度低            # 附近有
    score -= 5  if 同类距离远            # 要跑
    return score
```

**资源分配优先级**：
```
1. 安全（食物/武器/护甲）
2. 工具（镐/斧/剑按等级）
3. 垫脚材料（24+）
4. 目标资源
```

---

### 3.4 进度判断模块（只读，并行）

**功能**：判断"已有什么/完成了什么"，防重复。

```python
def have(item, board) -> bool:
    """背包 ∪ 附近(find_blocks) ∪ 掉落物(get_entities) ∪ 队列"""
    # 对任何物品通用：crafting_table/furnace/chest/anvil/...

def completed(board) -> set[str]:
    """已完成的成就/任务"""
```

**关键**：`have("crafting_table")` 四重检查，任一为真 → 跳过合成。

---

### 3.5 思考模块（任务规划器）★新增

**功能**：决定"该干嘛 / 怎么做 / 要什么 / 到哪步"。

**输入**：`advancements`（成就进度）+ `task_graph`（任务树）+ 快照。

**输出**：`Task{objective, subtask, steps, priority}`

**工作流程**：
```python
def plan(board) -> Task:
    # 1. 比赛模式：按分数选成就
    candidates = advancements.next_targets(completed, limit=10)
    #    → 按 (分数/难度/路径长度) 排序
    for adv in candidates:
        if not requirements_met(adv):
            continue
        return build_task(adv, board)   # 生成任务链
    # 2. 定向模式：按 goal_item
    return build_task(goal_item, board)
```

**成就路径**：
- 用 `advancements.py` 的 120 个（parent 树）
- Wiki 的 [Advancement guide](https://minecraft.wiki/w/Tutorial:Advancement_guide) 作参考
- **不硬编码全部路径**：用 parent 树 + `task_graph` 推导

**地表不安全时**：“地底做地底任务”——例如找铁/钻石（挖矿），等白天再上去。

---

### 3.6 安全模块（抢占，0.5 秒/轮）

**功能**：持续评估威胁，可抢占。

| API | 用途 |
|---|---|
| `GET /status` | health/food/in_water/nearest_hostile |
| `POST /get_entities` | 附近敌对（数量/类型/距离） |
| `POST /events` | hurt 的 source_entity |

**威胁评分**：
```python
def threat_score(mob, status):
    score = 0
    # 距离
    score += 30 if dist < 5 else 15 if dist < 10 else 5 if dist < 20
    # 类型（全怪物推广）
    TYPE_SCORE = {
        "creeper": 40, "skeleton": 30, "stray": 30, "wither_skeleton": 35,
        "zombie": 20, "husk": 20, "drowned": 25, "spider": 15, "cave_spider": 20,
        "enderman": 25, "witch": 30, "pillager": 35, "vindicator": 40,
        "evoker": 45, "ravager": 50, "piglin_brute": 50, "warden": 100,
        "ender_dragon": 200, "blaze": 35, "ghast": 30, "hoglin": 40,
    }
    score += TYPE_SCORE.get(mob.name, 15)
    # 自身
    if health < 10: score += 30
    if has_weapon: score -= 10
    # 视线遮挡 → 减半
    if blocked_line_of_sight: score //= 2
    # 特殊
    if mob.name == "enderman": score += 0   # 不主动招惹
    return score

# 等级
# < 30: none（继续）
# 30-60: mid（停下观察）
# > 60: high（战斗/逃跑）
```

---

### 3.7 战斗模块（独占锁）

**功能**：打怪或逃跑，直到安全。

| API | 用途 |
|---|---|
| `POST /attack` | 攻击（`max_hits`/`interval_ms`/`timeout`） |
| `POST /equip` | 换武器 |
| `POST /control` | 精细操作（风筝/站桩/举盾后退） |
| `POST /move_to` | 远距离追击 |

**武器优先级**：
```
剑 > 斧 > 镐 > 空手
（冷却：剑 625ms / 斧 1000ms / 镐 833ms）
```

**战斗策略**：
```python
def fight(board, threat):
    if 1 只怪 and dist > 3:
        return kite()          # 风筝：打一下退一下
    if 1 只怪 and dist <= 3:
        return stand_fight()   # 站桩打
    if 2+ 只怪 or 不同方位:
        return stand_fight()   # 站桩（风筝顾此失彼）
    if 一只苦力怕 and 有盾:
        return shield_retreat()  # 举盾后退（control）
```

**精细操作**（control）：
```
多怪：攻击间隔拉最小，盯最近的打（谁近打谁）
风筝：攻击 → 后退 → 攻击 → 后退（边打边退）
```

**回血管理**：
```
饥饿 < 18 → 不能回血
没食物 → 打动物/找作物/吃腐肉（没营养）
都不行 → 避免战斗（不受伤）+ 挖三填一躲
```

---

### 3.8 API 行动模块（独占锁，串行）

| API | 用途 |
|---|---|
| `dig` / `place` / `craft` / `window/act` / `interact` / `use_item` / `equip` / `drop` / `move_to` | 所有非并行动作 |

**全部走 `DirectExecutor`**（C 验证已关）。

---

### 3.9 寻路修正模块（独占锁）

| API | 用途 |
|---|---|
| `POST /move_to` | 先寻路 |
| `POST /control` | 失败后手动（forward/jump/sneak/yaw） |
| `POST /dig` | 挖开挡路 |
| `POST /place` | 搭路/垫脚 |
| `POST /look` | 对准方向 |

**策略**：
```python
def navigate(target):
    try move_to(target)           # 先寻路
    except path_not_found:
        if 被怪追:                # 被追 → 直接绕路（不判定）
            return detour()      # 左/右 45°
        else:                     # 正常 → 详细判定
            if wall: dig(1格)
            if pit: place/jump
            return control_move()
```

**墙/坑判定**：
```
墙：前方 3 格 get_block 都 solid
坑：前方 2 格 air + 下方 air
跳跃：高度差 ≤ 1 格（跳 1.25 格）
```

**水**：
```
in_water → control 向岸边（forward + jump）
岸边判定：脚下 2 格 solid
```

---

### 3.10 行动前置确认模块

| API | 用途 |
|---|---|
| `POST /get_block` | 方块可挖（diggable/harvest_tool_ok） |
| `GET /inventory` | 物品在背包 |
| `GET /status` | ready/alive/busy |

**排队规则**：
```
busy → 不丢动作 → 排「队头」（立即重试）
实在不行 → 队尾
同 (action, pos) 去重
```

---

### 3.11 行动后置确认模块（并入失败处理器）

| 字段 | 用途 |
|---|---|
| `dig.gained` / `dug` | 挖到了吗 |
| `craft.crafted` / `gained` | 合成了吗 |
| `place.placed` / `pos` | 放置了吗 |
| `attack.killed` / `hits` | 打死了吗 |
| `window/act.done` | 容器操作完成吗 |
| `inventory` / `status` | 兜底对比 |

---

### 3.12 失败处理器（检测进程 + 后置确认合并）

**功能**：统一处理失败，**永不退出**。

**错误分类**：
```
busy/timeout/transport_error → 等待重试
path_not_found/stalled → 换目标/寻路修正
nothing_to_dig/out_of_reach → 重观察
missing_ingredients/no_recipe → 资源重规划
death/dead → 等重生 + 清状态
无法解决 → 大模型
```

**死循环判定**（周期性）：
```python
def is_loop(recent, window=10):
    # 1. 简单重复：连续 N 次相同动作
    # 2. 周期循环：A→B→C→A→B→C（序列哈希）
    # 3. 无进展：背包/位置连续 N 次不变
    → 换策略 / 大模型 / 暂停
```

**永不退出**：
```
唯一退出条件：目标完成 / 外部 stop
其他一切（崩溃/失败/超时）→ 暂停重试
```

---

### 3.13 大模型模块（兜底，限流）

| 用途 |
|---|
| 规则无法决策时产出一个 action |

**限流**：60 秒 1 次 / 全场 20 次 / 3 秒超时。
**输入**：快照 + 失败历史 + 任务。
**输出**：`{action, args}` 或 None。

---

## 四、线程模型

| 线程 | 模块 | 频率 | 锁 |
|---|---|---|---|
| 主线程 | 仲裁 + 动作流程 | 每轮 | 动作锁 |
| 观察线程 | 状态 | 每轮 | 无 |
| 扫描线程 | 探测（异步矿扫描） | 后台 | 无 |
| 线程池 | 资源/进度/思考 | 按需 | 无 |
| 安全线程 | 安全 | 0.5s | 无 |
| 模型线程 | 大模型 | 按需 | 无 |

**独占**：API 行动 / 战斗 / 寻路修正（三互斥）。

---

## 五、主循环

```python
while not finished:                    # 唯一退出：目标完成/外部 stop
    try:
        state.tick(api, board)         # 刷新快照
        threat = safety.evaluate(board)
        if threat.high:
            action = combat.fight(board, threat)      # 抢占
        else:
            task = thinking.plan(board)               # 思考模块
            candidates = resource.plan(task, board)   # 候选
            action = arbitrator.pick(candidates)
        if action is None:
            action = llm.ask(board)                   # 兜底
        if action is None:
            pause(5); continue                        # 不退出
        with action_lock:
            if not confirm(action, board): continue
            result = api_execute(action)
            if not verify(action, result):
                failure.handle(action, board)         # 不退出
    except Exception as exc:
        failure.handle(exc, board)                    # 崩溃不退出
        pause(2)
```

---

## 六、比赛运行（8 小时）

```
前 30 分钟：木→石→铁（基础工具 + 装备）
中间 7 小时：按分数刷成就（地底/地表按安全切换）
最后 30 分钟：冲刺高分成就
```

**分数优先**：
- 高分成就优先（难度 4-5：60-100 分）
- 但**不冒险**（死亡掉装备 = 负收益）

---

## 七、用框架套真人（合理性检查）

**「挖铁」任务走一遍**：
```
1. 状态：背包空，附近有树 → 快照
2. 思考：目标"铁锭" → 任务链：木镐→石镐→挖铁→熔炉→烧
3. 资源：木镐（需要原木 3）→ 候选
4. 仲裁：挖树
5. 前置：树存在 → 执行 dig
6. 后置：gained 原木 → 成功
... 循环 ...
7. 挖铁：异步扫矿 + 鱼骨（Y=14）
8. 熔炼：窗口操作（异步烧，progress 查）
9. 铁锭达成 → 下一个成就
```
**结论：框架能覆盖挖铁全流程** ✅（之前本地测试已验证大部分）

---

## 八、与现有代码的关系

| 新模块 | 复用 |
|---|---|
| 状态 | `perception.observe_world` |
| 探测 | `perception` + `api` |
| 资源 | `task_graph` + `strategy` 部分 |
| 进度 | `advancements` + `task_graph.next_task` |
| 思考 | `task_graph` + `advancements` ★新 |
| 安全 | `strategy` 威胁判断 |
| 战斗 | `strategy.flee` + `api.attack` |
| API 行动 | `DirectExecutor` |
| 寻路修正 | `strategy.approach_dig` + `api.control` |
| 前置/后置 | `DirectExecutor._matches` |
| 失败处理器 | `runner._recover` |
| 大模型 | `OpenAIPlanner` |

**迁移**：新框架与旧 `strategy.py` 并行，`--planning-mode modules` 切换。

---

## 九、待实机调参

| 参数 | 建议 |
|---|---|
| 安全半径 | 5 / 10 格 |
| 安全线程频率 | 0.5s |
| 快照数量 | 5 |
| 快照过期 | 2s |
| 动作重试 | 2 次 |
| 失败暂停 | 5s |
| 大模型限流 | 60s / 20 次 / 3s |
| 扫描半径 | 16 格 |
| 鱼骨 Y 层 | 14 |
| 挖三填一深度 | 3 格 |
