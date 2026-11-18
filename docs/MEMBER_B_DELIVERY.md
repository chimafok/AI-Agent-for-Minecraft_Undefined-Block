# 成员 B 交付回报

> 按《简体_02_成员B_AI决策与策略规划》第 10 节格式填写
> 日期：2026-11-18　分支：`feat/member-b-planning`　HEAD：`74c9387`

## 1. 程序文件

| 文件 | 职责 | 规模 |
|---|---|---|
| `harness/mcagent/planner.py` | AIA 模型请求、System Prompt、JSON 决策解析、Hybrid 混合模式 | 约 200 行 |
| `harness/mcagent/strategy.py` | 威胁分级、生存决策、目标选择、任务评分与策略切换 | 约 380 行 |
| `harness/mcagent/task_graph.py` | 配方表、任务依赖展开、材料数量规划 | 约 250 行 |
| `harness/mcagent/advancements.py` | 120 项 Advancement 官方计分表、进度与分值分析 | 约 280 行 |
| `harness/tests/test_planner.py` | 模型响应、决策解析、错误分类、混合模式 | 18 用例 |
| `harness/tests/test_strategy.py` | 任务图、材料计算、威胁模型、生存决策、Advancement | 51 用例 |

说明文档：`docs/MEMBER_B_README.md`

全部只依赖 Python 标准库，可离线运行。

## 2. 已验证模型与 API 配置（不含 Key）

| 项 | 值 | 验证方式 |
|---|---|---|
| 模型网关 | `https://api.nju-aia.com/v1`（OpenAI 兼容） | 实际调用返回 200 |
| 模型 ID | `qwen3.6-35b-a3b` | 回包 `model` 字段一致 |
| 思考模式 | 关闭（`LLM_ENABLE_THINKING=0`） | 默认值 |
| 温度 | 0.1 | `planner.py` 固定 |
| 输出上限 | 800 tokens | `planner.py` 固定 |
| 超时 | 90 秒（可配置） | `OpenAIPlanner(timeout=...)` |
| 凭据来源 | 环境变量 / `.env`，不入库 | `.gitignore` 已排除 |

错误分类已实现并测试：`429` 限流、`5xx` 服务端错误、`timeout`/网络不可用、空响应、JSON 格式错误。格式错误会**自动重试最多 3 次**，不会因为一次坏输出终止整轮。

## 3. Planner 输入 / 输出 schema

### 输入

`decide(observation)`，其中 `observation` 由成员 C 的 Runner 构造：

```json
{
  "goal": "字符串，当前目标",
  "step": 1,
  "world": {
    "status":    {"pos": [x,y,z], "health": 20, "food": 17, "alive": true,
                  "ready": true, "busy": null, "is_day": false,
                  "nearest_hostile": {"id": 1, "name": "zombie", "dist": 7.8}},
    "inventory": {"items": [], "counts": {}, "empty_slots": 36},
    "blocks":    [{"name": "birch_log", "pos": [x,y,z], "dist": 36.9, "source": {}}],
    "entities":  [{"id": 1, "type": "hostile", "name": "skeleton", "pos": [], "dist": 17.7}],
    "events":    {"events": [], "last_seq": 0},
    "advancements": ["minecraft:story/mine_stone"],
    "candidates":   [{"kind": "block", "name": "oak_log", "pos": [],
                      "distance": 2.0, "score": 2.0, "risk": 0,
                      "move_to": {}, "dig": {}}]
  },
  "recent": [],
  "known_positions": []
}
```

### 输出

```json
{"reason": "简短理由", "action": "动作名", "args": {}}
```

约束：
- `action` 必须在 `api.validate_action()` 白名单内
- `args` 必须是 JSON object
- 禁止产出 `connect` / `disconnect` / `chat` / `stop`
- 合规决策由 `decode_decision()` 统一校验后才交给执行层

**与教学包原格式完全兼容，未修改 schema。**

## 4. 任务图与 Advancement 策略

### 任务图

短任务路线：`crafting_table → wooden_pickaxe → stone_pickaxe → furnace → torch`

`plan_materials(goal, need, counts)` 的能力：
- 递归展开依赖到最底层原料
- **按库存逐项扣减**，同一种材料不会被两个分支重复满足
- 木头按家族归一（持有白桦木板即可满足「木板」需求）
- 输出自底向上的 craft 顺序（可直接按序执行）
- 标出缺的工具（如没有木镐时无法采集圆石）

### Advancement

数据来源：`reference/RULES_20261113_草案.md` 附录计分表，**解析生成而非手写**。

```
120 项，99 项计分，总分 3385
分值由难度决定：1→5, 2→15, 3→30, 4→60, 5→100
scored 三态：
  yes         无条件计分
  conditional 视岛屿特征而定（如「岛上有下界要塞时计分」）
  no          永不计分（API 缺动作 / 依赖共用末影龙 / 依赖雷暴）
```

- `next_targets()` 按**分值**排序（不是难度），只返回可达且能计分的
- `unclaimed_points()` 计算还有多少分没拿
- `rules_metadata()` 标注 `confirmed: False`，规则更新只需改数据，不动 Prompt

## 5. 单元测试结果

```
cd harness
python -B -m unittest discover -s tests
Ran 306 tests  ...  OK

其中成员 B 负责的：
  tests.test_planner   18 通过
  tests.test_strategy  51 通过
```

覆盖的关键场景：
- 正常 JSON / Markdown 围栏 / 解释前缀 / 截断 JSON
- 缺少 action、args 类型错误、非法 action
- 管理性操作与服务器命令被拒绝
- 模型 429 / 5xx / timeout / 空响应分类
- 格式错误自动重试
- 材料递归展开与库存扣减
- 威胁合并（entities + candidates + status）与四类分级
- 生存决策优先级（苦力怕 > 骷髅 > 僵尸 > 任务）
- 已完成 Advancement 不会被当成待完成目标
- 规则版本可更新而不重写 Prompt

离线演示：

```
python -B -m mcagent.runner --offline-demo
{"outcome": "complete"}
```

## 6. 可复现决策案例

### 案例一：有史莱姆前的安全决策（确定性，0 次模型调用）

输入 `world`：背包 4 块木板，附近 6 米有苦力怕，位置 `[0,64,0]`

```
strategy.decide(world)
→ {"action": "move_to", "reason": "[survive] creeper at 6.0m, back off",
   "args": {"pos": [0, 64, 16], "range": 2}}
```

即使「4 块木板可以合成工作台」，生存闸也会先拦下任务。

### 案例二：材料规划

```python
plan_materials("stone_pickaxe", 1, {})
```

```json
{
  "goal": "stone_pickaxe",
  "craft": [
    {"item": "oak_planks", "count": 4},
    {"item": "crafting_table", "count": 1},
    {"item": "stick", "count": 4},
    {"item": "stone_pickaxe", "count": 1}
  ],
  "gather": {"oak_log": 1, "cobblestone": 3},
  "stations": ["crafting_table"],
  "blocked": ["wooden_pickaxe"]
}
```

### 案例三：混合模式跑通离线任务

假模型「一调用就抛异常」，`HybridPlanner` 仍完成任务：

```
actions: dig → craft → craft
items:   {"crafting_table": 1}
outcome: complete
模型调用次数：0
```

## 7. 给 A、C 的接口变更

### 需要 A 补充的（不阻塞，但能显著提升策略质量）

| # | 需求 | 现状 | 影响 |
|---|---|---|---|
| 1 | `world.entities` 标注怪物的攻击类型（远程/近战/爆炸） | 只给 `type: hostile` + `name` | 我目前靠 `name` 查表推断，遇到新怪会归为近战 |
| 2 | 可站立面判定 | 无 | 无法判断「这里能不能站人」，掩体决策只能保守 |

### 需要 C 配合的（阻塞真实环境稳定性）

| # | 需求 | 原因 |
|---|---|---|
| 1 | `descend_decision` 的安全规则在 executor 落实：挖前查下一格，`air` 停、查不到等、水/岩浆停 | 决策层只能给「挖哪」，实际会不会掉进矿洞由执行层决定 |
| 2 | `dig` 后自动走近掉落物（拾取半径约 1 格） | 方块在脚下 2 格时，挖下来的物品会掉到够不着的地方 |
| 3 | `move_to` 后验证「与威胁的距离是否真的拉开」 | 目前 `stalled` 之外没有距离校验，逃跑可能原地踏步 |

### 我给 C 的

- `reason` 字段带意图前缀（`[survive]` / `[craft]` / `[gather]`），便于 recovery 分流
- 决策全部经过 `decode_decision()` 校验后才返回，executor 可信任格式

## 8. 已知限制

1. `path_verified` 恒为 `False`（A 明确不保证路径可达），策略层不知道「能不能走过去」
2. 无法获取实体血量，打几下才知道
3. 不知道怪物朝向与是否已发现玩家
4. 掩体（挖三填一）目前只产出决策，动作原语需执行层实现
5. 真实服务器怪物密度高，纯决策层改进需执行层配合才能验证

## 9. 真实环境试炼记录

为验证策略，在比赛测试服实际运行约 3 小时，目标「挖到铁」，**未成功**。失败原因与修正已整理进 `docs/MEMBER_B_README.md` 第 8 节，此处不重复。核心结论：

> 决策层能正确「知道该做什么」，但执行层的安全动作（拾取跟随、掩体、路径验证）缺失时，真实环境仍然站不住。
