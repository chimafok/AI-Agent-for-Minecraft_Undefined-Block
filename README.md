# Minecraft 竞赛 Harness

面向 Minecraft Java 1.21.11 长时间计分对局的 Bot 控制程序。观察通道持续更新世界状态，动作通道串行操作，紧急控制可中断危险动作。规则负责规划、选路和验证。混合模式可请 Qwen 在可行候选中选一步，目标 1 秒，最多等 3 秒。

- [开发与测试指南](DEVELOPMENT.md)记录本轮改动、代码入口、验收标准和局域网实测结果。
- [优化设计](HARNESS_DESIGN_OPTIMIZED.md)说明四条通道、十三项模块职责和特殊情况处理。[初版设计](HARNESS_DESIGN.md)记录选型和验收计划。

## 安装与快速验证

需要 Python 3.12 或更新版本及 `uv`。在仓库根目录运行以下命令，并在同一 PowerShell 会话执行后面的示例。离线演示使用模拟 API，从空背包推进到铁镐，成功时会输出「目标完成」。

```powershell
$env:PYTHONIOENCODING = 'utf-8'
uv sync --locked
uv run --no-sync python -m mc_harness demo
uv run --no-sync python -m unittest discover -s tests -v
```

## 连接局域网世界

局域网桥接需要 Node.js 20 或更新版本，以及已经安装依赖的 `mc-agent-api`。以下示例把 API 仓库克隆到相邻目录。上游通过独立的临时配置启动，HTTP 监听本机，Minecraft 游戏端口填「对局域网开放」后聊天栏显示的值。[赛方 API 仓库](https://github.com/Zyzzyva0381/mc-agent-api) · [Minecraft 局域网联机指南](https://www.minecraft.net/en-us/article/how-play-minecraft-server)

```powershell
git clone https://github.com/Zyzzyva0381/mc-agent-api.git ..\mc-agent-api
npm.cmd --prefix ..\mc-agent-api ci
$apiDir = (Resolve-Path ..\mc-agent-api).Path
$lanPort = 51234
$lanArgs = @('--mc-api-dir', $apiDir, '--lan-port', $lanPort)
uv run --no-sync python -m mc_harness @lanArgs check-connection
```

默认使用 Microsoft 设备码认证。按终端提示，用拥有 Java 版并能加入多人游戏的 Bot 账号登录。主持者和 Bot 使用不同账号。连接检查会输出「连接就绪」、维度和坐标，随后登出。认证缓存位于 `.harness/lan-microsoft/`。世界允许离线账号时，可把 `--lan-auth offline` 加到 `$lanArgs`。跨电脑联机时，加 `--lan-host` 和主持者的局域网地址。重新开放世界后按聊天栏更新游戏端口。[赛方适配器说明](https://github.com/Zyzzyva0381/mc-agent-api/blob/1ba4c9efd9401c79a76d9a8e15920d2fb4b31780/docs/ADAPTERS.md)

清空 Bot 的背包和装备后，运行从零挖铁。默认使用混合模式，通过 `.env` 读取模型凭据。终端实时显示选定任务、动作参数与结果，并打印本轮 JSONL 日志的完整路径。用 `mine-iron --mode rules` 可做规则模式对照，省略 `--env-file`。

```powershell
uv run --no-sync python -m mc_harness @lanArgs --env-file .\harness\.env mine-iron
```

普通定向练习可以使用现有背包。以下命令把钻石入包作为目标，时限为 30 分钟。每次独立测试请使用新的 `--run-id`。

```powershell
uv run --no-sync python -m mc_harness @lanArgs --env-file .\harness\.env --run-id lan-diamond-01 run --mode hybrid --duration 1800 --goal-item diamond
uv run --no-sync python -m mc_harness --run-id lan-diamond-01 report
uv run --no-sync python -m mc_harness --run-id lan-diamond-01 export .\lan-diamond-01.jsonl
```

## 连接官方测试服与正式服

官方连接读取 `MC_AGENT_API_URL`、`MC_AGENT_USERNAME` 和 `MC_AGENT_PASSWORD`。API 地址包含 `/api/v1`。混合模式另外读取 `LLM_API_KEY`，默认模型为 `qwen3.6-35b-a3b`。进程环境变量优先，`--env-file` 也支持 `main` 分支使用的 Windows DPAPI 格式。配置样例和模式差异见[开发与测试指南](DEVELOPMENT.md#连接与配置)。

```powershell
uv run --no-sync python -m mc_harness --env-file .\harness\.env check-connection
uv run --no-sync python -m mc_harness --env-file .\harness\.env mine-iron
```

在官方测试服从空背包持续测试挖钻石时，使用下面的命令。Bot 会等背包和装备清空后开始，同一场次续跑时沿用这次验证。测试没有总时限，确认至少一颗钻石入包后正常结束。每次实测请保持终端可见，以便查看实时动作。独立 JSONL 日志保存在 `.harness/test-logs/`。需要手动结束时按 `Ctrl+C`。

```powershell
uv run --no-sync python -m mc_harness --env-file .\harness\.env --run-id official-diamond-01 mine-diamond --from-empty
```

从角色当前状态测试制作钻石靴时，在可见的 PowerShell 窗口运行以下命令。Bot 自行采集材料、制作工具，并用 4 颗钻石合成钻石靴。默认启用混合模式，持续运行到钻石靴入包或按 `Ctrl+C` 停止。终端实时打印行动，并在开始时显示本次启动的 JSONL 日志路径。

```powershell
$env:PYTHONIOENCODING = 'utf-8'
uv run --no-sync python -u -m mc_harness --env-file .\harness\.env --run-id official-boots-01 mine-diamond-boots
```

开场背包已有钻石靴时，目标会直接完成。同一角色、同一世界续跑时，沿用 `--run-id` 和 `--state-dir`。新一轮独立测试换一个 `--run-id`。`mine-diamond-boots` 省略 `--run-id` 时，每次启动自动建立新场次。带上对应的场次编号和状态目录可运行 `report` 或 `export`。探路记录的保存和恢复范围见[探路与续跑](DEVELOPMENT.md#探路与续跑)。

在获授权的私人测试服上运行其他物品目标时，使用 `run --practice --duration 1800 --goal-item iron_pickaxe`。正式计分使用裁判公布的起始时间和活动边界。`$matchStart` 采用带时区的 ISO 8601 时间。`$overworldBoundary` 格式为 `维度,中心X,中心Z,半径`。其他维度边界和适用的条件计分项分别追加 `--boundary` 和 `--conditional 进度ID`。[计分草案 v2](https://github.com/Zyzzyva0381/mc-agent-api/blob/1ba4c9efd9401c79a76d9a8e15920d2fb4b31780/docs/RULES.md)

```powershell
uv run --no-sync python -m mc_harness --env-file .\harness\.env --run-id round-1 run --start-at $matchStart --boundary $overworldBoundary
uv run --no-sync python -m mc_harness --run-id round-1 report
```

正式计分默认使用规则模式及时限 8 小时。加 `--mode hybrid` 启用模型。用相同的场次编号和状态目录继续时，沿用原时间窗。`report` 和 `export` 也使用同一组参数。SQLite、认证缓存和本地测试日志默认保存在 `.harness/`。
