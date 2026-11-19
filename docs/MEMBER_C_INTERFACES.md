# 成员 C 接口参考

`c0185f9` 是早期线下和线上轨迹的验证基线。两个入口启用模型时默认采用 `hybrid` 规划模式。
成员 C 新增执行、恢复和日志接口，继续使用 [成员 A 的 Client 与 world 接口](INTERFACES.md)，
以及成员 B 的 `decide(observation) -> {"reason", "action", "args"}`。
使用方式和验收命令见 [成员 C 运行说明](MEMBER_C_README.md)。

## Python 调用

```python
from mcagent.runner import FakeAPI, Runner, ScriptedPlanner

runner = Runner(FakeAPI(), ScriptedPlanner(), max_steps=10, max_seconds=30,
                log_file="../test/cache/member-c-interface-offline.jsonl")
outcome = runner.run()
```

`Runner(api, planner, ...)` 接受现有 Client 和 Planner。直接传入真实 Client 时，调用方负责登录、就绪检查和下线。
两个真实命令行入口管理本机角色锁及连接，确认目标达成、总预算耗尽或收到 Ctrl+C 时尝试断开并注销。

| `Runner` 参数 | 默认值 | 用途 |
| --- | --- | --- |
| `goal`, `goal_item`, `goal_count` | 工作台任务、`crafting_table`、`1` | 将背包的实际物品数量与目标值比较。验收新增物品可使用初始数量加一。空 `goal_item` 禁用物品完成判定。 |
| `goal_advancement` | `None` | 使用完整进度 ID 作为完成条件。以服务器最新的已完成进度列表为准。 |
| `max_steps`, `max_seconds` | `60`、`900` | 整场任务的轮数和时间预算。失败轮、模型重试轮也占轮数，生存动作额外占相同步数额度。 |
| `log_file`, `live` | 仓库下的 `test/trajectory.jsonl`、`False` | 追加 JSONL，并可在终端显示进度。 |
| `block_types` | `None` | 透传给 A 的本轮方块查询过滤条件。 |
| `executor`, `clock`, `sleep` | 内建执行器、单调时钟、标准等待 | 允许注入执行器和时钟，供离线测试或集成。 |
| `recovery_max_attempts`, `recovery_max_seconds` | `3`、`30` | 同一错误与动作方案的有限恢复额度。线上耗尽该额度后进入重新规划或会话恢复。 |
| `max_failures`, `survival_recovery` | `8`、`True` | 连续失败保护和本地生存恢复开关。线上明确可重新规划的动作失败走下一轮预算。 |
| `keep_connected` | `False` | 按总预算恢复会话和重试规划。真实命令行入口启用。 |
| `session_poll_seconds`, `session_wait_seconds` | `5`、`30` | 普通会话检查间隔与单轮紧急撤退的时间上限。受伤撤退期间的轮询等待最多 1 秒。 |

`run(deadline=None)` 返回结果字符串。`complete` 表示观察证实达到目标。启用 `keep_connected` 时，
`step_budget`、`time_budget` 表示总预算耗尽。可通过 `deadline` 传入同一单调时钟上的绝对截止时间，
使调用方的启动阶段也计入任务时间。Ctrl+C 记录 `interrupted` 并向调用方传递 `KeyboardInterrupt`。
一次 `Runner` 实例保存一场任务的步数、事件游标和近期结果，开启另一场任务时创建新实例。
注入测试时钟时，`Runner`、`Executor` 和 `RuntimePlanner` 需要使用同一单调时钟基准。

### 观察与执行

- `Runner.observe(step)` 返回 `goal`、`step`、`world`、`recent`、`known_positions`。传给规划器的
  `world` 省略原始 `observations`，执行器使用 `runner.world` 内的完整账本。
- `find_blocks`、`get_block` 与放置证据以原 ID、维度和时间戳跨轮保留，限同一维度、最多 30 秒。
  同一格以新观察为准，已失效的记录不继承。`get_block` 可只读查询新坐标，C 核对 API 回传坐标与维度后入账。
  B 的本地策略可附 `observations` 交付同轮探查，也按相同的坐标、维度和时效要求入账。
- `dig` 在执行时遇到已过期的方块证据，会用 `get_block` 重查原坐标。确认仍在同一维度且方块类型相同后，
  才使用新证据挖掘。方块变更返回 `invalid_target`，无法查询时保留 API 错误供重新规划。
- 正式运行每轮读取事件。物品任务每 5 轮读取进度，指定进度时每轮读取，并在动作取得已核验结果后复查。
  进度模式的 Observation 增加 `goal_advancement`，`recent` 按 B 的 24 条上限记录动作、参数、脱敏结果和错误。
  窗口操作保留结构化的 `recent.result`；其他结果可能是截断的 JSON 字符串。重新规划时可能附 `recovery`。
- `Executor(api).execute(decision, world, deadline=None)` 接收三字段决策和完整观察。
  `deadline` 是单调时钟的绝对截止时间。执行结果中的 `status` 如下。

| `status` | 含义 |
| --- | --- |
| `success` | 查询完成或后置条件通过。移动的目标距离已满足时，也可能在原地完成。 |
| `partial` | 已挖掘但待拾取或未取得预期物品，或 `window_partial` 表示一批窗口操作仅完成一部分。 |
| `failed` | 前置条件被拒绝、服务端拒绝，或复查后未满足后置条件。结合 `error.code` 判断原因。 |
| `unknown` | 现有证据不足以确认动作结果。 |

结果包含 `result`、`error`、`verification`、`elapsed_ms`。`result` 和 `error` 可为 `null`。
`verification` 按动作提供 `kind`、`verified`、`attempts`、库存 `before`/`after` 等字段。
`dig` 可选 `args.expected_item` 指定本轮目标物品。这一字段由执行器消费。`verification` 中的 `dug`、
`block_verified`、`collected`、`expected_item` 区分方块变化与入袋结果，同样可在 `recent.verified_dig` 读取。
采集工具要求以 B 的任务图为准。未验证目标物品已入袋时，B 优先追踪已观察到的掉落物实体 ID。
部分动作会附 `executed_args`，紧急情况附 `emergency`。只有响应或验证流程确实产生这些字段时才读取。
`Executor.has_pending` 表示存在未知动作，此时用 `reconcile(world, deadline=...)` 只读核验，
或让 `Runner` 接管恢复。普通任务总是先处理未知动作。

当前已接入 `dig`、`craft`、`move_to`、`place`、`equip`、`use_item`、`window/view`、`window/act`、`wait` 和只读观察。
`craft` 使用具体物品 ID，配方、批次数量和工作台距离按成员 B 的任务图检查。`use_item` 以成员 B 的 `strategy.FOOD_ITEMS` 为准，例如生鸡肉使用 `chicken`；执行器检查背包并验证物品数量减少。

受伤且生命值不高于 10 HP 时，C 接管并调用成员 B 的确定性撤退规划。C 提供地形查询、核验行动并在安全后恢复原任务。若发送前复查未通过，立即按最新观察重新规划单步撤退。服务器确认普通移动中止后，C 在同维度角色空闲时按实际落点结束核验。
`window/act` 的放入和取出操作同时核对操作回执和背包增减。服务器明确返回 `failed_op`、`done` 与窗口快照时，
C 核对已完成步骤并把快照交还给 B 继续冶炼；缺少确认时进入未知结果核验。选择、文字输入、交互和战斗动作以服务端回执为准。

### 恢复与模型适配

| 接口 | 约定 |
| --- | --- |
| `RecoveryPolicy.handle(error, decision=..., now=..., remaining_seconds=..., retry_until_deadline=False)` | 返回 `action`、`reason`、`delay`，由 Runner 选择等待、重查、重新规划或停止。`delay` 以秒计。线上规划失败可启用 `retry_until_deadline`，仍受任务剩余时间约束。 |
| `RuntimePlanner(planner, skill=None, model_timeout=None)` | 对外提供 `decide(observation)`。优先使用传入的技能，技能无法决策时请求模型。被包装的模型需要有效的 `timeout`。 |
| `RunnerLease(username)` | 同一电脑上的角色进程锁。用 `with RunnerLease(username):` 或 `acquire()` / `release()` 包住登录与运行。命令行入口已管理此锁。 |

## CLI 与兼容行为

| 参数 | `mcagent.runner` | `mcagent.member_c_demo` |
| --- | --- | --- |
| 默认运行方式 | 真实游戏和模型。`--offline-demo` 改用模拟器。 | 离线工作台演示。 |
| `--live` | 显示实时进度，连接行为取决于 `--offline-demo`。 | 启用真实游戏。 |
| `--llm` | 无此参数，真实模式使用配置中的模型。 | 与 `--live` 一起启用模型。仅 `--live` 使用固定工作台技能。 |
| `--goal-item` / `--goal-count` | 默认 `crafting_table` / `1`，支持石镐等其他目标。 | 固定验收新增工作台，目标为初始数量加一。 |
| `--goal-advancement` | 使用完整进度 ID，例如 `minecraft:story/upgrade_tools`，与 `--goal-item` 互斥。 | 工作台演示使用物品计数。 |
| `--planning-mode` | 默认 `hybrid`，优先使用工作台技能或成员 B 的策略。显式 `llm` 启用逐轮模型规划。 | 启用模型时默认 `hybrid`，可显式选择 `llm`。 |
| `--max-steps` / `--max-seconds` | 默认 `60` / `900`，线上总时间包括启动和恢复。 | 默认 `12` / `120`，线上时间范围同左。 |
| `--ready-timeout` | 单轮启动就绪等待，默认 `45` 秒。 | 每轮 `30` 秒。 |
| `--model-timeout` | 默认沿用模型客户端超时并受剩余时间约束。 | 模型模式同左。 |
| `--session-wait-seconds` | 单轮生存恢复时间上限，默认 `30` 秒。 | 同左。 |
| `--stop-on-incomplete` | 仅兼容旧命令。 | 同左。 |

通用 Runner 会把精简 Observation 交给现有 Planner。该视图可包含角色用户名、玩家实体信息和聊天事件。
`member_c_demo --live --llm` 经过工作台专用过滤，只发送该验收需要的摘要。
两种入口的模型输入范围分别见 [运行说明](MEMBER_C_README.md#可重现命令)和[待修问题](MEMBER_C_ISSUES.md#通用模型输入范围)。

## JSONL 读取

日志按行追加。用 `run_id` 分隔会话，按 `type` 选择记录。`at` 为 UTC，`step` 为任务轮数。

| 记录类型 | 关键字段 |
| --- | --- |
| `trace` | `observation`、`decision`、`result`、`error`、`execution`，模型模式可附 `planning`。 |
| `recovery` / `reconciliation` | `recovery.action` / `recovery.reason` 或原动作的核验结果。`action_attempt_exhausted` 和 `target_attempt_exhausted` 指单个方案用尽恢复额度。 |
| `planning_interrupted` / `planning_wait` | 旧决策已作废，或正在等待旧请求退出。 |
| `emergency` / `lifecycle` / `survival_recovery` | 紧急原因、新生命状态同步和生存恢复结果。 |
| `survival_action` | 撤退动作包含 `decision.retreat_path`，用 `execution.verification.before_pos` 和 `after_pos` 记录移动前后的落脚位置。 |
| `survival_retreat_checks` | 撤退路线被拒绝时记录 `result.rejected`。含拒绝原因，以及可取得的 `pos` 和 `block`。`result.path` 为选定路线。 |
| `session_paused` / `session_wait` / `session_resumed` | 进入会话恢复、检查结果和继续执行，恢复检查记录任务剩余时间。 |
| `session_access` | `why` 为触发原因，`result` 为 `connect` 或 `login`，失败时附 `error.code`。 |
| `complete` / `stop` | 完成记录含 `goal_item` 或 `goal_advancement`。`stop.scope=actions` 停止普通动作，`scope=session` 结束会话。使用 `why` 和可选 `cause` 定位原因。 |

判断石镐验收时，按同一个 `run_id` 找 `type=complete` 和 `goal_item=stone_pickaxe`，并检查末次
经验证的背包数量达到目标。`trace.execution.status=success` 只表示单轮通过。
