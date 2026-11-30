# Minecraft API 兼容性记录

记录日期：2026-11-17。群文件与上游快照是契约来源，线上部署版本不能由仓库版本推断。

## 来源与版本

- 用户提供 agent-api-spec-dist.md：与教学包 reference/API_群文件_v1.3.md 内容一致；
  标题 v1.3，历史包含 1.3.1。公网入口为 https://mc-api.windywindie.top/api/v1。
- 教学包 reference/API_上游v1.3.11.md：2026-11-15 的上游规范快照。
- 2026-11-30 在线核对：上游 package.json 标记 **1.3.24**（commit `45f702a`）；
  本地桥接已 `git pull` 升级到 1.3.24 并重启（`src/index.js config.json`）。
  1.3.15–1.3.24 主要变化：按角色分配代理后端/`status.server`、死亡循环保护、
  `/chat` 可并发、氧气被实体 air_supply 覆盖的修复；本地单人部署使用 direct
  readiness，无影响。关键能力（`/control wait:false`、`status.speed/velocity`、
  `dig_unconfirmed`、`/stop` 释放锁、`move_to range:0`）在 1.3.14 即已具备。
- 2026-11-17 在线核对：上游 package.json 标记 1.3.14，文件 blob SHA
  `60a99e47bc39023187166a1080ba7a0d06cf6136`；API 文档 blob SHA
  `38d7c0e1d8435cfef5e5432044fdb94deb05ccdd`。
- 上游文档：https://github.com/Zyzzyva0381/mc-agent-api/blob/main/docs/API.md
- 上游版本：https://github.com/Zyzzyva0381/mc-agent-api/blob/main/package.json
- 线上校园网入口来自现有项目配置：https://apiin.nmo.net.cn/api/v1。
  真实验证状态以 MEMBER_A_RESULTS.md 和只读验收报告为准；服务端 build 未公开验证。

## 端点与参数

| 功能 | 方法/路径 | 参数或响应要点 | 本地验证 |
|---|---|---|---|
| 登录 | POST auth/login | username/password；token 在顶层 | Mock 成功、失败、缺少凭据；不重放 |
| 就绪 | GET status | ready 与 alive 必须明确 true | Mock 轮询、未就绪、无效 Token |
| 背包 | GET inventory | items[]、slot、count、held、empty_slots | 跨槽汇总、装备不重复、缺失值 |
| 方块 | POST find_blocks | types 可省略；radius 1..64；limit 正整数 | 列表和种类摘要两种返回 |
| 单格 | POST get_block | 精确整数 pos；not_loaded 不等于空气 | Mock 刷新/消失；只查询已观察坐标 |
| 实体 | POST get_entities | radius、类别/名称 types；动态 id | Mock 来源、浮点位置、5 秒寿命 |
| 事件 | GET events?since=N&limit=50 | seq 游标；limit 1..500；保留 has_more | Mock 去重、分页游标前推 |
| 进度 | POST advancements | status=completed、include_recipes=false | ID 兼容旧格式，保留完整原始结果 |
| 移动 | POST move_to | x/z/range 或已观察 entity_id | Mock 参数；只生成候选，不实行动作 |
| 挖掘 | POST dig | 精确方块 pos、collect=true | Mock 超时仅一次；真实原木采集通过 |
| 其它动作 | POST craft/place/window/act 等 | 同角色动作串行，由 C 管理 | Mock 不重放；真实木板/工作台合成通过 |

observe/act 仍只返回 result dict。成功结构异常转 TransportError；HTTP 200 的 ok=false
转 MinecraftError；HTTP 错误保留状态码与服务端上下文，429/5xx 观察有上限重试。
不重试 API 业务错误、不自动刷新 Token 或重复登录。Token/密码脱敏涵盖错误上下文、
异常信息和 repr；指标只记录元数据。

## 群文件 v1.3 与上游 v1.3.11 的重要差异

| 项目 | 群文件 | 上游 v1.3.11 / 后续 | 处理方式 |
|---|---|---|---|
| 地址/认证 | 固定公网/皮肤站 | 通用部署地址，认证/就绪适配器 | 配置化，不把示例域名当真实服 |
| 氧气 | 示例 oxygen=300 | 明确满值 20，-1 表示扣血 | 保留服务端值，不自行归一化 |
| 就绪 | 在目标服且存活 | 加载区块/实体；重生、切维度短暂 not_ready | 不捏造就绪，C 负责恢复 |
| 速度 | 未列 speed/velocity | 新增 speed/velocity，部分状态为 null | 原样保留 |
| 挖掘确认 | 旧描述较简 | dig_unconfirmed/protected_region 区别 | 错误码和上下文完整传给 C |
| 背包满 | 旧错误不够明确 | inventory_full，修复丢物问题 | 不把 missing_ingredients 当唯一失败 |
| 中断 | 旧 interrupted_by 描述 | 成功部分结果 interrupted_by；失败 cause/inner_code | 结果/错误都保留，不猜成功 |
| 实体 id | 消失即失效 | 登录/重生/维度切换后失效 | 短 TTL；C 重置会话证据 |
| 新操作 | 无 control/look | 后续增加控制/转向等能力 | 未擅自扩展现有模型动作白名单 |

事件示例存在 since=41 却包含 seq=40 的不一致，按文字契约 `seq > since` 消费，
原始批次仍保留供审计。窗口查看位于动作章节且会开关窗/寻路，既有 Client 却归入
QUERY_POST；本次保留旧白名单兼容，但禁止 window/view 自动重放。真实验收未调用，
具体动作锁行为仍待技术组确认。

## 未验证项

2026-11-17 用户授权后，独立测试适配器调用真实模型完成 3 次原木采集、木板和工作台
合成，背包核验通过，详见 MEMBER_A_EVALUATION.md。这覆盖该短任务的自动走近、
采集和合成，不泛化为所有路径或物品行为均通过。

实际线上服务版本、窗口行为、独立移动/放置、其它采集/拾取、死亡/重生/跨维度、
长时间断线恢复仍需 C 的执行器和更多授权端到端场景验收。
正式地图、边界和计分规则依公告，不从测试服坐标/草案推断。
