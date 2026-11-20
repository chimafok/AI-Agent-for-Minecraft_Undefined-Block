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

陆上有近身敌怪时沿用 Mindcraft 的避敌和短打流程。无剑斧、血量低或被夹击时优先撤退。路线可以转弯和下阶，直路每段最多四格。API 支持 `held_controls` 时用 `control` 保持前进，经过途经格后核验下一段并接续按键。路线执行完后刷新追兵，记录相同敌怪的距离变化、是否扣血以及是否拉开。被追上时优先尝试有遮挡的路线。附近有怪且工作台和材料齐备时先制作石剑或木剑。[Minecraft Agent API `/control`](https://github.com/Zyzzyva0381/mc-agent-api/blob/main/docs/API.md#416-底层键位控制绕过寻路)

被远程攻击时按伤害事件里的实体 ID 跟踪射手 6 秒。射手仍可观测且视线上没有可靠遮挡时，优先撤退或找掩护。[Minecraft Agent API 事件流](https://github.com/Zyzzyva0381/mc-agent-api/blob/main/docs/API.md#36-事件流)

矿脉超出下探范围时，优先确认朝向矿脉的干燥站位，走到站位后接回同一矿脉。高差过大时优先寻找更低的站位。当前范围找不到可接近的矿时，逐级扩大查询，短时间内复用同一位置和高度的查询结果。探索失败和涉水记录对应的入口，暂时避开该段路线。已到访的区块如果能通往未探索区域，优先返回记录的干燥站位，再从该方向继续探索。无路可走时，`plan_blocked` 日志包含最后一次观察。[Voyager 定向探索](https://github.com/MineDojo/Voyager/blob/main/voyager/control_primitives/exploreUntil.js)

采集原木时复用采矿的站位搜索。选中原木后继续处理同一块，直到挖到或找不到可继续的站位。对站位补查视角到原木的距离和遮挡。原木已挖掉而背包未增加时，沿用矿物掉落物追踪。[Pathfinder 开采站位](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/master/lib/goals.js)

收到 `hot_floor` 等地形伤害时优先离开受伤格。短撤离沿用已确认的相邻落脚点，距离稍远时会先重新检查支撑、脚位及头顶净空。受伤格短时间内避开，离开后可接着处理原任务。[Mindcraft `self_preservation`](https://github.com/mindcraft-bots/mindcraft/blob/develop/src/agent/modes.js)

进入水域后，规划器先安排 `leave_water`。通过官方 `control` 上浮，再朝确认过的岸边游。在两格间反复往返时记录 `swim_cycle` 并换一个岸点或方向。看不到岸时，每个方向探索一段后会重新选择。氧气不足时优先检查头顶，确认是工具可挖的障碍后清理，再重试上浮。[Mindcraft `unstuck`](https://github.com/mindcraft-bots/mindcraft/blob/develop/src/agent/modes.js#L1222-L1304) · [Minecraft Agent API `/control`](https://github.com/Zyzzyva0381/mc-agent-api/blob/main/docs/API.md#416-底层键位控制绕过寻路)

普通寻路的默认上限为 8 秒，直达矿点最多 15 秒。服务端回报寻路超时后，依据角色是否空闲和实际位置判定结果。短程三维寻路以有干燥支撑、看得到矿面的站位为目标，比较平移绕行、挖开通道和已确认落脚点的短落差。遇到空的台阶支撑时先检查更低的地板，也可用背包方块补脚下的支撑。单次落差最多三格。开挖前核验矿面下方是否能接住掉落物。[Pathfinder 落脚点](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/master/lib/movements.js#L429-L464) · [Pathfinder 开采站位](https://github.com/PrismarineJS/mineflayer-pathfinder/blob/master/lib/goals.js) · [Odyssey 技能数据](https://github.com/zju-vipa/Odyssey/tree/master/MC-Comprehensive-Skill-Library/json)

方块已挖掉且背包数量未增加时，Runner 使用 `/get_entities` 绑定新掉落物的 ID，并持续刷新其位置。`move_to` 回到原地时会记录位移与目标坐标，接着用 `open_item_access` 寻找同高度的绕路或逐阶下降。需要开路时只清理挡住站位的方块。背包数量增加才算拾取完成。已走过的阶梯可用于 `backtrack`，退回前会重查落脚点和跳跃空间。使用 `--route-from` 加上上一轮的 JSONL 路径，可在重启后重新检查日志里的已验证阶梯。[CollectBlock 掉落物追踪](https://github.com/PrismarineJS/mineflayer-collectblock/blob/master/src/CollectBlock.ts)

血量降至 6 时暂停任务。血量低于 10 且饱食度低于 18 时也进入恢复流程，包括重启后。先离开地形危险或敌怪，再吃背包里的食物。没有食物时检查周围的掉落物、成熟作物和动物。动物从 8 格查到 24 格，包括鸡。目标在较低处时逐段确认干燥落脚点，单段落差最多三格。已有小麦和工作台时可做面包，鸡肉优先用现有熔炉烹煮。血量实际回到 10 后恢复任务。看到食物但找不到安全路线时，`plan_blocked` 的 `food_unreachable` 会带上食物位置和实体 ID。[Minecraft Agent API 食物使用](https://github.com/Zyzzyva0381/mc-agent-api/blob/main/docs/API.md#45-使用物品空放)

开路时记住同一矿点的短路线，每次重新核验下一格。往返按实际站位识别，同时排除回到同一分支的 `move_to` 和 `control`。连续 24 次针对矿脉的动作没有拉近距离时，暂时改找其他矿脉。回程缺一格支撑时，可用背包里的实心方块补回。模型只在有多个可执行的恢复方案时参与选择，`forced_model.model_called` 记录此轮是否发起请求。

熔炼优先使用背包中的煤、木炭或可燃木板。燃料不足时任务图会安排采煤。确认熔炉的进料与产出为空且未燃烧后，继续寻找原料。取得原料或检测到熔炉状态变化时可重新检查。金镐的采收等级依据 Java 版材料数据，与木镐同级。[Voyager 熔炼技能](https://github.com/MineDojo/Voyager/blob/main/voyager/control_primitives/smeltItem.js) · [minecraft-data 方块数据](https://github.com/PrismarineJS/minecraft-data/blob/master/data/pc/1.21.4/blocks.json)

`--max-seconds` 覆盖进服、动作和恢复。日志默认写到 `test/trajectory.jsonl`。每步的 `planning.skill`、`decision`、`execution` 与 `error` 用于定位问题。`play-bot.ps1`、`run_llm.py`、`prep_stone.py` 和 `iron_agent.py` 都调用同一个 Runner。

## 验收

```powershell
python -B -m unittest discover -s tests -q
```

模拟器验证空背包到石器、石镐、熔炼和进度确认的完整控制流程。实际地形寻路与比赛成绩以服务器结果为准。

动作管理参考 [Mindcraft ActionManager](https://github.com/mindcraft-bots/mindcraft/blob/develop/src/agent/action_manager.js)，任务课程与技能记忆参考 [Voyager](https://github.com/MineDojo/Voyager)。游戏执行使用 [Minecraft Agent API](https://github.com/Zyzzyva0381/mc-agent-api/blob/main/docs/API.md)。
