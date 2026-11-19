# 跨分支修改说明（MEMBER B 视角）

这份文档记录 B 在整合过程中**对 A / C 模块做的修改**，以及这些修改为什么必要。
上传到 `codex/integrate-b-c` 时同步更新；涉及 A/C 的条目也应该由对应分支维护者确认。

## 一、对 C（Runtime / Executor）的修改

| 文件 | 修改 | 原因 | 风险 |
|---|---|---|---|
| `harness/mcagent/executor.py` | `_SUPPORTED` 增加 `window/act` | B 的 `smelt` 阶段（状态机最后一环）返回 `window/act`，B 的 executor 原来不认这个动作，熔炼必然被拒 | 低：只放宽白名单，验证走 `window_ops` 分支 |
| 同上 | `_ARGUMENTS` 增加 `"window/act": {"target", "ops"}` | 参数白名单配套 | 低 |
| 同上 | `_prepare` 增加 `window/act` 分支（`spec = {"kind": "window_ops", "ops": ops}`） | 生成验证规格 | 低 |
| 同上 | `_matches` 增加 `window_ops` 分支：`take` 的物品在背包增加即成功 | 熔炼是异步的（10 秒/个），用库存变化作为成功信号比窗口返回值可靠 | 中：如果 `take` 拿走的是输入而不是产物，会被误判；当前 ops 只 take `iron_ingot`，可控 |
| 同上 | 保留 B 的 `drop_pending`、`_ledger_evidence`、`_evidence_target` | B 的决策链依赖 | — |

**没有移植 C 的**：`_probe_block`、`_refresh_dig_target`、`_is_drop`、`_pickup_reference`、`_window_effects_match`、`_window_failure`、`plan_survival_retreat`、`_check_retreat_path`。

理由：B 的 `_verify` 已经用「重试 + 重新观察」覆盖了掉落物延迟；C 的窗口效果匹配依赖 C 的 context spec 结构，移植会牵动 B 的验证链，违反「B 决策链不受损」的前提。
**如果 C 认为这些必须保留，应该在 C 分支单独提一个 PR，由 B 评估后合入。**

## 二、对 A（Perception）的修改

无。B 只用 A 的 `find_blocks` / `get_block` / `get_entities` / `status` 等只读接口，没有改 A 的代码。

## 三、共享文件的修改（B 主导）

| 文件 | 修改 | 影响 |
|---|---|---|
| `harness/mcagent/skills/survival.py` | 用 B 的版本（含 `FOODS`、`FOOD_PRIORITY`、`HEALING_FOODS`） | 覆盖了 C 的版本（C 的 `EMERGENCY_HEALTH`/`QUIET_SECONDS` 常量没有模块引用，已确认安全） |
| `harness/mcagent/skills/crafting.py` | 用 B 的版本（与 C 的符号一致，无差异） | 无 |
| `harness/mcagent/runner.py` | 恢复 `SESSION_END_OUTCOMES` 常量 | C 的会话工具读取它 |
| `harness/tests/test_member_c_demo.py`、`test_session_runtime.py` | **删除** | 断言 C 的 runner 内部符号（`SessionAccess` 等），B 的 runner 没有；按「B 为基准」移除 |

## 四、C 报告的两个问题（`smelt-iron-bc-20261119-152112.jsonl`）

1. **`stalled`（寻路 8 秒无进展）** —— C 侧 pathfinder 问题。B 的应对：`path_failed` 后不再原地等待，改为朝目标挖或换方向（`strategy.decide` 的 trapped 分支）。
2. **`missing_tool: 需要 wooden_pickaxe`** —— B 的 bug，已修：`current_stage` 和 `stage_decision` 把木镐设为硬前置（没木镐先做木镐，再做石镐）。

## 五、合并原则

- **B 的决策链优先**：`strategy.py`、`runner.py` 的决策/恢复流程以 B 为准。
- **C 的 runtime 接口**：只做兼容性适配（白名单/常量），不改 C 的验证语义。
- 冲突解决：6 个文件用 B 版本，适配 2 处（`SESSION_END_OUTCOMES`、木镐前置）。

## 六、需要 A 补的字段（2026-11-19）

status / get_block 目前没有光照等级。B 的本地桥接可以返回 mineflayer 的
lock.light（已验证：地下 light=0），但伺服器的 A 接口没有这个字段，因此：

- 本地：	orch_decision 用 status.light < 8 判断刷怪风险。
- 伺服器：仍回退到 y < 56 的深度启发式。

**建议 A 在 status 和 get_block 的返回里补 light（0-15）**，两边就能用同一套
刷怪判断。
