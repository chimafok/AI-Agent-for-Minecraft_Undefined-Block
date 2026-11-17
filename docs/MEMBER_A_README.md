# 成员 A：世界感知与探索

实现日期：2026-11-17。Python 3.10+，仅使用标准库。

交付结果、83 项测试及真实只读验收证据见 MEMBER_A_RESULTS.md。
后续测试发现的问题、优化与真实模型采集/合成验收见 MEMBER_A_EVALUATION.md。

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
- harness/tests/test_member_a_integration.py：以测试内适配器验证 A 观察/候选与既有
  Runner/离线规划器完成工作台流程，不改动 C 的生产模块。

现有模型、Runner、凭据加载和启动脚本均保持原样。C 接入方式见 INTERFACES.md。

## 快速使用

在项目 harness 目录运行（python 为本机可用的 Python 3.10+）：

```powershell
python -B -m unittest discover -s tests -v
python -B -m mcagent.member_a_demo
python -B -m mcagent.runner --offline-demo --max-steps 10 --log ../test/cache/member-a-regression.jsonl
```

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
   完成。A 提供设施和库存证据，未擅自修改其模块。
5. 窗口查看可能触发寻路/开关窗，保留旧查询接口但禁止自动重放；真实验收不调用
   window/view。窗口锁语义应由技术组确认，见 API_COMPATIBILITY.md。
6. 真实采集/移动的端到端验收与三人 Review 仍属于后续共同集成，不能把只读验收
   或离线 Demo 当成真实 Minecraft 短任务完成证据。新增测试适配器已在用户明确
   授权后完成真实模型的采集→合成工作台任务，但没有替代 C 的生产 Runner 接入。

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
新通用 Executor，不修改 B/C 的生产模块。
