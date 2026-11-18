# 成员 B 交付回报

## 1. 程序文件

| 文件 | 说明 |
|---|---|
| `harness/mcagent/strategy.py` | 决策核心：生存、目标、采集、脱困、安全判断 |
| `harness/mcagent/task_graph.py` | 任务图、配方、材料递归展开、成本估算 |
| `harness/mcagent/advancements.py` | 120 个成就评分表（分数/难度/前置） |
| `harness/mcagent/planner.py` | 决策层封装：确定性策略 + 模型客户端 |
| `harness/mcagent/quick_actions.py` | 已知合成链的快捷路径（受目标链约束） |
| `harness/mcagent/escape.py` | 被困时的邻居探查与脱困方向 |
| `harness/mcagent/direct_executor.py` | 直通执行器（调试用，可选启用） |
| `harness/tests/test_strategy.py` | 策略层单元测试 |
| `harness/tests/test_quick_actions.py` | 快捷路径单元测试 |
| `harness/tests/simulate_strategy.py` | 离线模拟器（9 个场景 + 循环检测） |
| `harness/tools/generate_side_plans.py` | 用模型起草支线计划（人工检查后合入） |

## 2. 已验证模型与 API 配置（不含 Key）

```
LLM_BASE_URL = https://api.nju-aia.com/v1
LLM_MODEL    = qwen3.6-35b-a3b
MC_AGENT_API_URL = https://mc-api.windywindie.top/api/v1
```

思考模式（`LLM_ENABLE_THINKING=1`）已支持并能打印 `reasoning_content`，但单次决策 2~5 分钟，**只用于调试，正式跑关闭**。

## 3. Planner 输入 / 输出 schema

### 输入

```python
{
  "goal": "自然语言目标",
  "step": 1,
  "world": {
    "status": {...},            # 位置、血量、饥饿、ready、busy
    "inventory": {"counts": {}}, # 背包物品数量
    "blocks": [...],            # 观察到的方块
    "entities": [...],          # 实体
    "advancements": [...],      # 已完成成就
    "ledger": {...},            # 观察账本（C 转交）
  },
  "recent": [...],              # 最近的决策与结果（判断卡住必须）
  "known_positions": [...]
}
```

**注意**：`recent` 与 `known_positions` 在 observation 顶层，不在 `world` 内。策略层会自行挂载。

### 输出

```python
{"reason": "为什么这么做",
 "action": "dig | move_to | craft | place | window/act | attack | use_item | wait",
 "args": {...},
 "evidence": {...}}   # 可选：计算坐标时必带的 get_block 证据
```

## 4. 任务图与 Advancement 策略

### 任务图

```
TASK_ROUTE = (crafting_table, wooden_pickaxe, stone_pickaxe, iron_ore,
              furnace, iron_pickaxe, torch, diamond, diamond_pickaxe, obsidian)
```

- 配方 26 项，覆盖木/石/铁/钻石工具、防具、熔炉、床、桶
- 采矿掉落建模：`iron_ingot ← raw_iron`、`gold_ingot ← raw_gold`（**修过一次真 bug**）
- 击杀掉落 18 种（末影珍珠、烈焰棒、羊毛、皮革……）
- 成本递归估算：工具前置全部计入（空背包时 `mine_diamond` 成本 76，有铁镐时 3）

### Advancement

- 120 个成就，99 个计分，总分 3385
- 17 个有执行计划（主线 + 检查过的低成本支线）
- 其余 103 个**交给模型**（见下）

支线计划的起草流程：

```
tools/generate_side_plans.py  (模型起草)
  → 自动过滤「物品无法获得」的提案
  → 人工检查语义
  → 通过才写进 ADVANCEMENT_PLANS
```

实测通过率约 10%（89 → 39 → 4），所以模型只能当起草工具。

### 主线 vs 支线

```
主线（12 个，策略层硬编码）  → 0 毫秒，不消耗模型额度
支线（108 个，qwen 模型）    → 策略返回 None 时由 RuntimePlanner 转交
```

## 5. 单元测试结果

```
379 tests, all passing
```

覆盖：配方与材料、成本递归、工具等级、威胁模型、生存决策、脱困、洞穴、支撑检查、快捷路径目标约束、观察账本、思考模式。

离线模拟器（`tests/simulate_strategy.py`）9 个场景全部通过，无死循环。内置两种循环检测（连续重复 + 周期循环），已抓出并修复 2 个真实死循环。

## 6. 可复现决策案例

### 案例一：空背包 → 铁锭（完整链条）

离线模拟，无服务器：

```
00  dig 木头
01  craft 木板
02  craft 工作台
04  place 工作台
05  craft 木棍
07  craft 木镐          ← wooden_pickaxe
08~10 dig 石头 ×3
11  craft 石镐          ← stone_pickaxe
13~25 dig 圆石 ×8
26  craft 熔炉          ← furnace
27  place 熔炉
28  move_to 铁矿附近
29  dig 铁矿
30  dig 煤
31  window/act 熔炼     ← iron_ingot
```

### 案例二：安全判定（0 次模型调用）

```python
# 两只僵尸在 2~3 格
空手   → 挖脚下自保（不硬拼）
铁装   → attack 最近的僵尸（清场后再挖）

# 铁矿在墙里
角色在安全侧（离僵尸更远）→ 挖
角色在僵尸侧              → 换目标/游走

# 挖穿
角色悬空           → 拒绝
挖脚下 + 目标下深渊 → 拒绝
挖侧墙             → 允许
```

### 案例三：挖矿照明

```python
# 火把
携带 <8 + 有煤/木棍  → craft torch ×4
地下 y ≤ 56 + 8 格无火把 → place torch
地面 / 已够亮        → 不插
```

### 案例四：鱼骨巷道不会被误判困住

```
巷道通畅但寻路停滞 → wait（不拆天花板）
巷道被挡           → 挖通目标方向
真被困住           → 挖头顶脱困
```

## 7. 给 A、C 的接口变更

### 已在本分支修改的（需要 A/C 确认）

| 文件 | 改动 | 原因 |
|---|---|---|
| `runner.py` | snapshot 内加 `world["ledger"]`（顶层键不变、不含 `observations`） | A 的契约保持，B 需要账本排序候选 |
| `runner.py` | 观察类型扩到 `LOGS + STATIONS + DIGGABLE` | 否则 B 能挖的方块不在观察里 |
| `runner.py` | 观察并行化（6 请求并发） | 8.3s → 2s |
| `runner.py` | 登录单独 30 秒超时 + 重试 | 登录握手超时拖 2 分钟 |
| `runtime_planner.py` | 技能优先，模型兜底 | 首次强制问模型会浪费 5~90 秒 |
| `executor.py` | 接受 `args.evidence`（get_block 证据） | B 的计算坐标需要可校验 |
| `perception.py` | `observe_world` 并发 | 同上 |

### 需要 A 补充的（不阻塞）

- 观察里提供「脚下 / 头顶」两格数据（否则挖脚下只能靠 get_block 现场查）

### 需要 C 配合的（影响真机稳定性）

- 确认 `world.ledger` 传递生效
- 确认 executor 接受 `evidence` 字段
- 观察并行化在服务器上的稳定性

## 8. 已知限制

| 限制 | 说明 |
|---|---|
| 无跳跃动作 | API 没有 jump，跳搭做不到；垂直移动靠挖台阶 + 寻路跳跃 |
| 末地链未打通 | 下界传送门需要「点燃打火石」，API 语义未验证 |
| 主动绕墙 | 只在角色已在安全侧时生效，不会主动绕行 |
| 战斗能力未知 | 空手/铁装的实战表现需实机验证 |
| 弓箭/盾牌 | 未建模 |

## 9. 真实环境试炼记录

### 试过什么

| 尝试 | 结果 | 学到的 |
|---|---|---|
| Runner + 模式模型（hybrid） | 跑通，但慢 | 首次强制问模型是负收益 |
| 挖铁 16 个 | **失败** | 死在脱困/捡拾/坐标校验上，不是策略逻辑 |
| 洞穴脱困 | 手动成功，自动失败 | 缺脚下方块数据，盲挖必然失败 |
| 铁锭链（离线） | **成功** | 发现 6 个真 bug |

### 真实环境暴露的问题（已修）

1. executor 的 grounded 校验 → 改成「计算坐标 + get_block 证据」
2. 历史 death 事件导致一启动就退出 → 事件游标从当前位置开始
3. `rank_targets` 因缺账本返回 0 候选 → 传 `world.ledger`
4. 观察类型不含工作台 → 放了又重做
5. 挖了不自动捡 → 加 `loot_decision`
6. 坐标 `round` vs `floor` 偏一格 → 全部改 floor
7. 距离用切比雪夫 → 全部改真 3D

### 还没验证的

- 战斗（空手 vs 僵尸、铁装 vs 僵尸的真实胜率）
- 打火石（末地链）
- 服务器对并发观察的稳定性
