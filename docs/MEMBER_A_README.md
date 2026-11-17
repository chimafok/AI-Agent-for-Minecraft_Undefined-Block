# 成员 A：世界感知与探索

实现日期：2026-11-17。Python 3.10+，仅使用标准库。

初次交付的 83 项测试及真实只读验收证据见 MEMBER_A_RESULTS.md。
独立测试适配器的优化与真实模型采集/合成验收见 MEMBER_A_EVALUATION.md。
当前主程序已接入 A 的观察和目标排序；接线后的验收方式见下文。

```mermaid
flowchart LR
    API[公开 Minecraft API] --> Client[Client 校验 / 错误 / 指标]
    Client --> World[规范化 world 与原始观察账本]
    World --> Targets[来源 / 新鲜度 / 距离 / 风险筛选]
    Targets --> B[B 选择任务和决策]
    Targets --> C[C 执行前后验证与恢复]
    C -->|真实放置与失败反馈| World
```

## 模块与责任

- harness/mcagent/api.py：沿用原 Client，补强观察参数、精确方块坐标验证、业务/HTTP
  错误、敏感内容脱敏及请求耗时。核心方法签名和 result 返回格式保持兼容。
- harness/mcagent/perception.py：统一世界观察、背包合计、事件游标、原始响应账本。
- harness/mcagent/exploration.py：有来源的目标筛选、风险/距离/需求排序、失效与刷新、
  水平移动参数和精确采集坐标、确定性下一步建议。
- harness/mcagent/member_a_demo.py：独立离线功能演示及显式 --live 只读验收。
- harness/tests/test_api.py、test_perception.py、test_exploration.py：A 的专项测试。
- harness/tests/test_member_a_integration.py：直接使用正式 Runner 验证 A 观察/候选、
  原始证据交接、可选接口失败和工作台流程，无需覆盖 observe() 的测试适配器。

Runner.observe() 已调用 A 的 observe_world 和 rank_targets。主程序现在提供规范化的
world.blocks/entities/candidates、库存合计、来源时间及错误信息；完整原始账本仅保存在
当前 runner.world 中。事件/进度查询频率沿用既有设置。接口详情见 INTERFACES.md。
模型、运行循环、动作执行/验证/恢复、凭据加载及启动脚本保持原样。

掉落物候选提供实际观察的 x/y/z 和 range=0.5，可直接传给现有 Client。
执行前由 C 按实体 id 刷新位置；来源、维度及实体最多 5 秒的新鲜度检查继续保留。

## 快速使用

在项目 harness 目录运行（python 为本机可用的 Python 3.10+）：

```powershell
python -B -m unittest discover -s tests -v
python -B -m mcagent.member_a_demo
python -B -m mcagent.runner --offline-demo --max-steps 10 --log ../test/cache/member-a-regression.jsonl
```

正常启动命令保持不变，A 已默认接入：

```powershell
python -B -m mcagent.runner --goal "采集木头并制作工作台" --goal-item crafting_table --live
```

接线验证：完整回归 101 项测试通过；正式入口的离线流程以 dig → craft → craft
获得工作台并退出。测试日志：test/cache/member-a-main-observation-tests.txt；
离线轨迹：test/cache/member-a-main-observation.jsonl。本次未调用真实模型或登录测试服。

离线演示不读取 .env、不登录、不消耗模型额度，输出 test/cache/member-a-offline.json。
它演示原木候选、背包跨槽汇总、观察危险排序、坐标证据、过期重查、失败排除、
重新观察恢复、事件游标前推。不是 Minecraft 物理/寻路仿真。

实体候选使用同样的账本和来源检查，例如：

```python
world = observe_world(client, include_blocks=False, entity_types=["animal"])
animals = rank_targets(world, ["animal"])
```

## 真实只读验收

仅对已授权测试环境运行。确认没有其它 Runner/进服脚本控制同一角色，使用已有
harness/.env 或进程环境变量；凭据不需要发给其他成员。

```powershell
python -B -m mcagent.member_a_demo --live
```

需要 MC_AGENT_API_URL、MC_AGENT_USERNAME、MC_AGENT_PASSWORD；兼容现有 DPAPI 配置。
只登录并观察 status/inventory/find_blocks/get_entities/events/advancements，以及
对实际发现的候选查询 get_block，然后生成候选并下线注销。不会调用 AIA、采集、
移动、合成或 RCON。报告 test/cache/member-a-live.json 不含账号、密码、Token、聊天。
API/环境无可见原木时结果为 partial，不捏造候选也不宣称完整通过。

## 限制和改进范围

1. 提高的是观察一致性、坐标可审计性和故障可诊断性；500 方块的纯排序基准已测得
   明显改善，但不代表模型或网络加速。Client 仍使用 urllib，未增加连接池或依赖。
2. 危险排序只参考已观察内容；不模拟寻路，不猜测隐藏矿物和地图边界。
3. 世界快照分次获取；来源中有每次响应时间。C 应在执行前刷新过期信息。
4. 任务依赖、避免重复合成工作台、材料不足补齐、拾取和动作后置检查仍由 B/C
   完成。本次仅接入 A 的观察和候选，不实现这些策略或执行技能。
5. 窗口查看可能触发寻路/开关窗，保留旧查询接口但禁止自动重放；真实验收不调用
   window/view。窗口锁语义应由技术组确认，见 API_COMPATIBILITY.md。
6. 当前主程序的 A 接线使用 FakeAPI 验证；只读验收和离线 Demo 不能当成真实世界
   寻路或采集完成证据。此前用户授权的独立测试适配器完成过真实模型的采集→合成
   工作台任务，其报告不代表本次主程序接线已通过真实服复测。

## 真实模型任务复测（会改变测试世界）

只有在用户授权、测试服可用且同角色无其它 Runner 时执行：

```powershell
python -B -m mcagent.member_a_task_test --live --max-steps 10 --max-seconds 240
```

测试使用既有 B 模型 Client，直接消费 A 的观察和候选；仅允许观察、已观察坐标的
移动/原木采集、木板/工作台合成和本地等待，不调用管理接口或 RCON。完成条件是
背包工作台相对初始值增加 1，初始已有工作台不会被当成成功。模型/观察/动作/验证
分别计时；连续 3 次错误停止，传输超时不重放动作，最后再查库存解决不确定结果。
测试后自动下线，报告默认 test/cache/member-a-task.json。该工具是验收适配器，不是
新通用 Executor，不替代主程序的运行循环。
