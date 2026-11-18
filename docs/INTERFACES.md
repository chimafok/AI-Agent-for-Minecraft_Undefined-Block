# 成员 A 接口交接（2026-11-17）

状态：A 已实现并通过测试的增量接口；尚未代替三人会议完成 M0 签字确认。
现有 Client 方法、Planner 的 `reason/action/args` 格式及 Observation 外层保持兼容。
主程序的 `Runner.observe()` 已调用 A 的观察和排序接口；仅接入数据，不改决策及执行逻辑。

本文第 5 节保留成员 A 交付时的集成状态。成员 C 已在其分支接入执行器、每轮安全事件查询、
跨轮方块证据和有界恢复。当前接口增量与兼容方式见 [成员 C 接口参考](MEMBER_C_INTERFACES.md)。

## 1. Client

```python
client.login(username, password)
client.ready(timeout_seconds=45, poll=1.0)  # 既有 on_status 回调继续可用
client.observe(path, args=None)            # API result dict
client.act(path, args=None)                # API result dict
client.close()
```

`MinecraftError.code/message/details` 表示业务/HTTP 错误；details 保留服务端上下文和
HTTP 状态。`TransportError` 表示传输、JSON 或成功响应结构异常。
参数错误在发送前抛出 `ValueError`。纯只读 GET/POST 观察可重试，最多 3 次请求；
动作只发送一次，包括网络超时或 HTTP 5xx。登录也不自动重放。
window/view 保留在旧查询接口中，但因可能开窗/寻路，同样仅发送一次。

`client.last_request` 是最近一次请求的端点、方法、尝试次数、HTTP 状态、客户端
`elapsed_ms`（含退避/重试）、服务端顶层 `server_ms` 和可选错误码。
不含请求体、URL 查询串、密码或 Authorization。它不是线程安全的并发追踪器；
当前实现按调用顺序采集指标。Client 不打印日志，repr 不包含 Token。

## 2. A 提供 world

```python
from mcagent.perception import observe_world

world = observe_world(client, since=state.events_seq,
                      block_types=["oak_log", "birch_log"], radius=24, limit=20)
state.events_seq = world["events"]["last_seq"]  # 由 C 保存
```

默认查询 status、inventory、find_blocks、get_entities、events、advancements。
可用 `include_blocks/include_entities/include_events/include_advancements=False` 减少
当前轮不需要的查询；`entity_types` 可缩小实体类别。暂不并发查询，不承诺原子快照。
每次成功响应分别保存获取时间，不能用整轮结束时间伪装所有字段同时观测。

```text
world.schema_version = "member-a.world.v1"
world.status          原始 status + 缺失关键字段 None（不默认健康/存活/就绪）
world.inventory       原始物品/装备详情 + items/counts/empty_slots
world.blocks          规范化方块数组，含 source
world.entities        规范化实体数组，含 source
world.events          原始补充字段 + events/last_seq
world.advancements    ID 数组，与当前 Runner 的格式兼容
world.observed_at     本轮规范化时间（UTC，非原子快照时间）
world.observations    observation_id -> 原始 result、参数、时间、维度、可选请求指标
world.issues          缺失/畸形字段等规范化问题
world.errors          可选接口失败的 code/message/details
```

背包只对 items[] 中的有效计数求和，held/armor 不重复加算；重复槽位标记问题并只计
一次，原始内容仍可审计。未知空格数为 None。无效条目不会伪造库存。
Advancement 详细对象和原始背包等保存在 observations，不能把裁剪后的 ID 当完整响应。

status/inventory 失败直接抛出，供 C 决定恢复；其余接口失败在 errors 中显式报告。
没有目标可能是“查询失败/未查询/未发现”，消费方应结合 observations 和 errors 区分。
None 表示未知，不是 False/零。world 可以 JSON 序列化。

事件使用整数 seq；过滤 `seq <= since` 和批内重复事件，保留原始批次。
last_seq 不倒退，has_more 原样保留；C 应续查积压，不以时间戳替代游标。
重新登录后的新会话由 C 重置旧游标；A 不把旧会话序号永久保存在 Client 中。

## 3. 目标候选

```python
from mcagent.exploration import rank_targets, next_exploration_action

targets = rank_targets(world, target_types=["oak_log"], radius=24, limit=5,
                       priorities={"oak_log": 2})
decision = next_exploration_action(world, ["oak_log"])
```

候选保留 name/pos/实体 id 等原始字段，新增：

- kind：block 或 entity；distance：相对本轮 status.pos 的三维距离。
- source：observation_id、endpoint、observed_at、dimension。
- score = distance + risk_weight × risk − priority，越小越优先。
- risk：依据新鲜已观察敌对实体（8 格）和火/岩浆（4 格）的接近程度。
- move_to：方块提供 x/z/range，普通实体提供已观察 entity_id/range；掉落物提供
  已观察的 x/y/z/range=0.5，参数可直接传给 Client。
- dig：可挖方块的原样整数坐标 + collect=True；液体、火、不可挖方块不生成此项。
- path_verified=False：危险分只描述已观察危险，不证明路径可达或没有隐藏危险。

只有 source 能匹配 observations 中的端点、名称、原始坐标/实体 id、维度和时间，
目标才可进入候选。严禁把模型输出调用 record_observation 变成“API 事实”。
摘要模式只采用每种方块的 nearest，不用 count 推演其它坐标。
方块默认 30 秒过期，实体最多 5 秒；未来时间、缺失维度、跨维度和非法坐标拒绝。
不使用 round 把浮点位置变成方块格。距离与风险均为本轮观察的启发式估计。

掉落物采用坐标候选，是因为已核对的上游实现将 entity_id 移动距离下限设为 2，
可能停在拾取范围外。参见 [上游 move_to 实现](https://github.com/Zyzzyva0381/mc-agent-api/blob/main/src/session.js#L2039-L2067)。
C 执行前应按实体 id 重新观察当前位置，不能把旧候选坐标当成固定目标。A 不执行拾取。

`next_exploration_action` 保留三字段决策格式：4 格内可挖方块给 dig；已经在目标水平
范围内时，也交给 dig 的自动走近机制处理高度差，避免反复移动到同一 x/z。其它较远
目标给 move_to；无有效目标给 find_blocks 重查；未就绪、不存活或忙碌时给本地 wait。
A 只产生候选，C 执行前仍需验证状态、目标和装备，移动后重新观察；采集后检查背包。

## 4. C 回报刷新、放置与失败

```python
from mcagent.perception import record_observation
from mcagent.exploration import invalidate_target

# 只能传真实成功 API result；observation_id 默认自动生成
record_observation(world, "get_block", result, args={"pos": pos})
record_observation(world, "place", successful_place_result, args=place_args)
invalidate_target(world, selected_target, "path_not_found")
```

失败/已采集目标被排除，只有新观察可以恢复；get_block 发现 air 会替换旧格子。
完整 get_entities 新列表会清除本次半径/类型范围内已消失的旧实体；达到文档 40 个
实体上限时，列表可能被截断，不用“没出现在列表”推断消失，仍由 TTL 失效。
成功放置的类型和坐标可成为工作台等设施证据，不需要反复制造同一设施。
C 应持久化设施和目标状态，并在登录、重生、维度切换后使旧实体/坐标证据失效。
本模块不负责 checkpoint、角色动作互斥、任务图或自动补捡。

## 5. 主程序接入现状与 B/C 后续工作

- 默认启动 `python -B -m mcagent.runner` 即使用 observe_world 和 rank_targets，
  无需测试适配器。world 新增 blocks/entities/candidates、schema_version、observed_at、
  issues/errors；旧字段和 Observation 外层继续可用。
- 每轮查询 status/inventory/find_blocks/get_entities；events 仍每 3 轮、advancements
  仍每 5 轮查询，沿用 Runner 的游标和进度缓存。可选接口错误在 world.errors 中保留。
- 完整 A 观察账本保存在当前 `runner.world["observations"]`；传给 Planner 和常规
  轨迹的 world 省略该原始账本，保留候选 source。需要重新调用 rank_targets 时使用
  完整 runner.world，而不是省略账本后的视图。
- 主程序将本轮有效候选交给既有 _remember，供既有坐标检查使用。该坐标集合
  仍不能代替执行前的来源、新鲜度及实体位置复核；此部分由 C 完善。
- B 可直接消费 world.candidates，任务策略与提示词由 B 维护。
- C 在放置、失败、重生和切维度后回报事件，执行前重新验证，执行后检查库存。
- 本次仅替换 Runner 的 A 观察拼装，保存最近一轮 A 账本，并补齐 FakeAPI 的维度和
  实体观察数据。Planner、Runner.run/_call/_grounded、合成/生存策略、恢复及启动脚本
  均保持原样。未代替 B/C 完成各自模块，也未代替三人确认 M0。
