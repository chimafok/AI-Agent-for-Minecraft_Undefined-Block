# 成员 A 交付结果

日期：2026-11-17（Asia/Shanghai）。分支：feat/member-a-perception。
基线：4326e79（Add live decision output and configurable readiness diagnostics）。

本文件记录 350ab55 的初次交付快照。后续发现的问题、96 项回归、排序基准和真实
模型采集/合成验证见 MEMBER_A_EVALUATION.md。

## 1. 程序文件

修改：harness/mcagent/api.py。

新增：

- harness/mcagent/perception.py
- harness/mcagent/exploration.py
- harness/mcagent/member_a_demo.py
- harness/tests/test_api.py
- harness/tests/test_perception.py
- harness/tests/test_exploration.py
- harness/tests/test_member_a_integration.py
- docs/INTERFACES.md
- docs/API_COMPATIBILITY.md
- docs/MEMBER_A_README.md
- 本交付记录

未修改 B 的 planner.py、C 的 runner.py、原有测试、账号配置或启动脚本。

## 2. 已完成 API / 感知功能

- 核心 Client 方法及 result dict 返回保持兼容，保留既有 on_status 回调。
- HTTP 200 仍验证 ok；HTTP/业务错误保留 code/message/details，传输/结构异常单独分类。
- GET 和 POST 纯观察最多 3 次尝试，支持有上限的退避及 Retry-After。
  动作、登录和可能开窗/寻路的 window/view 不自动重放。
- 发送前验证观察类型/半径/limit/seq、坐标、嵌套目标和基础动作参数。
- Token 不在 repr 中；错误字符串和嵌套上下文中的已知凭据脱敏；指标不含请求体/凭据。
- 统一 world；缺失状态为 None，背包按槽位累计且不重复统计手持视图。
- 事件按 seq 去重并前推 last_seq，保留 has_more 与原始批次，C 负责持久化。
- 每次空间观察保留原始响应、查询参数、来源 ID、UTC 时间和维度。
- 目标需匹配原始证据；拒绝未知、非法、过期、未来时间或跨维度坐标。
- 列表/摘要方块、实体、单格复查和成功放置结果均可成为证据；摘要只采用 nearest。
- 距离、已观察危险和任务优先级排序；生成水平移动/精确挖掘参数及兼容的下一步建议。
- 失败/已消失目标排除，重新观察可恢复；实体最长 5 秒、方块默认 30 秒。
- 请求同时记录客户端墙钟耗时、服务端 ms 和尝试次数，便于 C 后续拆分性能问题。

## 3. 探索功能演示

离线命令（harness 目录）：

```powershell
python -B -m mcagent.member_a_demo
```

结果：pass，8/8 项检查通过。最近原木 [-2,64,0] 旁有已观察敌对生物，选择较远
但已观察危险分更低的 [6,64,0]；移动参数只包含 x/z/range，挖掘保留完整整数坐标。
演示还验证过期触发 find_blocks、失败目标排除、新观察恢复、背包合计 5 个原木、
events 查询游标 6→7、重复事件不再次交付。

离线报告：test/cache/member-a-offline.json（本地忽略文件）。

Mock 集成：测试内适配器把 A 的观察和探索建议交给现有 Runner，执行 dig → craft →
craft，确认背包获得 1 个 crafting_table。原有离线 Demo 同样 complete。
回归轨迹：test/cache/member-a-regression.jsonl。

## 4. 单元测试结果

命令：`python -B -m unittest discover -s tests -v`（工作目录 harness）。

| 测试集 | 通过数 |
|---|---:|
| A API | 16 |
| A 感知 | 14 |
| A 探索 | 16 |
| A/C Mock 集成 | 1 |
| 既有 Harness | 14 |
| 既有配置/加密 | 22 |
| 合计 | **83 / 83** |

执行环境：Windows，Python 3.12.16。测试临时目录使用 test/cache/tmp，UTF-8 模式，
避免当前沙箱默认临时目录的写入限制。测试没有调用真实模型，不消耗 AIA 额度。
完整输出：test/cache/member-a-tests.txt。`git diff --check` 通过。

## 5. 真实 API 只读验收

时间：2026-11-17 14:31（Asia/Shanghai）。使用本机已有配置，校园网 API
https://apiin.nmo.net.cn/api/v1；登录后等待 ready=true、alive=true。

| 检查 | 结果 |
|---|---|
| 登录并等待就绪 | 通过 |
| status / inventory | 通过，health=20、food=20，背包为空 |
| find_blocks / get_entities | 通过；10 个有效原木候选，1 个实体 |
| get_block | 通过；复查首选原木 [-1,104,-12] |
| events 序号续读 | 通过；last_seq=5，下一次 since=5，得到 last_seq=9 |
| advancements | 通过；3 项服务端已下发完成进度 |
| 候选/移动建议 | 通过；首选目标有 find_blocks/get_block 来源，输出 x=-1、z=-12、range=2 |
| 接口错误 | 无 |

真实报告：test/cache/member-a-live.json。程序退出时已调用 disconnect 和 logout。
未执行移动、采集、放置、合成、模型推理或 RCON。

本次观测请求耗时中位数 510.444 ms、最大 670.319 ms；服务端 ms 最大 11；
所有请求均一次成功。这是单次验收样本，不是性能基准，也不是优化前后提速证据。

## 6. API 差异与未验证项

详见 API_COMPATIBILITY.md。已对照群文件 v1.3、教学包上游 v1.3.11 和在线仓库
1.3.14；线上 build 版本未确定。记录氧气、就绪、速度、挖掘确认、背包满、事件和
窗口接口差异；不会把上游包版本当部署版本。

真实采集、路径可达性、自动拾取、合成、GUI、死亡重生、跨维度及长时间恢复没有在
本次只读验收中验证，应由后续授权端到端任务覆盖。

## 7. 给 B、C 的接口交接

保持既有 Client、Planner 决策格式与 world.status/inventory/events/advancements 形式。
新增 observe_world、rank_targets、search_targets、next_exploration_action、
record_observation、invalidate_target；签名及字段见 INTERFACES.md。

M0 文档已提供，但没有冒充三人确认。新感知/探索模块可独立调用，生产 Runner 的接入
由 C 配合完成；本次没有擅自接管其代码。三人 Review、PR 合并及全队端到端短任务
不在此宣称已经完成。

## 8. 改进的优点

1. 统一观察并保留原始证据，B/C 不需要各自解释同一套 API 返回格式。
2. 目标坐标可追溯，区分玩家位置、整数方块格和动态实体，降低错误坐标/旧目标复用。
3. 可靠库存和设施证据支持 B/C 做材料检查、放置复用和拾取验证，减少缺材料空转的基础缺口。
4. 确定性候选生成无需 LLM；能按需求、距离和已观察危险筛选，不依赖模型猜坐标。
5. 不重放动作，敏感信息不进入指标或错误输出，保留故障上下文便于恢复。
6. 离线功能、A/C Mock 集成、真实只读观察分层验证，证据清楚且可复现。
7. 无新增第三方依赖，不改变 B/C 模块，接入和维护范围明确。
