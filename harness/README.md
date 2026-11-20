# Minecraft Agent Harness

在 `harness` 目录用 Python 3.10 或更新版本执行。运行只依赖标准库。

## 进度测试

```powershell
python -B -m mcagent.runner --offline-demo --goal-advancement minecraft:story/mine_stone --goal-advancement minecraft:story/upgrade_tools --goal-advancement minecraft:story/smelt_iron --log ../test/offline-story.jsonl
```

实服运行时将 `--offline-demo` 改为 `--live`。程序读取 `harness/.env`，同名进程环境变量优先。在 Windows 上，`python -B -m mcagent.config encrypt` 可用当前账户加密 `LLM_API_KEY` 和 `MC_AGENT_PASSWORD`。默认游戏地址是校内 API，其他部署可通过 `MC_AGENT_API_URL` 设置。

## 执行路径

1. **CurriculumPlanner** 处理指定的进度顺序或物品目标。`--auto-curriculum` 按已完成进度、可执行性和预计行动成本选择下一项积分进度。选中的目标会持续到完成、无可执行步骤或重新规划。任务图根据最新背包展开材料、工具和工作站依赖。
2. **SkillLibrary** 提供采集、拾取、合成、移步、部署工作站和熔炼技能。多个方案可用时，`--planning-mode llm` 允许模型参考活跃子任务、近期错误和已验证的技能，从选项编号里选择。技能从当前观察绑定参数。实服会把已验证的技能变体记入 `.mcagent/skills.sqlite3`，下次优先复用。也可通过 `--skill-memory` 指定路径。
3. **ActionManager** 串行动作，检查证据、工具和工作站距离，并依据背包、位置或 API 回执核验结果。逾时的写入保留待核验状态。恢复时若服务端仍忙碌，先请求取消并检查动作锁。
4. **Runner** 管理会话、时限和 JSONL。进度任务以服务器的 `/advancements` 确认。缺少可执行步骤时，记录 `plan_blocked` 并退出。重新规划会排除在当前观察中已经失败的路线。

工作站由规划器和动作管理器共用证据与 4.5 格距离判断。需要部署时优先寻找有支撑的邻近空位。清理位置时若收到 `nothing_to_dig`，废弃旧证据并重新查询该格，位置不可用时继续检查下一格。陆上的寻路、采集、合成和工作站操作启用官方 API 的 `stop_on: ["hurt", "death"]`。动作被打断时，仍以背包和世界变化核验已产生的效果。服务器报告死亡后，Runner 等待重生并根据当前背包重新规划。

陆上有近身敌怪时沿用 Mindcraft 的退步和短打流程。无剑斧、血量低、被多只怪物夹击或连续攻击时优先撤退。平路一次检查最多四格支撑及净空，受击偏离后按当前位置重新选择路段。API 支持 `held_controls` 时用 `control` 持续按住前进和疾跑键，通过 `/status` 确认进度，抵达或离开路段时松键。撤退后继续处理仍可见的采集目标。必须接战时用官方 `attack` 短打一次后重新观察。附近有怪且工作台和材料齐备时先制作石剑或木剑。[Mindcraft 战斗技能](https://github.com/mindcraft-bots/mindcraft/blob/develop/src/agent/library/skills.js#L2801-L2862)

当前区块找不到所需材料时，先做逐级扩大的方块查询，再用官方 `move_to` 向尚未到访的相邻区块探索。避开已观察到的水路，只有确认角色落在陆地上才算到达。把角色带入水里的矿脉和探索方向会记入 `wet_ores` 与 `wet_scouts`。所有候选方向都走不通时，轨迹记录 `plan_blocked`。

进入水域后，规划器先安排 `leave_water`。通过官方 `control` 上浮，再朝确认过的岸边游。在两格间反复往返时记录 `swim_cycle` 并换一个岸点或方向。看不到岸时，每个方向探索一段后会重新选择。氧气不足时优先检查头顶，确认是工具可挖的障碍后清理，再重试上浮。[Mindcraft `unstuck`](https://github.com/mindcraft-bots/mindcraft/blob/develop/src/agent/modes.js#L1222-L1304) · [Minecraft Agent API `/control`](https://github.com/Zyzzyva0381/mc-agent-api/blob/main/docs/API.md#416-底层键位控制绕过寻路)

普通寻路的默认上限为 8 秒，直达矿点最多 15 秒。服务端回报寻路超时后，依据角色是否空闲和实际位置判定结果。近处矿点优先寻找有干燥支撑且看得到矿面的开采站位。已观察的矿点在水平八格内、最多低三十六格时，可以逐阶检查并开路。挖低处矿面前先确认下方能接住掉落物，必要时放置垫块。铜矿、采集工具和熔炼材料沿用相同流程。[Pathfinder 开采站位](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/master/lib/goals.js) · [Voyager `mineBlock`](https://github.com/MineDojo/Voyager/blob/main/voyager/control_primitives/mineBlock.js#L296-L312) · [Odyssey 技能数据](https://github.com/zju-vipa/Odyssey/tree/master/MC-Comprehensive-Skill-Library/json)

方块已挖掉且背包数量未增加时，Runner 使用 `/get_entities` 绑定新掉落物的 ID，并持续刷新其位置。`move_to` 回到原地时会记录位移与目标坐标，接着用 `open_item_access` 寻找同高度的绕路或逐阶下降。需要开路时只清理挡住站位的方块。背包数量增加才算拾取完成。已走过的阶梯可用于 `backtrack`，退回前会重查落脚点和跳跃空间。使用 `--route-from` 加上上一轮的 JSONL 路径，可在重启后重新检查日志里的已验证阶梯。[CollectBlock 掉落物追踪](https://github.com/PrismarineJS/mineflayer-collectblock/blob/master/src/CollectBlock.ts)

同一站位多条路线失败后会提前尝试回程或检查附近可走的出口。采集任务没有进展时，反复回到同一格会记录 `navigation_cycle` 并触发路线恢复。回程缺一格支撑时，可用背包里的实心方块补回。短距离寻路失败时，可用官方 `control` 走向再次确认过的相邻落脚点。状态确认脚下是目标方块且已经着地后才会记为成功。混合模式会在有多个脱困选项时向模型请求选择。轨迹的 `planning.model_calls` 统计请求次数，`planning.source` 记录采用模型选项或退回本地技能。

`--max-seconds` 覆盖进服、动作和恢复。日志默认写到 `test/trajectory.jsonl`。每步的 `planning.skill`、`decision`、`execution` 与 `error` 用于定位问题。`play-bot.ps1`、`run_llm.py`、`prep_stone.py` 和 `iron_agent.py` 都调用同一个 Runner。

## 验收

```powershell
python -B -m unittest discover -s tests -q
```

模拟器验证空背包到石器、石镐、熔炼和进度确认的完整控制流程。实际地形寻路与比赛成绩以服务器结果为准。

动作管理参考 [Mindcraft ActionManager](https://github.com/mindcraft-bots/mindcraft/blob/develop/src/agent/action_manager.js)，任务课程与技能记忆参考 [Voyager](https://github.com/MineDojo/Voyager)。游戏执行使用 [Minecraft Agent API](https://github.com/Zyzzyva0381/mc-agent-api/blob/main/docs/API.md)。
