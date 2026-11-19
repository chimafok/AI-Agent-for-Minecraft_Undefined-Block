# AI-Agent-for-Minecraft Undefined Block

Minecraft Agent 的 Python Harness。游戏 API 负责进服、观察和动作，模型 API 根据观察逐步决定下一步操作。需要 Python 3.10+，运行时仅使用标准库。

## Python 启动与配置

真实模式启动时会自动加载 `harness/.env`。首次使用可复制 `harness/.env.example` 为 `harness/.env`，填写 `MC_AGENT_USERNAME`、`MC_AGENT_PASSWORD`、`LLM_API_KEY` 和 `LLM_MODEL`。模型 ID 需要在自己的模型账号中可用。可选的 `MC_AGENT_API_URL`、`LLM_BASE_URL` 等配置见示例文件。

明文 `.env` 使用 UTF-8 编码，每行写 `KEY=VALUE`，支持空行、整行 `#` 注释以及值外侧的单引号或双引号。值按原文读取，不展开 `$变量`、反斜杠或命令。已设置的进程环境变量优先于 `.env`；修改文件后重新启动程序生效。离线模式不读取个人配置。

Windows 上填写完成后，可从 `harness` 目录执行以下命令，加密 `.env` 中 `LLM_API_KEY` 和 `MC_AGENT_PASSWORD` 的值：

```powershell
python -B -m mcagent.config encrypt
```

加密后的行形如 `LLM_API_KEY=dpapi:v1:...` 和 `MC_AGENT_PASSWORD=dpapi:v1:...`，其他设置、注释和文件格式保持不变，可以直接编辑。启动命令保持不变；程序自动识别这两个字段的密文并在内存中解密，不把解密后的值写回文件。同名进程环境变量优先，即使文件中的值无法解密，也可通过进程环境变量覆盖。加密采用 Windows 内置 DPAPI，无需额外依赖或密钥文件，通常只能由原 Windows 账户在原电脑解密。同一账户下的程序仍可解密。`.env` 仍由 Git 忽略；不要将它作为可跨机器恢复的备份。参见 [Microsoft DPAPI 说明](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata)。

需要修改 API Key 或密码时，先显式恢复这两个字段的明文，编辑保存后再加密：

```powershell
python -B -m mcagent.config decrypt
# 编辑 .env 并保存
python -B -m mcagent.config encrypt
```

两个命令均只处理文件中存在的 `LLM_API_KEY` 和 `MC_AGENT_PASSWORD`，可通过 `--file 路径` 指定其他配置文件。已加密的值会在加密时跳过，已是明文的值会在解密时跳过，所以之前只加密了 API Key 的文件可直接再次执行 `encrypt` 来加密密码。明文凭据仍可正常使用；在 Linux 或 macOS 上运行时需使用明文凭据或进程环境变量。

配置完成后，从 `harness` 目录运行模块：

```powershell
cd harness
python -B -m mcagent.runner --goal "采集木头并制作工作台" --goal-item crafting_table --log ..\test\bot-run.jsonl
```

默认目标是采集原木、合成木板并获得工作台，最多 60 轮、900 秒。真实模式默认使用 `--planning-mode hybrid`，优先使用工作台技能或成员 B 的策略，无法给出决策时请求模型。`--planning-mode llm` 可逐轮请求模型，两种模式都由同一个执行器核验动作。确认任务完成、步数或总时间用尽、收到 Ctrl+C 或服务器紧急停止信号时，主动断开 Bot 并注销。总时间包括进服和暂停恢复。一个角色同一时间只运行一个控制程序。

游戏 API 默认是校内端点 `https://apiin.nmo.net.cn/api/v1`。校外运行前设置 `MC_AGENT_API_URL=https://mc-api.windywindie.top/api/v1`。模型 API 默认使用 `https://api.nju-aia.com/v1`，也可通过 `LLM_BASE_URL` 指定兼容 Chat Completions 的服务地址。

`.env.example` 仅保留占位符。个人 `.env`、密钥、运行日志和本地备份均由 `.gitignore` 排除。

PowerShell 测试脚本、临时日志、缓存和整合备份集中放在根目录 `test/`。测试脚本随仓库分发，运行日志、缓存和整合备份由 `.gitignore` 排除。Python 模块未指定 `--log` 时默认写入 `test/trajectory.jsonl`；源码测试保留在 `harness/tests/`。PowerShell 启动脚本和下方 Python 示例通过 `-B` 避免在源码目录生成字节码缓存。

## 观察结构

观察数据保持仓库统一格式：`world.status`、`world.inventory`、`world.events` 和 `world.advancements`。背包同时提供 `items` 槽位明细和 `counts` 物品总数；`goal`、`step`、`recent`、`known_positions` 位于外层。模型提示词、离线规划器和完成判断使用同一结构。

主程序默认通过成员 A 的 `observe_world` 获取观察，并用 `rank_targets` 提供
`world.blocks/entities/candidates`、来源时间及 `issues/errors`。原始观察账本保存在
当前 `runner.world`，不会整份发送给模型。现有启动命令和决策格式继续兼容。
感知接入见 [成员 A 说明](docs/MEMBER_A_README.md)，执行、恢复和日志接口见 [成员 C 接口参考](docs/MEMBER_C_INTERFACES.md)。

游戏 API 和模型 API 请求均发送 `mcagent-harness/1.0` 客户端标识。游戏 API 的网关错误会显示 HTTP 状态及错误信息。状态改变请求在超时后不会自动重放。

## 实时决策与进服等待

在 Python 启动命令后添加 `--live`，终端会显示登录状态、进服等待状态、模型规划阶段、执行动作前的动作与简短理由，以及动作结果。JSONL 轨迹仍在动作返回后记录该轮的完整观察和结果。

```powershell
python -B -m mcagent.runner --live --ready-timeout 120
```

`--ready-timeout` 设置单轮进服就绪等待，默认 45 秒。进服、任务和恢复共用 `--max-seconds`。加上 `--stop-on-incomplete` 可在短测遇到无法继续的情况时直接退出。

## 进度任务

从 `harness` 目录运行。重复指定 `--goal-advancement` 可以按顺序选择多个进度。Runner 按服务器回报判断完成，并在 JSONL 中记录每项确认。

```powershell
python -B -m mcagent.runner --live --goal-advancement minecraft:story/mine_stone --goal-advancement minecraft:story/upgrade_tools --goal-advancement minecraft:story/smelt_iron --max-steps 200 --max-seconds 1800 --log "..\test\story-$(Get-Date -Format 'yyyyMMdd-HHmmss').jsonl"
```

## 离线验证

离线演示不连接游戏或模型服务，在 `harness` 目录执行：

```powershell
python -B -m mcagent.runner --offline-demo --log ../test/offline-demo.jsonl
```

运行测试（工作目录为 `harness`）：

```powershell
python -B -m unittest discover -s tests -v
```

离线演示只验证观察、决策、动作和日志的串联；真实服完成情况以实际库存及轨迹为准。更多 Harness 说明见 `harness/README.md`。

## PowerShell 测试脚本

`test/` 目录中的 `play-bot.ps1` 和 `connect-bot.ps1` 用于交互输入凭据、自动运行或仅验证进服。克隆仓库后，可在项目根目录运行：

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\test\play-bot.ps1 -Model "qwen3.6-35b-a3b"
```

通过 `-ApiBaseUrl`、`-LlmBaseUrl` 和 `-PythonExe` 可指定游戏 API、模型 API 和 Python 解释器；使用 `-OfflineDemo` 可离线验证。默认日志为 `test/bot-run.jsonl`。仅进服脚本在提示处按回车后退出。
