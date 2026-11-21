# 开发与测试指南

本分支 `codex/harness-from-scratch` 独立实现 Minecraft 竞赛 Harness。架构参考 `ds/new-model` 的共享快照、模块职责和动作互斥策略。游戏版本为 Java 1.21.11，计分按草案 v2。局域网实测使用 `mc-agent-api` 1.3.16。安装命令和启动示例见 [README](README.md)。

## 本轮开发改动

| 改动 | 对运行的影响 |
| --- | --- |
| 两种连接方式 | 官方测试服和正式服使用配置的 HTTP API。局域网练习自动启动本地 `mc-agent-api`，用 `direct` 适配器进入已开放的世界，支持 Microsoft 设备码和获准的离线登录。 |
| 两路找矿 | `find_blocks` 快速收集暴露矿，后台 `get_block` 从 Bot 所在方块向外分批扫描 25 × 25 × 25 的立方体。两路合并按坐标去重，再检查站位、矿面、积水和敌情。移动时复用重叠区域，石料只保留约 5 格内的候选。 |
| 采矿与补给 | 优先沿干燥岩层开短巷或台阶，避开积水和敌对生物集中的洞穴。安全时在地表准备约 3 根原木等量的木料，沿途顺手备煤至 2 块。熔炉依次优先使用煤炭、木炭和木板。有可达熔炉时，可以利用其中的余料。 |
| 工具与工作站 | 镐剩余耐久约 20% 时尝试提前换镐或做备用。石镐还能用且正在准备铁镐时，保留合成所需的最后两根木棍。离开工作区时可回收自己放置、已使用的工作站，熔炉须已停火且三个槽位均为空。 |
| 生存与移动 | 单个近身威胁可触发接管，最多两只近处生物提供有界加成。受伤后优先退到有支撑的已走路点，危险解除后再继续。正常移动用 `move_to`，特定脱困场景可短时用 `control`，再核对实到位置。 |
| 执行与日志 | 动作发送前保存意图，结束后用位置、方块、背包或容器核对。未知回执先核对再考虑重试。`mine-iron` 会实时打印动作和结果，并写入独立的 JSONL 日志。 |
| 模型时限 | Qwen 使用非思考模式，从规则生成的候选中返回一个 ID。决策目标 1 秒，最多等 3 秒，每个凭据同时最多 1 个在途请求。危险、超时或只有一个候选时由规则推进。 |

已实现采石、石镐、铁锭、铁镐、铁制护甲、钻石和钻石胸甲七条计分路线。正式计分按裁判时间窗与进度 ID 去重，场内其他进度能否计分由草案及场次配置决定。[草案 v2](https://github.com/Zyzzyva0381/mc-agent-api/blob/1ba4c9efd9401c79a76d9a8e15920d2fb4b31780/docs/RULES.md)

## 代码入口

| 位置 | 职责 |
| --- | --- |
| [`mc_harness/__main__.py`](mc_harness/__main__.py)、[`config.py`](mc_harness/config.py)、[`lan.py`](mc_harness/lan.py) | 解析命令、加载凭据、建立官方连接或启动局域网桥接。 |
| [`world.py`](mc_harness/world.py)、[`probe.py`](mc_harness/probe.py) | 发布共享快照，缓存背包和方块查询，扫描矿层、检查前方两格及下方支撑。 |
| [`strategy.py`](mc_harness/strategy.py)、[`safety.py`](mc_harness/safety.py) | 回推材料和工具，生成资源、移动或生存候选，评估附近威胁。 |
| [`runtime.py`](mc_harness/runtime.py)、[`model.py`](mc_harness/model.py) | 编排四条通道，决定采用规则或模型候选，核对进度和终止条件。 |
| [`api.py`](mc_harness/api.py)、[`execution.py`](mc_harness/execution.py)、[`journal.py`](mc_harness/journal.py) | 请求公开 API，检查动作前置条件，处理 `/stop`、结果核对及日志导出。容器查询 `window/view` 也经过动作通道。 |
| [`tests/`](tests/) | 离线模拟和回归测试，覆盖连接配置、采矿、熔炼、换镐、模型截止与受伤中断。 |

改采矿时从 `Probe.ore_candidates`、`Strategy.gather` 和 `safe_ore_face` 顺着看。规划优先消费观察通道缓存，动作执行前再核对会随时间变化的安全条件。新增有副作用的动作时同时定义开始前需要满足的条件、能验证成功的证据，以及未知结果如何处理。完整模块关系见 [优化设计](HARNESS_DESIGN_OPTIMIZED.md#1-整体架构与四条通道)。

## 连接与配置

可以在本机的 `harness/.env` 中按以下格式填写，或者在进程环境变量中设置同名字段。显式使用 `--env-file` 时，文件应为 UTF-8。路径、密码和 Key 均填自己的值。

```dotenv
MC_AGENT_API_URL=https://your-game-api.example/api/v1
MC_AGENT_USERNAME=YourBot
MC_AGENT_PASSWORD=your-game-password
LLM_API_KEY=your-model-key
LLM_BASE_URL=https://api.nju-aia.com/v1
LLM_MODEL=qwen3.6-35b-a3b
```

| 运行方式 | 需要的配置 |
| --- | --- |
| 官方规则模式及官方连接检查 | `MC_AGENT_API_URL`、`MC_AGENT_USERNAME`、`MC_AGENT_PASSWORD`。 |
| 官方混合模式 | 官方游戏凭据及 `LLM_API_KEY`。`LLM_BASE_URL` 和 `LLM_MODEL` 可用上面的默认值。 |
| 局域网规则模式及局域网连接检查 | Node.js 20+、装好依赖的 `mc-agent-api` 路径及 Minecraft 局域网游戏端口。 |
| 局域网混合模式 | 局域网连接参数及 `LLM_API_KEY`。本地桥接生成临时 HTTP 凭据。 |

原 `main` 的 `dpapi:v1:` 密文可用于文件中的 `MC_AGENT_PASSWORD` 或 `LLM_API_KEY`，通常需要原 Windows 电脑和账户。更换环境时提供本机可用的凭据。提交代码时，`.env`、认证缓存、运行数据库和原始 JSONL 留在本地。[Windows DPAPI 文档](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata)

## 怎么测试

按下面的顺序测试。进入真机前准备可独立操作的 Bot 和获授权的生存世界。记录游戏版本、上游 API 版本、场次编号、模式、初始背包以及结束原因，便于别人用同样的条件重试。

| 测试 | 入口 | 通过条件 |
| --- | --- | --- |
| 离线基础和回归 | `uv run --no-sync python -m mc_harness demo`，再运行 `uv run --no-sync python -m unittest discover -s tests -v`。 | 模拟世界获得铁镐，测试全部通过。全套回归含本机回环 HTTP 模拟。 |
| 真机连通性 | 带相应连接参数运行 `check-connection`。 | 输出「连接就绪」及维度、坐标，随后按预期登出。 |
| 空背包到粗铁 | 清空背包、手持物、副手与装备，运行 `mine-iron`。模型模式为默认，可另跑 `mine-iron --mode rules`。 | 一块粗铁实际入包。默认时限 20 分钟，终端和 JSONL 同时出现「目标完成」。 |
| 熔炼、制镐、采钻石 | 用 `run --goal-item iron_ingot`、`iron_pickaxe` 或 `diamond` 分别验收，设定有限时长。已有材料可以作为测试起点。 | 目标物品实际入包，终端显示「目标完成」。先记录已有物品，才能区分本轮新取得的产物。 |
| 正式计分与续跑 | 按 README 设置裁判时间、边界和条件项。保留 `--state-dir` 与 `--run-id` 后重启，再执行 `report` 和 `export`。 | 续跑沿用原时间窗，确认过的进度按 ID 计一次，日志能对上实际动作。 |

CLI 的全局参数 `--state-dir`、`--run-id`、`--env-file` 和全部 `--lan-*` 参数放在子命令前。`--mode`、`--duration` 和 `--goal-item` 放在对应子命令后。可以用 `python -m mc_harness --help` 和 `python -m mc_harness run --help` 检查参数。

### 怎么看动作和日志

- `mine-iron` 打印本轮 JSONL 路径。行动时可用另一终端执行 `Get-Content -Encoding utf8 -LiteralPath $logPath -Tail 20 -Wait`，其中 `$logPath` 是输出里的完整路径。用 `编号` 对上「动作执行」和「动作结果」，旁边可看到等待、模型回执和紧急接管。
- 普通 `run` 的终端显示选定任务和动作摘要。完整的动作意图、结果和事件保存在 `runtime.sqlite3`，用同一 `--state-dir` 和 `--run-id` 执行 `report` 与 `export`。每次导出使用尚未存在的文件路径。
- 定向验收以「目标完成」及背包或进度核对为准。`run` 到达时限也会正常退出。测试结束后可保留报告和经过脱敏的摘录，供其他人复核。

## 最近一次局域网实测

2026 年 11 月 21 日，在 Minecraft Java 1.21.11 的局域网续测中，Bot 在石镐损坏前完成换镐，返程补木后取得第三块铁锭并合成铁镐，最后确认 1 颗钻石入包。本次续测记录到 0 次死亡。

| 现象 | 实测处理与结果 |
| --- | --- |
| 旧矿道转角 `move_to` 返回 `stalled` | `control` 短跳也未通过。用 `move_to` 走临时侧向台阶，再同高度跨过转角，成功恢复返程。 |
| 最后一块粗铁需要燃料 | 采煤安全检查未通过，使用橡木板完成熔炼。煤炭优先和木板后备另由回归测试覆盖。 |
| 铁镐到位后接近钻石矿 | 按临时引导重走已核对路点，开凿干燥短巷。动作 `#3946` 采钻石后标为「已确认」，同场次结束原因为「目标完成」。 |

本次验收覆盖有引导的实际补给、返回矿层和采钻石。换地图后的全自主找路、空背包到钻石和正式 8 小时对局分别验收。本轮回归共 53 项通过。

## 常见问题

| 现象 | 检查方式 |
| --- | --- |
| Windows 终端重定向时出现 `UnicodeEncodeError` | 在同一 PowerShell 会话设置 `$env:PYTHONIOENCODING = 'utf-8'`，再重跑命令。JSONL 日志按 UTF-8 读取。 |
| `check-connection` 刚进世界便显示登出 | 查看是否先出现了「连接就绪」。该命令完成连通性核对后会自动登出，持续运行用 `mine-iron` 或 `run`。 |
| 看得到矿，Bot 仍在等待 | 在日志里看等待原因、血量和坐标。矿点已发现，只表明找到了候选。能否开采还取决于视线、脚下支撑、积水、工具和敌情。 |
| 合成成功后收不到动作回复 | 先查对应编号的结果和背包。执行器会核对未确认动作，账号、地图或测试条件改变时使用新场次和新状态目录。 |
| 混合模式一段时间只显示「规则」 | 候选不足、危险、超时及旧请求未结束都会交给规则。当网关的请求状态未知时，继续使用规则。确认远端请求已结束后，才另开状态目录测试模型。 |
