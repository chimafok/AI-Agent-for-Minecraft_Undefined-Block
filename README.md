# Minecraft 竞赛 Harness

面向 Minecraft Java 1.21.11 长时间计分对局的 Bot 控制程序。观察通道持续更新世界状态，动作通道串行操作，紧急控制可中断危险动作。规则负责规划、选路和验证。混合模式可请 Qwen 在可行候选中选一步，目标 1 秒，最多等 3 秒。

## 仓库结构

- [mc_harness/](mc_harness/) 存放 Bot 实现，[tests/](tests/) 存放自动回归。
- [开发与测试指南](docs/development.md)包含配置、回归命令和 LAN 场景。[架构设计](docs/architecture.md)记录规划、观测和执行规则。[修改报告](CHANGE_REPORT.md)记录版本与验收结果。[初版设计](docs/archive/initial-design.md)保留历史方案。
- [Minecraft Bot 成就任務線](docs/achievement-route.md)记录已定稿的 13 步比赛计划，[成就分數、觸發條件與 API](docs/achievement-scoring-api.md)提供计分和接口说明。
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

局域网桥接需要 Node.js 20 或更新版本，以及已经安装依赖的 `mc-agent-api`。本分支的联调基准为 API v1.3.21。已有对应版本时，可直接让 `--mc-api-dir` 指向该目录。以下示例把 API 仓库克隆到相邻目录。上游通过独立的临时配置启动，HTTP 监听本机，Minecraft 游戏端口填「对局域网开放」后聊天栏显示的值。[赛方 API 仓库](https://github.com/Zyzzyva0381/mc-agent-api) · [Minecraft 局域网联机指南](https://www.minecraft.net/en-us/article/how-play-minecraft-server)

```powershell
git clone https://github.com/Zyzzyva0381/mc-agent-api.git ..\mc-agent-api
npm.cmd --prefix ..\mc-agent-api install
$apiDir = (Resolve-Path ..\mc-agent-api).Path
$lanPort = 51234
$lanArgs = @('--mc-api-dir', $apiDir, '--lan-port', $lanPort)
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

报告应列出采石、石镐、铁锭、铁镐、铁制护甲、钻石和钻石护甲。当前路线用铁靴和钻石靴完成两项护甲成就。要比较混合模式，在 `run` 前加 `--env-file .\.env`，在 `run` 后加 `--mode hybrid`。[测试与通过条件](docs/development.md#怎么测试)

### 采矿与回填验收

已有镐时，可用当前背包启动粗铁测试。以下命令使用上面配置的 `$lanArgs`，时限为 20 分钟。每次独立验收使用新的场次编号。

```powershell
uv run --no-sync python -m mc_harness @lanArgs --run-id lan-ore-01 run --goal-item raw_iron --duration 1200
```

续采叠矿时，Bot 可以规划走到侧面、回填底板再挖上层。符合干燥和支撑条件的正上方矿物可以直接挖。方块挖除与掉落入包分别确认。精确回归命令、场景布局和通过条件见 [采矿回归与 LAN 复测](docs/development.md#采矿回归与-lan-复测)。

Bot 记住从地表下矿的入口和走过的台阶。采矿选路会保留回程底板。有安全支路就绕行，找不到支路时可以沿已核对的矿道短退，再从安全站位找路。目标完成后，若 Bot 仍在矿内且已记录入口，会先返回入口。场次到时仍在返程时，报告会写明尚未到达。[矿道返程与测试](docs/development.md#矿道返程与工作台回收)

### 战斗验收

在获授权的测试世界里，使用 `run --goal-mob zombie` 可以测试指定击杀。`--goal-mob` 支持 `zombie`、`spider`、`skeleton`、`blaze`、`wither_skeleton` 和 `ghast`。LAN 模式下，恶魂目标通过回击它的火球处理。Bot 读取指定实体的挥击和死亡证据，并观察附近的新掉落。证据不足时，场次结果为「击杀待确认」。

近战会在已核对的地面上保持出手间距。预计远程攻击即将发射时，有盾便提前举盾，无盾则尝试横移到掩体。撤退时会观察按键剩余时间、实际速度和威胁距离，确认安全后继续任务。

## 连接官方测试服与正式服

官方连接读取 `MC_AGENT_API_URL`、`MC_AGENT_USERNAME` 和 `MC_AGENT_PASSWORD`。API 地址包含 `/api/v1`。混合模式另外读取 `LLM_API_KEY`，默认模型为 `qwen3.6-35b-a3b`。进程环境变量优先，`--env-file` 也支持 `main` 分支使用的 Windows DPAPI 格式。配置样例和模式差异见[开发与测试指南](docs/development.md#连接与配置)。

```powershell
uv run --no-sync python -m mc_harness --env-file .\.env check-connection
uv run --no-sync python -m mc_harness --env-file .\.env run --from-empty
```

用 `run` 进行连续成就测试时，Bot 会根据背包、已完成进度和剩余时间选择目标，直到场次时限或手动停止。

正式计分使用裁判公布的起始时间和活动边界。`$matchStart` 采用带时区的 ISO 8601 时间。`$overworldBoundary` 格式为 `维度,中心X,中心Z,半径`。其他维度边界和适用的条件计分项分别追加 `--boundary` 和 `--conditional 进度ID`。[计分草案 v2](https://github.com/Zyzzyva0381/mc-agent-api/blob/1ba4c9efd9401c79a76d9a8e15920d2fb4b31780/docs/RULES.md)

```powershell
uv run --no-sync python -m mc_harness --env-file .\.env --run-id round-1 run --start-at $matchStart --boundary $overworldBoundary
uv run --no-sync python -m mc_harness --run-id round-1 report
```

## 日志与续跑

`run` 自动显示当前目标、决策、实际动作、结果和等待原因。正式计分默认使用规则模式，时限 8 小时。加 `--mode hybrid` 启用模型。自动刷成就时，如果安全且有评分接近的候选，模型会结合分值、背包、剩余时间和下一步选一个成就。终端的 `[成就选择]` 会标出来源。选定后由规则逐步推进，完成或路线走不通时再选。旧脚本中的 `mine-iron` 仍可运行，沿用其混合模式默认值。

混合模式下，同一目标连续两次确认移动失败时，会排除失败落脚点，从绕行、返回已走过的安全站位或改做另一成就等可用选项中重选，结果记在 `[卡关改道]`。如果铁镐和铁靴都可推进、材料和时间够用，模型可以选择一次共备铁锭，完成首项后接续另一项。进入最后五分钟时，普通成就目标会重新比较一次。每次模型决策最多等 3 秒，遇到危险由安全逻辑接管。

混合模式也会检测移动、装备切换和工作站摆放回收的短循环。相同序列重复三轮，位置、背包和成就仍没有推进时，会记录 `[循环检测]`，暂时排除重复动作，从已校验的备选中脱困。模型超时走规则备选，暂时没有安全备选就继续观察。

默认状态目录为 `.harness/`。SQLite 中的 `runtime.sqlite3` 保存场次和动作，`lan-microsoft/` 保存认证缓存，`test-logs/` 保存新验收日志。续跑、`report` 和 `export` 使用相同的 `--run-id` 与 `--state-dir`。要使用仓库外的状态目录，把 `--state-dir` 放在子命令前。

同一场次可恢复已确认的矿道路段、矿洞入口和工作台返程记录。旧场次照常从原进度续跑。有可用的旧落脚记录时可短退，重新确认入口后才可按记录返程。[探路与续跑](docs/development.md#探路与续跑)
