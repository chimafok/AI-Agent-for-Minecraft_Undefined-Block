# 成员 B：AI 决策与策略规划

> 角色：Planning & Strategy Developer
> 负责「知道要完成什么、为什么选这个目标、下一步做什么」
> 最后更新：2026-11-18

## 1. 交付了什么

| 文件 | 职责 |
|---|---|
| `harness/mcagent/planner.py` | AIA 模型请求、System Prompt、JSON 决策解析、Hybrid 混合模式 |
| `harness/mcagent/strategy.py` | 目标选择、威胁分级、生存决策、任务评分与策略切换 |
| `harness/mcagent/task_graph.py` | 配方表、任务依赖展开、材料数量规划 |
| `harness/mcagent/advancements.py` | 120 项 Advancement 目录（含官方计分表）、进度与分值分析 |
| `harness/tests/test_planner.py` | 模型响应、决策解析、错误分类、混合模式 |
| `harness/tests/test_strategy.py` | 任务图、材料计算、威胁模型、生存决策、Advancement |

全部为纯 Python 标准库，离线可测，不依赖真实服务器。

## 2. 决策分两层

```
每轮 decide(world)
│
├─ 硬性闸（只有处理不了的情况才触发）
│   1. ready=false / busy  → wait
│   2. hp ≤ 6              → 吃东西 / 蹲下
│   3. 怪贴身 ≤ 5 格       → 跑开（这时谈不了任务）
│
└─ 任务主线（怪是障碍，不是停工程序）
    4. ready 需求满足 → 等服务器判定 / 打落单怪
    5. 按分值/成本选目标；目标材料旁边有怪 → 扣分，换一个目标
    6. 挑候选方块时跳过怪附近 10 格的
    7. 执行计划：craft / place / dig / move_to
    8. 都不适用 → 交给 LLM
```

**生存策略是「绕开」，不是「停手」**：

| 情况 | 处理 |
|---|---|
| 怪在 10 格外的目标旁边 | 目标扣 40 分成本，自动换下一个性价比高的目标 |
| 怪在任务目标 10 格内 | 该方块候选直接跳过，去别处找同类方块 |
| 怪在 5 格内 | 跑（这个距离谈不了任务） |
| 任务是「怪物猎人」`kill_a_mob` | 找**落单的怪**（12 格内没有同伴）再动手；全是成群的就不打 |
    6. 按规则算分：遍历所有可达的计分 Advancement，
       算「分值 ÷ 预估动作数」，选性价比最高的
    7. 把它展开成材料计划（craft 顺序 + 还需采集的原料）
    8. 计划被工具卡住 → 先去做那个工具（工具链兜底）
    9. 执行计划的下一个动作：craft / place / dig / move_to
    10. 都不适用 → 返回 None，交给 LLM
```

**为什么是 advancement 驱动而不是固定路线**：

比赛规则写得很明确——「游戏表现分 = 完成计分 advancement 的分值总和 ÷ 全场最高 × 60」。所以优化的量是分值，不是「活下来做出铁镐」。

**装备是任务的一部分，要提前算进去**：

`TOOL_FOR_GATHER` 声明每种方块需要的工具，`has_tool()` 按**等级**判断（木镐不能挖钻石）。当目标被工具卡住，`estimate_cost()` 会递归把「造那把工具」的完整链条算进成本：

| 目标 | 空背包成本 | 有木镐 | 有石镐 | 有铁镐 |
|---|---:|---:|---:|---:|
| `mine_stone`（5 分） | 12 | 3 | 3 | 3 |
| `mine_diamond`（15 分） | 76 | 58 | 45 | 3 |

所以「挖钻石」在空背包阶段成本 76，性价比 15/76 ≈ 0.2，排在「挖圆石」的 5/12 ≈ 0.4 后面——**先武装，再打高级目标**，这个顺序是算出来的，不是写死的。

**熔炼链**：`SMELTING` 里的配方（铁锭、金锭）标记 `kind: "smelt"`，需要熔炉窗口而不是合成台。`plan_materials("iron_pickaxe")` 会展开成：

```
木板 → 工作台 → 熔炉(8 圆石) → 铁锭×3(熔炼) → 木棍 → 铁镐
```

举例，开局三个 5 分目标的真实成本：

| 目标 | 分值 | 需要的东西 | 预估动作数 | 性价比 |
|---|---|---|---|---|
| `mine_stone` | 5 | 圆石 1 | 空背包 9（缺木镐）/ 有镐 3 / 有圆石 1 | 0.6 → 1.7 → 5.0 |
| `upgrade_tools` | 5 | 石镐 | 13（缺镐时） | 0.4 |
| `smelt_iron` | 5 | 铁锭 + 熔炉 | 更高 | 更低 |

**挖铁只有 5 分却要 20 分钟钻地**，而挖一块圆石就 5 分——真按分算，先挖圆石才是对的。

`choose_objective()` 每轮重算，所以背包一变，最优目标就跟着变。

关键设计：**生存不是任务逻辑里的一个 if，而是独立的一层**。之前把它写成「血量低于阈值就中止采集」，结果被骷髅射到 1.3 血才发现，已经晚了。

## 3. 威胁模型

怪物不能只按「是不是敌对」处理，三类危险需要三种答案：

| 分类 | 成员 | 危险距离 | 应对 |
|---|---|---|---|
| `explosive` | creeper | 10 格 | 后撤 16 格（爆炸不看你穿什么甲） |
| `ranged` | skeleton / stray / ghast / blaze / pillager / witch | 14 格 | 有剑就拉近；没剑找掩体，**不要直线跑** |
| `melee` | zombie / husk / drowned / spider | 6 格 | 有剑反击，没剑后撤 |
| `neutral` | enderman / piglin / wolf | 3 格 | 不主动惹就不管 |

数据来源是三处合并：`world.entities`（全量，A 提供）、`world.candidates`（已排序的实体候选）、`status.nearest_hostile`（兜底单值）。

**早期版本的教训**：只读 `status.nearest_hostile` 只看得到一只，被三只围殴时完全无感。`get_entities` 本来就能给全部，是代码没用。

## 4. 任务图

`task_graph.py` 维护一张配方表（抽象名 + 具体物品名解析）和一条短任务路线：

```
crafting_table → wooden_pickaxe → stone_pickaxe → furnace → torch
```

核心函数 `plan_materials(goal, need, counts)`：

- 递归展开依赖
- **按库存逐项扣减**（4 块木板给了工作台，就不会再算给别处）
- 木头按家族归一（有白桦木板就能满足「木板」需求）
- 返回自底向上的 craft 顺序 + 还需采集的原料 + 缺的工具

`next_task(counts)` 有个重要修正：**持有石镐就说明工作台和木镐的任务已经完成**，否则背包里没有工作台时会无限重做工作台。

## 5. Advancement 数据

按 `reference/RULES_20261113_草案.md` 附录解析，**不手写、不硬编码进 Prompt**：

```
120 项，99 项计分，总分 3385
分值由难度决定：1→5, 2→15, 3→30, 4→60, 5→100
scored 三种状态：yes / conditional（是否计分取决于岛屿特征）/ no（永远不追）
```

`next_targets()` 按**分值**排序（不是难度），只返回可达且能计分的；`unclaimed_points()` 算还有多少分没拿。

规则是草案，`rules_metadata()` 里明确 `confirmed: False`。**更新计分表只需改数据，不用动 Prompt。**

## 6. 混合决策模式

`MC_AGENT_HYBRID=1` 时，`OpenAIPlanner.from_env()` 返回 `HybridPlanner`：

```
strategy.decide(world)
  ├─ 有确定性答案 → 直接用（0 次模型调用）
  └─ 返回 None   → 才调 AIA 模型
```

实测：离线集成里 `dig → craft → craft → 工作台到手`，**模型调用 0 次**。固定子任务不该烧 token，这是分工文件里明确的要求。

## 7. 测试

```
python -B -m unittest tests.test_planner tests.test_strategy -v
```

覆盖：JSON 解析（含围栏、前缀、截断）、管理命令拒绝、429/5xx/超时/空响应分类、材料递归与扣减、威胁合并与分级、生存决策优先级、安全下挖决策、Advancement 计分与规则版本。

## 8. 三轮真实服务器试炼的教训

为了验证策略，实际在比赛测试服上跑了约 3 小时，目标「挖到铁」，**未成功**。失败本身就是数据，结论如下：

| 现象 | 根因 | 已修正 |
|---|---|---|
| 被三只怪围殴只知道一只 | 只读 `status.nearest_hostile` | ✅ 改为合并 `entities`/`candidates` |
| 骷髅远程射死 | 只会直线逃跑，跑等于吃箭 | ✅ 按类型分支：拉近或找掩体 |
| 逃跑 20 格仍被贴脸 | 逃跑后不验证距离是否拉开 | ⚠️ 决策层已给建议，执行层需验证 |
| 挖石头 `dug` 成功但背包不变 | 方块在脚下 2 格，掉落物够不着 | ✅ 决策层改为优先同层目标 |
| 挖到矿洞会直接跳下去 | 把「下方是空气」当成「走过去」 | ✅ 决策层新增 `descend_decision` 并注明安全规则 |
| 看不到 37 米外的树 | `find_blocks` 默认半径 24 | ✅ 搜索半径提到 64 |
| 混合类型查询互相挤占 | `limit` 按距离截断 | ✅ 每阶段只查一类方块 |

`descend_decision` 的安全规则（**执行层必须遵守**）：

```
挖之前先查下一格：
  实心方块 → 挖
  air      → 停（到矿洞了）
  查不到    → 等，不能当空气
  水/岩浆   → 停
```

## 9. 已知限制

1. `path_verified` 恒为 `False`——A 明确不保证路径可达，所以「能不能走过去」策略层不知道
2. 没有实体血量信息，打几下才知道
3. 不知道怪物朝向和是否已发现玩家
4. 掩体（挖三填一）目前只给了决策，原语应由执行层实现
5. 真实服务器环境恶劣（怪物密度高），纯决策层的改进需要执行层配合才能验证

## 10. 运行方式

```powershell
cd harness
python -B -m unittest discover -s tests -v          # 离线测试
python -B -m mcagent.runner --offline-demo          # 离线演示
$env:MC_AGENT_HYBRID="1"
python -B -m mcagent.runner --live --ready-timeout 180   # 真实服务器（混合模式）
```
