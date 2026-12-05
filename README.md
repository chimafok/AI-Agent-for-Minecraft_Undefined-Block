# Minecraft 竞赛 Harness

面向 Minecraft Java 1.21.11 的 Bot 控制程序。默认 `run` 先准备装备并完成首次下界往返，再做主世界成就。第二次进入下界优先采远古残骸、找下界合金升级模板，备齐后沿原门回主世界锻造护甲并补做成就。观察通道持续更新世界状态，动作通道串行操作，紧急控制可中断危险动作。规则负责选路和核对结果，混合模式可请 Qwen 协助选择候选，决策目标 1 秒，最多等 3 秒。

## 仓库结构

- 运行参数、复测命令和故障排查见 [开发与测试指南](docs/development.md)。战斗场景及判定证据见 [LAN 怪物场景](docs/lan-combat-fixture.md)。
- 流程见 [成就任务线](docs/achievement-route.md)。成就 ID、原始分和接口见 [计分与 API 参考](docs/achievement-scoring-api.md)。
- 宝箱会按维度和坐标保存。地下和下界可顺路开箱，地表在当前小目标完成后回访。取物按未完成任务和补给需求判断。[宝箱回访](docs/achievement-route.md#chest-revisit)
- 实现位于 [mc_harness/](mc_harness/)，回归位于 [tests/](tests/)。模块关系见 [架构设计](docs/architecture.md)，各版本的验收结果见 [变更报告](CHANGE_REPORT.md)，早期方案见 [初版设计](docs/archive/initial-design.md)。
- `.harness/` 存放本地运行状态。历史实测资料归档在 `.harness/archive/`，`.env` 用于本地配置。Git 会忽略本地状态目录和配置文件。

## 安装与快速验证

需要 Python 3.12 或更新版本及 `uv`。在仓库根目录运行以下命令，并在同一 PowerShell 会话执行后面的示例。离线演示使用模拟 API，从空背包推进到铁镐，成功时会输出「目标完成」。

```powershell
$env:PYTHONIOENCODING = 'utf-8'
uv sync --locked
uv run --no-sync python -m mc_harness demo
uv run --no-sync python -m unittest discover -s tests -v
```

## 连接局域网世界

局域网桥接需要 Node.js 20 或更新版本。项目默认从 `.harness/mc-agent-api` 启动 API，以下前三条命令安装已用于联调的 v1.3.27。已有安装时，可跳过这三条命令并把 `--mc-api-dir` 和安装目录加到 `$lanArgs`。桥接自动启动独立的本机 HTTP 服务。把 `$lanPort` 改为 Minecraft「对局域网开放」后聊天栏显示的游戏端口。[赛方 API 仓库](https://github.com/Zyzzyva0381/mc-agent-api) · [Minecraft 局域网联机指南](https://www.minecraft.net/en-us/article/how-play-minecraft-server)

```powershell
git clone https://github.com/Zyzzyva0381/mc-agent-api.git .harness\mc-agent-api
git -C .harness\mc-agent-api checkout --detach 703cf9763abd051d60db602c1c7f22cf9f52718a
npm.cmd --prefix .harness\mc-agent-api install
$lanPort = 51234
$lanArgs = @('--lan-port', $lanPort)
uv run --no-sync python -m mc_harness @lanArgs check-connection
```

默认使用 Microsoft 设备码认证。按终端提示，用拥有 Java 版并能加入多人游戏的 Bot 账号登录。主持者和 Bot 使用不同账号。连接检查会输出「连接就绪」、维度和坐标，随后登出。认证缓存位于 `.harness/lan-microsoft/`。世界允许离线账号时，可把 `--lan-auth offline` 加到 `$lanArgs`。跨电脑联机时，加 `--lan-host` 和主持者的局域网地址。重新开放世界后按聊天栏更新游戏端口。[赛方适配器说明](https://github.com/Zyzzyva0381/mc-agent-api/blob/1ba4c9efd9401c79a76d9a8e15920d2fb4b31780/docs/ADAPTERS.md)

日常采铁使用 `run --goal-item raw_iron`。验收 Bot 能否从空背包自行开采第一块粗铁时，先清空背包和装备，再用 `run --from-empty`。验收默认使用规则模式、时限 20 分钟，终端还会打印本轮 JSONL 路径。

```powershell
uv run --no-sync python -m mc_harness @lanArgs run --from-empty
```

### 从空背包验收七项成就

用尚未取得这七项成就的 Bot，清空背包、主手、副手和装备，再运行下面的计分流程。每次独立测试使用新的 `--run-id`，命令给本轮分配 60 分钟。`run --from-empty` 的验收目标是第一块粗铁。

```powershell
uv run --no-sync python -m mc_harness @lanArgs --run-id lan-advancements-01 run --duration 3600
uv run --no-sync python -m mc_harness --run-id lan-advancements-01 report
uv run --no-sync python -m mc_harness --run-id lan-advancements-01 export .\lan-advancements-01.jsonl
```

报告应列出采石、石镐、铁锭、铁镐、铁制护甲、钻石和钻石护甲。取得首件钻石甲便会触发成就，Bot 仍会继续穿齐四件并留下两颗钻石。时限内会接着走后续任务。要使用混合模式，在 `run` 前加 `--env-file .\.env`，在 `run` 后加 `--mode hybrid`。[测试与通过条件](docs/development.md#怎么测试)

### 采矿与回填验收

已有镐时，可用当前背包启动粗铁测试。以下命令使用上面配置的 `$lanArgs`，时限为 20 分钟。每次独立验收使用新的场次编号。

```powershell
uv run --no-sync python -m mc_harness @lanArgs --run-id lan-ore-01 run --goal-item raw_iron --duration 1200
```

续采叠矿时，Bot 可以规划走到侧面、回填底板再挖上层。符合干燥和支撑条件的正上方矿物可以直接挖。方块挖除与掉落入包分别确认。精确回归命令、场景布局和通过条件见 [采矿回归与 LAN 复测](docs/development.md#采矿回归与-lan-复测)。

Bot 把第一次确认进入矿道前的站位记作矿口，并记住走过的台阶。采矿选路会保留回程底板。有安全支路就绕行，找不到支路时可以沿已核对的矿道短退，再从安全站位找路。目标完成后，若 Bot 仍在矿内且已记录入口，会先返回入口。场次到时仍在返程时，报告会写明尚未到达。[矿道返程与测试](docs/development.md#矿道返程与工作台回收)

### 战斗验收

在获授权的测试世界里，使用 `run --goal-mob zombie` 可以测试指定击杀。`--goal-mob` 支持 `zombie`、`spider`、`skeleton`、`blaze`、`wither_skeleton`、`ghast` 和 `enderman`。LAN 模式下，恶魂目标通过回击它的火球处理。Bot 根据击杀回执、归因死亡事件或近期命中记录，重新查询 64 格内同种实体。目标 ID 从完整查询结果中消失时，记为「目标完成」。证据不足时，场次结果为「击杀待确认」。

普通敌怪要先核对地形可达性，再按各类怪物的威胁距离计入，阈值本身也计入。骷髅的远程判定还会核对射线，实际来袭的弹射物走即时防御流程。能穿过掩体或隔着掩体攻击的敌怪按自身能力判断。

常规接战要求持近战武器、血量至少 12、计入的敌怪不超过两只。满足其他接战条件时，Bot 可以先换上背包里的剑或斧。盾牌可用时举盾后反击，无盾时靠走位寻找机会。苦力怕计入威胁后优先撤离，来不及才举盾。遇到已进入反弹窗口的恶魂火球，可以就地回击。

僵尸猪灵、猪灵和末影人默认中立。疣猪兽、岩浆怪、史莱姆和监守者进入各自的威胁距离时直接躲避。女巫、幻翼和溺尸使用与僵尸相同的近战规则。

潜影贝只在有可达落脚点和畅通挥击视线时主动攻击，否则放过。潜影贝本体不触发撤退，潜影弹进入 3.2 格内时锁定并挥击。

普通敌怪堵住退路时，持近战武器的 Bot 会原地反击挥击范围内的敌怪。副手有盾时先短暂举盾。每次只挥击一下，有安全出口就继续撤离。

撤退时，Bot 持续远离已计入的敌怪，按各自的追击距离扩大扫描范围，连续两次确认脱离后恢复任务。常见撤退阈值为骷髅、蜘蛛和苦力怕 18 格，僵尸类 98 格，烈焰人 54 格，恶魂 112 格，均包含原版生成修正。幻翼和监守者的追击有独立规则，超过距离后仍需扩大扫描确认它们已离开客户端观测范围。[Mojang Java 1.21.11 原版服务端](https://piston-data.mojang.com/v1/objects/64bb6d763bed0a9f1d632ec347938594144943ed/server.jar)

撤退优先用 `move_to` 连续走过已核对的干燥落脚点，可跨越逐格的一格高差。移动时提前读取下一段地形。来箭、近身爆炸和路线偏离可以中断本段移动，切换到紧急避险或重新选路。

6859 的默认测试配装是钻石剑、副手盾和全套钻石护甲。可批量运行，也可单独重跑。 [场景命令与通过条件](docs/lan-combat-fixture.md)

## 连接官方测试服与正式服

官方连接读取 `MC_AGENT_API_URL`、`MC_AGENT_USERNAME` 和 `MC_AGENT_PASSWORD`。API 地址包含 `/api/v1`。混合模式另外读取 `LLM_API_KEY`，默认模型为 `qwen3.6-35b-a3b`。进程环境变量优先，`--env-file` 也支持 `main` 分支使用的 Windows DPAPI 格式。配置样例和模式差异见[开发与测试指南](docs/development.md#连接与配置)。

```powershell
uv run --no-sync python -m mc_harness --env-file .\.env check-connection
uv run --no-sync python -m mc_harness --env-file .\.env run --from-empty
```

上面的 `run --from-empty` 是粗铁验收。运行完整成就路线时，使用下面的正式场次命令。四件钻石甲穿齐并留两颗钻石后，Bot 会亲自开采青金石，再处理岩浆桶与黑曜石。首次下界回程后，第 8 步优先做附魔、播种、钓鱼、睡床和繁殖，桶装鱼可顺路完成。混合模式在必做缺项卡住时每轮至多询问模型一次搜索方向。有效进展会清零，连续三轮无进展会记录缺项并转入第 9 步。具体转进条件见 [第 8 步](docs/achievement-route.md#stage-8)。

正式计分使用裁判公布的起始时间和活动边界。将示例变量换成该场的实际值。`$matchStart` 采用带时区的 ISO 8601 时间。边界格式为 `维度,中心X,中心Z,半径`，主世界边界必填，前往下界时提供公布的 `nether` 边界。最终计分表确定后，用 `--conditional 进度ID` 逐项启用条件分。[计分草案 v2](https://github.com/Zyzzyva0381/mc-agent-api/blob/1ba4c9efd9401c79a76d9a8e15920d2fb4b31780/docs/RULES.md)

第二次下界的备料目标是足够升级剩余护甲的下界合金原料，以及至少一份升级模板。从零开始时可用 16 块远古残骸和一份模板作为回程基准。若裁判确认该场计入全套下界合金护甲，可在运行命令末尾加 `--conditional minecraft:nether/netherite_armor`。[第二趟下界成就表](docs/achievement-scoring-api.md#second-nether-scoring)

```powershell
$matchStart = '2026-12-03T09:00:00+08:00'
$overworldBoundary = 'overworld,0,0,256'
$netherBoundary = 'nether,0,0,128'
uv run --no-sync python -m mc_harness --env-file .\.env --run-id round-1 run --start-at $matchStart --boundary $overworldBoundary --boundary $netherBoundary
uv run --no-sync python -m mc_harness --run-id round-1 report
uv run --no-sync python -m mc_harness --run-id round-1 export .\round-1.jsonl
```

开局前已核实第 8 步的场次限制时，可在 `run` 后追加 `--unavailable-achievement 'minecraft:adventure/sleep_in_bed=裁判确认本场禁用床'`。该参数可重复使用，记录原因并在第 8 步跳过对应任务。已完成成就和得分按服务器回报核对。可用 ID 见 [第 8 步成就表](docs/achievement-scoring-api.md#stage-8)。

## 日志与续跑

`run` 自动显示当前目标、决策、实际动作、结果和等待原因。正式计分默认使用规则模式，时限 8 小时。加 `--mode hybrid` 可在卡关时让模型协助选已核对的备选动作。装备顺序、成就条件及阶段切换由规则负责。每次模型决策最多等 3 秒，遇到危险由安全逻辑接管。旧脚本中的 `mine-iron` 沿用混合模式默认值。

混合模式也会检测移动、装备切换和工作站摆放回收的短循环。相同序列重复三轮，位置、背包和成就仍没有推进时，会记录 `[循环检测]`，暂时排除重复动作，从已校验的备选中脱困。模型超时走规则备选，暂时没有安全备选就继续观察。

默认状态目录为 `.harness/`。`runtime.sqlite3` 保存场次、动作、成就和路线检查点，`lan-microsoft/` 保存认证缓存，`test-logs/` 保存空背包验收日志。续跑、`report` 和 `export` 使用相同的 `--run-id` 与 `--state-dir`，续跑也需保留原连接、目标、边界、计分条件及已声明的场次限制。全局参数放在子命令前。`report` 查看汇总，`export` 将逐条证据写入新 JSONL 文件。

LAN 或私人练习可以在原启动命令的 `run` 后用 `--duration 0` 取消场次时限。续跑时使用原来的 `--run-id` 和 `--state-dir`，会保存新的不限时设置并沿用原进度。

同一场次可恢复已确认的矿道路段、矿洞入口和自用工作站位置。旧场次照常从原进度续跑。有可用的旧落脚记录时可短退，重新确认入口后才可按记录返程。[探路与续跑](docs/development.md#探路与续跑)
