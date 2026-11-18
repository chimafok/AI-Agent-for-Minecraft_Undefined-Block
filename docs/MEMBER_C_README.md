# 成员 C：执行验证、生存紧急处理与连续技能

日期：2026-11-18。开发分支：`feat/member-c-runtime`。

本次按成员 C 分工完成工作台流程的执行、后置验证、有界恢复，并补充死亡/重生、
受伤紧急撤退、连续技能调度与按任务预算恢复会话。
沿用 A 的 Client、完整 world 观察账本和 B 的 `reason/action/args` 决策格式。

- [接口参考](MEMBER_C_INTERFACES.md)列出 Python 接口、两个 CLI 入口的参数差异、执行结果和 JSONL 字段。
- [待修问题与验收](MEMBER_C_ISSUES.md)记录石镐卡点、分工、已知限制和验收条件。

## 模块与调用方式

| 文件 | 责任 |
| --- | --- |
| `harness/mcagent/executor.py` | 参数复核、同 Client 动作锁、前置检查、后置验证、未知结果屏障 |
| `harness/mcagent/skills/crafting.py` | 木板、木棍、工作台、木镐、石镐、熔炉的配方与材料检查 |
| `harness/mcagent/skills/survival.py` | 生命阶段监测、紧急撤退，以及工具、食物和装备检查 |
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
不会把模型输出或取整后的角色位置登记为方块证据。实体移动前按 ID 刷新。
掉落物原观测可用来把完整坐标或实体 ID 绑定到候选，执行前重新查询同维度的同一实体和物品。
使用最新坐标走到 0.5 格内，再以该物品的实际背包增量判断拾取成功。

每次状态改变动作前重新查 status 和 inventory。未就绪、未存活、busy、
材料不足、已知背包满或缺少采石工具时，不发送该动作。
food <= 4 或目标附近已观察风险过高时，暂停采集和移动并回报重规划。
已观测到本轮受伤且当前生命值不高于 10 时，由优先级更高的紧急撤退接管。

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

本轮有新的 `hurt` 事件、生命值下降或动作报告受伤，且当前生命值 **不高于 10 HP** 时，触发
`hurt_emergency`。生命值稳定时，继续由规划器决定普通任务。安全事件积压时会单独暂停并同步事件，
记录 `safety_history_incomplete`。死亡与重生仍优先同步生命阶段。

如果采集确实增加物品且同时触发紧急撤退，仍保留已验证的物品增量，并暂停普通任务。
同一 Client 的执行器共享紧急状态。

### 紧急撤退与交回规划器

1. 刷新状态、背包、事件和敌对实体。旧动作占用锁时，最多尝试主动停止一次，并确认锁已释放。
2. 依据 6 格内已观察到的敌人选择远离威胁的路线。攻击来源未知时，先离开最近受伤的方块，
   再次受伤时用新的位置重新选路。验证前后左右各一格和两格的路，每段允许平走、上一级或下一级。
   台阶额外验证起跳支撑、净空及下落通道。有高低差时逐格移动，并按实际落脚位置重新选路。
3. 角色在已核验的安全地面、6 格内无已观察敌人，并连续至少 2 秒无新伤害时，取得新观察交回
   规划器。血量仍低时，规划器可以按普通任务流程决定是否使用已有食物。

单次恢复最多 30 秒、6 个动作，共享 `max_steps` 和 `max_seconds`。线上撤退暂时受阻时，按原总预算
约每秒用新状态重试，网络请求时间另计。结果不明的撤退改用重新观察后可验证的其他路线。
原未知普通动作在撤退写入前核验。保命后仍缺少确认时，保留普通动作屏障并记录
`survival_recovered_pending`。

`survival_retreat_checks` 记录被拒绝候选的坐标、方块和原因，`survival_action` 记录实际移动核验，
`survival_recovery` 和 `survival_resumed` 分别记录本轮撤退结果与交还。

本轮开发只进行离线验证，线上测试由用户执行。

## 连续技能与模型等待

两种入口启用模型时均默认 `--planning-mode hybrid`。
模型请求沿用客户端网络 timeout（当前默认 90 秒）与整体任务预算。
工作台任务先使用模型决策，再由确定性技能依据最新状态执行后续步骤。
网络请求出错或返回格式错误时，可以回退到同一技能；不会为每个固定动作再次请求模型。
已有材料优先加工；失败的原木目标在技能内冷却 30 秒，再选择其它有观察依据的候选。
每个动作的前后安全检查与效果验证仍然保留。

JSONL 和实时 trace 中的 planning 记录 source（model / skill / skill_fallback）、
elapsed_ms、model_calls 和实际模型 timeout，便于区分模型等待与游戏寻路耗时。
等待模型期间，主线程仍以默认 0.5 秒的等待间隔检查角色状态、事件和附近威胁。
检测到死亡/重生，或受伤且当前生命值不高于 10 HP 时，中断等待、丢弃迟到模型结果并进入本地处理。
推理线程不执行游戏动作，也不会阻止命令行退出；不会为了保命再请求模型思考。
恢复完成时，如果旧模型请求仍未结束，记录 `planning_wait`，沿用任务总截止时间等待旧请求退出。
等待期间继续检查安全。旧决策始终作废，旧请求退出后用全新观察发起下一次决策。
线上模式的模型异常按 1、2、4 秒退避，之后每次最多退避 4 秒，直到取得有效决策或
用尽原任务步数/时间预算。每次重试都从下一轮新观察开始。
轮询请求本身仍受游戏 API 的网络延迟影响，0.5 秒不是端到端反应时间保证。
客户端退出不代表服务端推理立即取消。其它尚未覆盖的目标仍由模型逐步决策，
可选的 --model-timeout 仅供主动指定网络 timeout，不是紧急处理机制。
工作台任务如需逐轮使用模型，添加 `--planning-mode llm`。

## 技能与验证范围

- 合成：使用具体物品 ID，支持常见树种木板、工作台、木棍、木镐、石镐和熔炉。
  配方按期望产物数量计算批次；请求一块木板时，实际配方可产出四块。
  工具和熔炉需要附近有来源可核验的工作台，背包里持有工作台不等于已放置。
- 采集：`dug` 证明目标方块已挖掉，`gained` 提供掉落物候选，并按实际背包增量核验 `collected`。
  铁矿与深层铁矿回报粗铁时可走同一流程。若已挖掉但物品未确认入袋，返回 `partial` 并让规划器处理。
  规划器可用 `expected_item` 指定本轮材料。旧响应缺少 `gained` 时，沿用已知掉落效果进行核验。
- 移动：用重新观察的角色位置按上游步行寻路规则核验。只指定 x/z 时检查水平格距，
  指定 y 时也检查高度并支持上游的近距离直接返回。紧急撤退核验实际落脚方块。
- 放置：显式坐标需要相邻已观察支撑方块；成功后复查方块类型和背包减少。
  自动选址动作响应丢失且没有落点证据时，保持 unknown。
- 生存物品：已知食物通过背包消耗确认，装备通过实际持有或装备槽位确认。
  进食由普通任务的决策触发。
- `window/view` 按可能改变窗口状态的操作串行执行，不自动重放。
  `window/act` 的 put/take、熔炉输入/燃料/输出槽及复杂 GUI 流程留待下一阶段。
  尚未覆盖的状态改变动作明确返回 `unsupported_skill`。

传输超时、HTTP 5xx 或动作结果无法读取时，先标记 unknown，再有限次重新观察。
如果背包或世界证据满足原动作后置条件，可以核验为 success；否则保留未知屏障，
普通任务只允许观察和等待，后续不再询问模型或发送普通游戏动作。
如果同时触发生存紧急分支，允许上述有限保命动作，之后原动作仍不明确就停止普通动作。
会话恢复不会清空未知动作屏障，也不会仅因后来的背包出现目标物品而推定原动作成功。
所有恢复分支均不自动重发原动作。

Runner 跨轮保留同一维度中 30 秒内仍有效的 `find_blocks` 结果和原始 API 证据。
例如，32 格搜索找到的原木即使超出下一轮默认 24 格搜索范围，仍可用于核验移动。
原始时间戳不会因保留而刷新。同坐标以本轮新观察为准，已失效的目标不继承。

已确认失败的移动或采集达到单次方案的恢复限制时，`recovery.reason` 记录为
`target_attempt_exhausted`。下一轮规划器通过 `recent` 收到原动作参数、失败原因和恢复决定，
可以选择新的目标或动作方案。在同一维度和生命阶段，再次提出等价的失败方案时会被跳过，
仍占用步数和时间预算。线上模式下，缺工具、缺材料或缺目标证据等明确失败达到恢复限制时，
记录 `action_attempt_exhausted` 并继续下一轮规划。这类可重新规划的失败不触发连续失败保护。
总任务预算仍有效。未知动作继续走只读核验流程。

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

### 会话恢复与下线条件

两个线上入口只在确认任务完成、总步数或总时间用尽、收到 Ctrl+C 时主动断开并注销。
库调用可用 `Runner(..., keep_connected=True)` 启用按总预算恢复，由调用方管理下线。
`--stop-on-incomplete` 仅用于兼容旧命令。短测时可缩短 `--max-seconds` 或 `--max-steps`。

- 登录、进服、初始背包同步、运行与恢复共享 `--max-seconds`。`--ready-timeout` 设置通用
  Runner 单轮就绪等待上限，演示入口每轮 30 秒。单轮超时后会在剩余总时间内再尝试。
- 死亡/重生、观察失败或未知动作会暂停普通动作。普通会话默认每隔 5 秒重新检查。
  受伤且降至 10 HP 或以下时由紧急撤退接管，暂时受阻时轮询等待最多 1 秒，网络请求时间另计。
  `--session-wait-seconds` 设置单轮恢复时间上限，默认 30 秒，每轮还受任务剩余时间约束。
- 连接丢失时尝试重连，令牌失效时尝试重新认证。重试至少间隔 30 秒，并遵守服务端返回的
  冷却或限流时间。已发出的游戏请求仍受自身的接口超时约束。
- 重生后需重新同步状态、背包、事件和进度。仍有未知普通动作时继续只读核验，有确认结果后
  才可恢复普通任务。角色安全后，仍在进行的旧模型请求按原截止时间等待退出，期间继续检查受伤。
  下一次规划使用最新观察。

JSONL 会记录 `session_paused`、`session_wait`、`session_access` 和 `session_resumed`。
`scope=actions` 表示阶段性暂停，`scope=session` 表示任务预算耗尽或手动停止。`complete`
表示已观察到目标物品达标。启动失败的重试进度显示在终端。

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

工作台演示 `mcagent.member_c_demo --live --llm` 会向本机配置的模型服务发送任务摘要，模型动作限制为
已观察原木的移动/采集、具体木板/工作台合成、观察和等待。摘要不包含账号名称、
聊天原文、原始观察账本、凭据、进度记录或完整动作结果。以下命令最多 8 步、90 秒，目标为新增一个工作台。

默认混合模式的验收命令如下。需要对照逐轮模型规划时，额外添加 `--planning-mode llm`。

```powershell
python -B -m mcagent.member_c_demo --live --llm --max-steps 8 --max-seconds 90 --log ../test/cache/member-c-hybrid-default-live.jsonl
```

验证撤退时，在已授权的测试环境分别观察低血量稳定、受伤后降至 10 HP 或以下、以及安全后继续规划。
检查 `emergency.error.code`、`survival_retreat_checks`、`survival_action.execution.verification` 和
`survival_resumed`。撤退动作计入共享步数预算。

`outcome` 为 `hurt_emergency`、`death_detected` 或 `respawn_detected` 等时，表示保护分支终止任务。
验收成功以 `outcome=complete` 和实际工作台增量为准。

可恢复的故障会显示 `session_paused` / `session_wait`。任务预算用完时输出最终停止原因。
石镐测试使用通用 Runner。此入口的 `--live` 仅用于显示进度，模型使用常规 Observation，
其中可能包含角色标识和聊天事件。线上验收使用自己的配置和授权测试环境。

```powershell
python -B -m mcagent.runner --live --goal "保持存活。缺木材时先用 find_blocks 查找原木，只采集观测确认的原木。按需合成木板、木棍和木镐，制作或使用已观察的工作台。取得镐后采集三块圆石，再合成 stone_pickaxe。动作失败时结合 recent 更换目标或方案。" --goal-item stone_pickaxe --goal-count 1 --max-steps 40 --max-seconds 600 --ready-timeout 60 --session-wait-seconds 30 --log ../test/cache/member-c-stone-pickaxe-planning-live.jsonl
```

背包已有一把石镐时，把 goal-count 改为 2 才能验收新增石镐。本轮没有改写 B 的石镐规划。

指定 Minecraft 进度时，Runner 每轮和动作取得已确认结果后查询服务器的已完成进度，并把指定 ID 写入
`complete.goal_advancement`。目标已解锁时可以立即完成。验收本次新解锁时，使用尚未解锁该进度的角色。

```powershell
python -B -m mcagent.runner --live --goal-advancement minecraft:story/upgrade_tools --max-steps 90 --max-seconds 900 --log ../test/cache/member-c-upgrade-tools-live.jsonl
```

## 本轮验证结果

- 完整离线回归：245 项测试通过。覆盖跨轮搜索证据和失效检查、缺目标证据
  超过恢复窗口后继续规划，以及缺材料反复失败时用完总步数预算。
- 掉落物回归覆盖 8 秒旧观测、执行前位置变化、实体消失或换维度，以及已到达但背包数量未增加。
- 采集与进度回归覆盖铁矿实际入袋、部分完成后继续决策、最后一步解锁进度、未完成或未就绪的进度响应。
- 两个 CLI 入口均覆盖默认 `hybrid` 和显式 `llm`，并验证粗铁任务使用逐轮模型规划。
- 离线新增工作台：完成原木 → 木板 → 工作台，包含已有工作台情况下的增量验收。
- 安全回归覆盖死亡与重生、生命周期同步失败、采集成功但同时受伤、未知动作期间受伤以及模型迟到。
- 紧急撤退回归覆盖 10 HP 边界、稳定低血量继续规划、连续受伤时重新撤退、第二格受阻时先退一格、
  逐格通过高低差与净空核验、逐秒重试、未知撤退改选路线，以及重生后受伤重新接管。
- 会话恢复回归覆盖越过三次检查和 30 秒窗口、重新同步重生状态、等待冷却后重连、
  未知动作只读核验，以及两个线上入口的下线条件与角色锁清理。
  覆盖旧模型请求超过 30 秒后用新观察续跑，模型连续五次故障后成功，以及模型重试耗尽任务时间。
- 混合模式模拟验证：完整 dig → craft → craft 只调用模型 1 次，后两步由技能执行；
  模拟模型超时后同样完成离线任务，无后续模型请求。
- 最新石镐线上轨迹验证了跨轮搜索证据及动作超出恢复额度后继续执行。第 27 轮放置工作台，
  第 28 轮制作木镐，第 31 轮采得一块圆石。第 40 轮后以 `step_budget` 结束，尚未取得石镐。
- 撤退以及等待迟到模型结果后的分支目前以离线回归作为主要验证；线上只据已有轨迹报告通过的步骤。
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
待修问题、负责人和验收见 [成员 C 待修问题与验收](MEMBER_C_ISSUES.md)。

现场使用前优先保留已验证的短任务、脱敏日志和可重现命令。游戏计分仍以服务端
Advancement 裁判记录为准。
