# Minecraft 竞赛 Harness

面向 Minecraft Java 1.21.11 长时间计分对局，使用赛方公开 HTTP API。观察通道持续读取状态、事件与附近敌对生物，动作通道串行执行，紧急通道可以中断正在执行的操作。可选的模型通道只在得分机会接近时选择一个候选动作。

## 安装和离线验证

需要 Python 3.12 或更新版本，以及 `uv`。在仓库根目录运行：

```powershell
uv sync --locked
uv run --no-sync python -m mc_harness demo
uv run --no-sync python -m unittest discover -s tests -v
```

演示使用模拟的赛方 API，从空背包推进到铁镐。回归测试覆盖威胁聚合、受伤中断、回执丢失后去重、计分时间窗、模型迟到与单并发，以及 25 × 25 × 25 的扫描边界。

## 连接测试服或正式服

可以通过 `--env-file` 直接使用 `main` 分支格式的配置文件。程序在内存中读取并解密 `dpapi:v1:` 字段，Windows DPAPI 通常需要原电脑和原 Windows 账户。同名的进程环境变量优先。可直接设置 `MC_AGENT_API_URL`、`MC_AGENT_USERNAME` 和 `MC_AGENT_PASSWORD`，其中 API 地址包含 `/api/v1`。使用混合模式时还需要 `LLM_API_KEY`。`LLM_BASE_URL` 默认是 `https://api.nju-aia.com/v1`，`LLM_MODEL` 默认是 `qwen3.6-35b-a3b`。[Microsoft DPAPI 文档](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata)

从零挖铁时，在可自主采集的测试世界清空 Bot 的背包和装备。测试默认使用混合模式，会自行采木、制作工作台和木镐、采石、制作石镐，直到确认挖掉一块铁矿且第一块粗铁入包。模型会在多个够得着的采集点之间选一个。候选只有一个或模型超时，规则继续执行。终端会标记每步由 `[模型]` 或 `[规则]` 选出。默认限时 20 分钟，每次生成独立的场次编号。要做规则模式的对照测试，可加 `--mode rules`。

```powershell
uv run --no-sync python -m mc_harness --env-file .\harness\.env mine-iron
```

私人测试世界可以先跑铁镐路线：

```powershell
uv run --no-sync python -m mc_harness --run-id iron-test run --practice --duration 1800 --goal-item iron_pickaxe
uv run --no-sync python -m mc_harness --run-id iron-test report
uv run --no-sync python -m mc_harness --run-id iron-test export iron-test.jsonl
```

正式计分使用裁判公布的时区、起点和活动边界。将下方变量设为本场公布的值。每条 `--boundary` 的格式是 `维度,中心X,中心Z,半径`。适用本场的条件计分项逐一传入 `--conditional 进度ID`。

```powershell
uv run --no-sync python -m mc_harness --run-id round-1 run --mode hybrid --start-at $matchStart --boundary $overworldBoundary
uv run --no-sync python -m mc_harness --run-id round-1 report
```

默认时长为 8 小时。相同场次编号沿用原起讫时间，记分以进度 ID 去重。SQLite 保存于 `.harness/`，包括动作意图、核对结果和计分记录。需要更换为其他角色或世界时使用新的场次编号与状态目录。

正式计分命令默认使用规则模式。混合模式以 1 秒为目标，最多等待模型 2 秒，超时按规则继续。上一请求仍在途或完成状态未知时，唯一请求槽保持占用。若网关确认旧请求已终止，可以用新的 `--state-dir` 恢复混合模式，但计分续跑应继续使用原状态目录并使用规则模式。

## 当前实现范围

- 自动推进采石、石镐、铁锭、铁镐、铁制护甲、钻石和钻石胸甲共七条计分路线。进度表按草案 v2 读取，统计还会计入场内被服务器确认的其他适用进度。
- 单个近身危险可以直接触发中断。额外生物按距离参与，最多两只提供群体加成。受伤、缺氧和岩浆优先处理。
- 资源扫描仅查公开 API 返回的暴露方块，并保留以 Bot 为中心、三轴各正负 12 格的区域。寻找地下矿物依靠已观察到的入口和短矿道。目前的验证覆盖离线流程。真实 1.21.11 服务器中的长局、战斗、钻石路线和模型延迟仍待实测。

设计和依据见 [优化设计](HARNESS_DESIGN_OPTIMIZED.md)、[初版设计](HARNESS_DESIGN.md)、[赛方 API 1.3.16](https://github.com/Zyzzyva0381/mc-agent-api/blob/1ba4c9efd9401c79a76d9a8e15920d2fb4b31780/docs/API.md) 和 [计分草案 v2](https://github.com/Zyzzyva0381/mc-agent-api/blob/1ba4c9efd9401c79a76d9a8e15920d2fb4b31780/docs/RULES.md)。
