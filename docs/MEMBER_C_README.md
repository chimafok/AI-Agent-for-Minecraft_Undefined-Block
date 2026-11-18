# 成员 C：执行验证、生存紧急处理与连续技能

日期：2026-11-18。开发分支：`feat/member-c-runtime`。

本次按成员 C 分工完成工作台流程的执行、后置验证、有界恢复，并补充死亡/重生、
受伤紧急分支、补血/撤退恢复、连续技能调度与任务未完成时的在线监看。
沿用 A 的 Client、完整 world 观察账本和 B 的 `reason/action/args` 决策格式。

## 模块与调用方式

| 文件 | 责任 |
| --- | --- |
| `harness/mcagent/executor.py` | 参数复核、同 Client 动作锁、前置检查、后置验证、未知结果屏障 |
| `harness/mcagent/skills/crafting.py` | 木板、木棍、工作台、木镐、石镐、熔炉的配方与材料检查 |
| `harness/mcagent/skills/survival.py` | 生命阶段监测、撤退/进食/回血恢复，以及工具、食物和装备检查 |
| `harness/mcagent/recovery.py` | 错误分类、等待、重查、重规划建议、次数及时间限制、日志脱敏 |
| `harness/mcagent/state.py` | 跨进程角色锁与安全事件游标；当前尚不提供 checkpoint |
| `harness/mcagent/runtime_planner.py` | 模型请求预算、连续技能调度、超时回退与规划耗时记录 |
| `harness/mcagent/runner.py` | 主循环、目标数量、恢复调度、预算、JSONL 与 Ctrl+C 记录 |
| `harness/mcagent/member_c_demo.py` | 默认离线、显式启用的线上新增工作台验收 |

```python
from mcagent.executor import Executor

executor = Executor(client)
execution = executor.execute(decision, runner.world, deadline=deadline)
# execution.status: success / failed / unknown
# result / error / verification / elapsed_ms；触发紧急分支时附带 emergency
```

必须交接完整 `runner.world`。给 Planner 的精简 world 没有原始 observations，
不能用它验证坐标的来源。执行器使用 A 的 rank_targets 复核来源、维度及新鲜度，
不会把模型输出或取整后的角色位置登记为方块证据。实体移动前按 ID 刷新，
掉落物使用刷新后的坐标和拾取距离。

每次状态改变动作前重新查 status 和 inventory。未就绪、未存活、busy、
材料不足、已知背包满或缺少采石工具时，不发送该动作。
food <= 4 或目标附近已观察风险过高时，暂停采集和移动并回报重规划。
低血量、近期受伤与角色近身威胁另由优先级更高的紧急分支处理。

## 死亡、重生与受伤紧急分支

正式循环每轮查询 events，在动作前后补查安全事件；不再等到每三轮才发现生命阶段变化。
首次 spawn 视为正常进服。出现 death、后续新 spawn/respawn 或明确 dead 错误时，
即使最新 alive 已恢复为 true，也先停止普通动作，不把重生当成普通状态恢复。

确认生命阶段变化后，清除旧目标坐标、近期任务记录、旧进度缓存和旧未知动作上下文，
只读重查 status、inventory、advancements。同步失败明确写入 lifecycle.synchronized.errors，
未知库存不会伪装成确定数量。会话 events_seq 保持单调，不因重生重置为零。
原目标数量不会偷偷改写。线上持续会话在取得新生命阶段的完整状态、满足生存条件并经过
无伤观察期后，才允许依据新观察继续原目标；不是执行旧生命阶段的迟到决策。
短测模式仍在生命阶段改变时返回，重新启动演示才建立新目标基线。

以下情况暂停普通任务，先进入本地紧急处理：

- 新的 hurt 事件、连续状态中生命值下降，或动作返回 interrupted_by=hurt / cause=hurt：
  `hurt_emergency`。
- 当前生命值不高于 6：`low_health`；如同时观察到血量下降，优先记录受伤原因。
- 角色 3 格内出现有新鲜 API 来源的敌对实体：`nearby_hostile`。
  判断角色周围威胁，不只依赖目标方块的风险分。
- 事件窗口存在尚未消费的积压，无法确认生命周期：`safety_history_incomplete`。

事件接口暂时不可用时有限等待，期间不调用模型、不发送普通游戏动作。
紧急分支优先于未知动作核验和目标完成，避免核验期间继续掉血。
如果采集确实增加物品，同时被伤害打断，仍保留 status=success 与 verified=true 的效果证据，
另附 emergency 并进入恢复处理，不把一次资源成功当成可以继续冒险的许可。
同一 Client 的其它 Executor 不能绕过已经触发的紧急状态。

### 补血与撤退

`hurt_emergency`、`low_health`、`nearby_hostile` 默认交给确定性恢复控制器，
无需等待模型回复。无法确认安全历史及死亡/重生时停止普通动作，交由会话层监看。

1. 刷新状态、背包、事件与敌对实体。若旧动作仍 busy，最多主动 stop 一次，
   必须确认 released=true；不能确认锁释放就结束本轮。
2. 6 格内有新鲜来源的敌对实体时，先撤退。候选只取当前高度、沿一个轴最多两格的
   近邻位置，按远离已观察威胁排序。通过 get_block 检查每个中间格和终点的地面、
   脚部及头部空间；只走已覆盖的实心地面与可通行空间，不跨未知地形、悬空或障碍。
   发送前再检查路线与威胁距离，动作后查询真实位置验证；没有可验证路线就停止。
3. 确认当前站立位置，且 6 格内没有观察到敌对实体后，使用背包已有的安全食物。
   根据实际饥饿值决定是否继续进食；普通食物饱食时不用，金苹果/附魔金苹果允许
   饱食使用，但每次恢复最多使用一个，随后等待实际回血。
4. 通过库存减少确认吃过食物，每秒重新观察血量、饥饿、伤害事件和威胁。
   吃完不等于恢复成功；只有 health >= 8、food >= 6、6 格内无已观察敌对实体，
   并连续至少 2 秒无新伤害，才解除警报、刷新观察并继续原任务。

每次恢复最多 30 秒、最多 6 个恢复动作，主动 stop 也占用可用动作额度；
同时受整个任务的 max_steps/max_seconds 限制。没有食物时只观察实际自然恢复，
不会假设必然回血；低血量、饥饿不足且没有恢复迹象时提前返回 survival_no_food。
恢复期间没有回血、再次死亡、无法确认动作效果或预算耗尽时停止该恢复动作周期。
线上默认保持连接并监看，不会因此进入 finally 下线；短测模式则返回并清理会话。
当前不包含自动找食物、战斗、跨高度逃生或主动重生。

恢复写入前，只核验一次原未知动作；有后置效果证据才解除其屏障，绝不重放原动作。
恢复产生的新物品或位置不用于倒推原动作成功。保命后原动作仍不明时，以
`survival_recovered_pending` 停止；只有确认生命阶段改变时才直接废弃旧动作。
恢复日志包括 survival_stop、survival_action、survival_wait、survival_pending_resolved、
survival_recovery 和 survival_resumed。任务结束时的 stop 记录中，survival_reason 给出恢复失败原因，
例如 no_verified_retreat、survival_no_food、survival_action_unknown、survival_time_budget。

本轮开发只进行离线验证，线上测试由用户执行。

## 连续技能与模型等待

正常命令行入口默认 planning-mode=hybrid，一般任务不额外施加 5 秒短超时，
沿用模型客户端原有网络 timeout（当前默认 90 秒）与整体任务预算。
工作台任务首次使用模型决策，后续采木、木板和工作台步骤由确定性技能依据最新状态连续执行。
网络请求出错或返回格式错误时，可以回退到同一技能；不会为每个固定动作再次请求模型。
已有材料优先加工；失败的原木目标在技能内冷却 30 秒，再选择其它有观察依据的候选。
每个动作的前后安全检查与效果验证仍然保留。

JSONL 和实时 trace 中的 planning 记录 source（model / skill / skill_fallback）、
elapsed_ms、model_calls 和实际模型 timeout，便于区分模型等待与游戏寻路耗时。
等待模型期间，主线程仍以默认 0.5 秒的等待间隔检查角色状态、事件和附近威胁。
一旦游戏 API 返回受伤、死亡/重生或近身威胁证据，就中断等待、丢弃迟到模型结果并进入紧急处理。
推理线程不执行游戏动作，也不会阻止命令行退出；不会为了保命再请求模型思考。
恢复完成时，如果旧模型请求仍未结束，以 survival_recovered_waiting_model 暂停动作并监看，
旧请求结束后才可能续跑，不叠加第二个请求，也不执行迟到的旧决策。短测模式直接返回。
轮询请求本身仍受游戏 API 的网络延迟影响，0.5 秒不是端到端反应时间保证。
客户端退出不代表服务端推理立即取消。其它尚未覆盖的目标仍由模型逐步决策，
可选的 --model-timeout 仅供主动指定网络 timeout，不是紧急处理机制。
需要对照逐动作模型行为时，可显式选择 `--planning-mode llm`。

## 技能与验证范围

- 合成：使用具体物品 ID，支持常见树种木板、工作台、木棍、木镐、石镐和熔炉。
  配方按期望产物数量计算批次；请求一块木板时，实际配方可产出四块。
  工具和熔炉需要附近有来源可核验的工作台，背包里持有工作台不等于已放置。
- 采集：实际背包增加才能确认获得资源。石头等需要镐；破坏石头但没有圆石增量
  会被判为后置条件失败。当前掉落规则以基础木材、石头、煤等已覆盖场景为主，
  不保证丝触、特殊战利品或所有方块规则完整。
- 移动：重新查询实际角色位置，根据水平或三维距离核验到达，避免只相信响应坐标。
- 放置：显式坐标需要相邻已观察支撑方块；成功后复查方块类型和背包减少。
  自动选址动作响应丢失且没有落点证据时，保持 unknown。
- 生存物品：已知食物通过背包消耗确认，装备通过实际持有或装备槽位确认。
  确定性恢复覆盖上述局部地面撤退与进食；通用战斗及其它状态效果尚未覆盖。
- `window/view` 按可能改变窗口状态的操作串行执行，不自动重放。
  `window/act` 的 put/take、熔炉输入/燃料/输出槽及复杂 GUI 流程留待下一阶段。
  尚未覆盖的状态改变动作明确返回 `unsupported_skill`。

传输超时、HTTP 5xx 或动作结果无法读取时，先标记 unknown，再有限次重新观察。
如果背包或世界证据满足原动作后置条件，可以核验为 success；否则保留未知屏障，
普通任务只允许观察和等待，后续不再询问模型或发送普通游戏动作。
如果同时触发生存紧急分支，允许上述有限保命动作，之后原动作仍不明确就停止普通动作。
持续监看不会清空未知动作屏障，也不会仅因后来的背包出现目标物品而推定原动作成功。
所有恢复分支均不自动重发原动作。

## Runner 行为与兼容

Observation 与 Decision 的外层格式保持不变。JSONL 增加 execution 和 run_id，
并记录 observation_error、recovery、reconciliation、planning_interrupted、emergency、lifecycle、survival_recovery 等事件。已知密码、API Key、
Token、Authorization 字段和 Bearer 字符串在记录与终端输出前脱敏。

主程序默认仍以背包拥有目标物品作为完成条件；`--goal-count N` 可指定目标数量。
成员 C 演示会在登录后记录初始工作台数量，把目标设为初始值 + 1，避免已有工作台
使新制作任务在第一步直接通过。不同运行通过 run_id 区分。

正式 Runner 和成员 C 演示在登录前取得操作系统角色锁，同一电脑上同名角色的
这两个入口不能同时启动。锁文件使用用户名哈希，放在系统临时目录，不包含凭据。
外部旧脚本、其它电脑上的进程及自行登录的第三方控制程序不在该本地锁控制范围。

时间预算在循环、动作前、验证与恢复等待处检查。已开始的网络或模型调用仍受各自
timeout 约束，不能硬取消服务器已接收的动作。

### 任务未完成时保持连接

两个线上入口默认启用持续会话，`Runner(..., keep_connected=True)` 也可显式启用。
直接调用 `Runner(...)` 的默认值仍为 False，保留现有有界返回接口；Observation 与
Decision 格式、A 的 Client/感知/探索和 B 的 Planner/策略均不改动。

- 已登录但尚未 ready：使用同一 Client 等待，不重新登录、connect 或断开游戏。
- 无食物、恢复失败、暂时不可观察：停止普通动作，每 5 秒只读监看一次。
  观察到血量等条件恢复后可继续；有新增安全食物时，最多再尝试 3 次现有有界进食恢复。
- 死亡/重生：废弃旧动作和坐标，等待 ready/alive/idle，重新取得背包、事件与进度。
  满足血量、饥饿、安全距离和无伤期后，有剩余动作预算才续跑。
- 未知动作、模型/决策反复失败或尚未结束的旧模型请求：保持对应屏障，不反复发模型请求
  或重放动作。无法确认解除条件时，保持在线等待用户中止。
- max_steps/max_seconds 是整个会话的动作预算，暂停所用时间也计入，不自动重置。
  预算用完后只监看，不再规划或发送普通/恢复动作；有可靠新观察确认目标完成时才返回成功。
- 任务完成才正常返回并下线；Ctrl+C 表示用户主动中止，也会清理连接及角色锁。
  配置/登录失败仍报告错误。服务端踢出、网络断线、Token 失效或死亡循环冷却不能靠本地
  保持进程来保证游戏在线；程序不主动重连，不绕过服务端冷却和保护。

日志增加 session_paused、session_wait、session_resumed。`stop.scope=actions` 表示停止
动作但会话继续，`stop.scope=session` 表示短测结束或用户中止。启动阶段尚未建立任务基线时，
等待状态输出到终端；任务建立后的监看写入同一 JSONL 和 run_id。

需要原有“未完成也下线”的有限线上短测时，添加 `--stop-on-incomplete`。
离线演示始终使用有界返回，不会保持在线等待。缺食物时主动寻找资源与任务策略仍由 A/B
提供，本次只实现 C 的暂停、同步、恢复和连接生命周期管理。

## 可重现命令

在仓库 `harness` 目录执行：

```powershell
python -B -m unittest discover -s tests -q
python -B -m mcagent.runner --offline-demo --max-steps 10 --log ../test/cache/member-c-runner.jsonl
python -B -m mcagent.member_c_demo --max-steps 10 --max-seconds 30
```

已授权测试环境的固定规划器验收，不调用模型：

```powershell
python -B -m mcagent.member_c_demo --live --max-steps 8 --max-seconds 90 --log ../test/cache/member-c-scripted-live.jsonl
```

真模型验收入口为 `--live --llm`，会向本机配置的模型服务发送任务摘要，并限制为
已观察原木的移动/采集、具体木板/工作台合成、观察和等待。摘要不包含账号名称、
聊天原文、原始观察账本、凭据、进度记录或完整动作结果。本次已明确授权使用
`https://api.nju-aia.com/v1` 的 `qwen3.6-35b-a3b`，最多 8 步、90 秒，目标为新增一个工作台。

用户执行连续技能模式的命令：

```powershell
python -B -m mcagent.member_c_demo --live --llm --planning-mode hybrid --max-steps 8 --max-seconds 90 --log ../test/cache/member-c-recovery-live.jsonl
```

恢复测试前确认角色背包已有安全食物（例如面包、熟肉）。先在可操作、脚下实心的环境测试；
初始低血量会自动触发恢复。检查日志中的 use_item 库存消耗、move_to 实际位置、
survival_recovery.result.health_before/health_after 以及 survival_resumed；没有触发危险的正常运行
只能验收普通流程，不能证明撤退或补血分支经过线上验证。
恢复动作占用同一 8 步预算，可能出现已经保命但工作台任务因步数耗尽未完成。

仅诊断每步模型决策时，将 planning-mode 改为 llm。紧急停止通常早于步数或时间预算，
outcome 为 hurt_emergency、death_detected、respawn_detected 等时，表示保护分支终止任务，
不代表工作台制作通过。

上述失败 outcome 仅会在 `--stop-on-incomplete` 短测模式返回；默认线上模式会显示
session_paused/session_wait，继续保留连接。石镐测试继续使用通用 Runner：

```powershell
python -B -m mcagent.runner --live --planning-mode llm --goal "保持存活，按需获取材料、制作并放置工作台、制作木镐、采集圆石，最后制作一把石镐；只使用实际观察到的坐标。" --goal-item stone_pickaxe --goal-count 1 --max-steps 40 --max-seconds 600 --log ../test/cache/member-c-stone-pickaxe-live.jsonl
```

背包已有一把石镐时，把 goal-count 改为 2 才能验收新增石镐。本轮没有改写 B 的石镐规划。

## 本轮验证结果

- 完整离线回归：224 项测试通过，其中本轮新增 16 项持续会话场景。
- 离线新增工作台：完成原木 → 木板 → 工作台，包含已有工作台情况下的增量验收。
- 新增回归覆盖：alive=true 但出现 death→spawn、规划期间重生、生命周期同步失败、
  采集成功但同时受伤、未知动作期间低血量/死亡、近身敌对实体、网络错误回退与目标冷却。
  另覆盖模型尚未返回时发生受伤、死亡/重生或近身威胁，确认中断等待且不执行迟到决策。
- 生存恢复回归：进食后观察真实回血并继续制作、无食物但自然回血、已验证地面撤退、
  悬空/头部障碍拒绝移动、缺食物、吃过但不回血、饱食时只用一个金苹果、
  busy 主动停止与锁未释放、事件积压、食物响应丢失不重放、原未知动作不被恢复效果覆盖、
  恢复中死亡、共享步数预算，以及旧模型请求未结束时不发第二次请求。
- 持续会话回归：无食物不退出、真实状态恢复后续跑、观察到新食物后调用已有进食技能、
  死亡后重新同步、进度同步失败不续跑、动作预算不重置、未知动作屏障、旧模型结束后才续跑、
  启动未就绪/背包同步失败不重新登录，以及两个线上入口仅在完成或 Ctrl+C 后关闭连接。
- 混合模式模拟验证：完整 dig → craft → craft 只调用模型 1 次，后两步由技能执行；
  模拟模型超时后同样完成离线任务，无后续模型请求。
- 本轮新增生存恢复、安全及连续技能功能只进行了离线验证，线上测试由用户执行。
- 基础版本的固定规划器线上验收曾在授权环境通过。依次采集 birch_log、合成 4 块
  birch_planks、合成 1 个 crafting_table；3 步全部通过背包增量验证，工作台 0 → 1。
- 首次线上尝试在显示简体中文决策时遇到 cp950 编码错误，尚未发出游戏动作；
  命令行现统一 UTF-8，并补充旧编码输出流回归测试，重试后通过。
- 基础版本的真模型线上验收曾按授权范围执行，目标未通过：3 次模型决策、5 轮循环。
  移动经过位置核验；无木板时的合成要求被材料检查拦截，未发出合成请求。
  随后的原木采集结果未确认，之后两轮只重查状态和背包，最终因恢复次数耗尽停止。
  工作台仍为 1，目标为 2；没有重放采集，也没有继续发送新游戏动作。
- 只读诊断确认最后目标仍为 birch_log、库存没有原木增加，并观察到角色生命值下降。
  旧轨迹没有保留原始未知原因，无法据此确定根因；现已将脱敏原始错误保存到
  `execution.verification.uncertainty`，并补充打断动作的核验回归测试。
  该轮验证了保护路径，但不作为真模型完整成功流程的证据。

参考用户提供的 A 测试轨迹，新增了泛称 planks、木镐材料不足、挖石无掉落、
已有工作台误判完成等回归场景。原始用户轨迹没有复制到仓库。
线上日志在被 Git 忽略的 `test/cache/`，不包含在源码提交中。

## 与完整成员 C 分工的差距

本次完成 C1、C4、C5 的基础执行与恢复闭环，并实现 C2 的基础合成和生存检查。
后续继续完成：容器/熔炉 GUI 技能、自动补捡与更完整的生存策略、带来源和新鲜度的
长期任务状态、checkpoint 及重启同步、独立 metrics/p50/p95、工具/GUI 的真服验收和
长时间故障注入测试。当前执行耗时已写入每轮 execution，但尚未提供完整指标报表。

现场使用前优先保留已验证的短任务、脱敏日志和可重现命令。游戏计分仍以服务端
Advancement 裁判记录为准。
