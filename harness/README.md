# Harness 参考实现

仅使用 Python 3.10+ 标准库，无需安装依赖。它不是 Minecraft 完整攻略或自动通关模型，而是一个可运行、可审计、便于改造的 Agent 框架。

## 运行

1. 在 https://skin.nmo.net.cn/ 注册并选中角色；完成 AIA 模型网关账号配置。
2. 复制 `.env.example` 为 `.env`，填写自己的皮肤站账号、模型 API Key 和模型 ID。真实模式会自动加载这个文件；同名进程环境变量优先。明文 `.env` 使用 UTF-8 编码，每行 `KEY=VALUE`，值可用成对单引号或双引号包裹；仅支持整行注释，不执行变量替换。Windows 用户填写后可执行 `python -B -m mcagent.config encrypt`，加密 `LLM_API_KEY` 和 `MC_AGENT_PASSWORD` 的值，其他设置保持明文；程序启动时会自动在内存中解密。修改 Key 或密码前执行 `python -B -m mcagent.config decrypt` 恢复这两个字段的明文，保存后再加密；其他设置可直接编辑。之前只加密了 API Key 的文件可再次执行 `encrypt`，补上密码加密。采用 Windows DPAPI，通常需要原电脑和原 Windows 账户才能解密，不适合作为跨机器备份。详细说明见仓库根目录 README。修改后重启程序生效。不要把 `.env` 或个人凭据提交到 Git。
3. 先执行离线冒烟测试（无账号，不会发送网络请求）：

    python -B -m mcagent.runner --offline-demo --log ../test/offline-demo.jsonl

4. 再使用实际端点和已授权账号：

    python -B -m mcagent.runner --goal "先采集原木、制作工作台，再制作石制工具" --goal-item stone_pickaxe --max-steps 100 --max-seconds 1200 --log ../test/bot-run.jsonl

项目根目录为 harness，运行前 cd 到 harness；或把 harness 添加到 PYTHONPATH。

测试脚本、临时日志、缓存和备份统一存放在仓库根目录 `test/`。其中测试脚本随仓库分发，运行日志、缓存和整合备份已被 Git 忽略。未指定 `--log` 时默认日志为 `test/trajectory.jsonl`。示例使用 `-B` 避免在源码目录生成 Python 字节码缓存。

游戏 API 默认使用校园网端点 `https://apiin.nmo.net.cn/api/v1`，需要在校内网络访问。
校外运行 Python Harness 时，把 `MC_AGENT_API_URL` 设置为公网地址 `https://mc-api.windywindie.top/api/v1`。
使用 PowerShell 启动脚本时，可通过 `-ApiBaseUrl https://mc-api.windywindie.top/api/v1` 切回公网。

直接运行 Python 时，可添加 `--live` 实时显示进服状态、动作执行前的决策理由与参数、动作结果。进服默认等待 45 秒，切服较慢时可使用 `--ready-timeout 120`；超时信息会保留最后的就绪状态或连接错误。

## 为什么这个框架更安全

- 统一处理业务层 ok/result/error；业务错误可能仍是 HTTP 200。
- 观察请求可以有限重试，状态改变请求**绝不自动重放**；否则网络超时可能造成重复操作。
- 实现动作白名单、坐标观察证据、拒绝聊天命令、等待 ready、忙碌态退避。
- 每轮记录 observation/decision/result/error 的 JSONL，可用于调试、复现分析、后续收集 Model 赛道训练数据。
- 自带步数、时间预算和连续失败保护；未达到 goal_item 不宣称完成。
- 同一角色重复登录可能挤掉旧 token，不要同时启动两个实例。
- 提示词不保证百分百正确；最终 advancement 成绩以服务器裁判记录为准。

## 高级改造

成员 C 已接入执行前检查、动作后验证、有界错误恢复，以及死亡/重生处理。受伤、低血量或近身敌对实体会直接进入本地生存恢复：先沿已检查的近邻地面撤退，再吃背包已有食物，观察实际回血后继续任务；每次最多 30 秒、6 个恢复动作，并共享整个任务预算。死亡/重生、无安全路线或恢复失败时暂停普通动作。模型模式默认 `--planning-mode llm`，每轮规划一次。工作台可显式选择 `--planning-mode hybrid`，在首次模型决策后连续执行确定性技能。等待模型时仍检查紧急状态，危险出现时丢弃迟到决策并进入本地处理。模块、验收命令、结果及剩余分工见 [成员 C 说明](../docs/MEMBER_C_README.md)。

线上入口在进服超时、观察故障、暂时断线或生存恢复失败后继续尝试，暂停期间默认每隔 5 秒检查游戏状态。`--session-wait-seconds` 指重复尝试补血或撤退的间隔，默认 30 秒。进服、恢复、等待旧模型请求退出和后续模型重试共享 `--max-seconds`。确认任务完成、总步数或时间用尽、收到 Ctrl+C 时主动下线。`--stop-on-incomplete` 仅兼容旧命令。库调用可传 `keep_connected=True` 让 Runner 按任务总预算恢复。

明确的动作失败达到单个方案的恢复上限时，线上模式会带着失败原因继续规划，仍受总步数和时间限制。方块搜索证据在有效期内可供下一轮核验，同格新观察优先。

接入 Runner 或解析 JSONL 时参见 [成员 C 接口参考](../docs/MEMBER_C_INTERFACES.md)。石镐验收和其他未完事项见 [待修问题](../docs/MEMBER_C_ISSUES.md)。

真正比赛更高效的版本应采用规划器（任务/依赖图）+ 低层执行器（路径、合成、战斗、窗口）+ 状态机（进度跟踪）+ 错误恢复；把规划从逐动作 LLM 改为任务级 LLM、动作级确定性执行通常更经济。建议先覆盖获取木材、制作工作台、石器、熔炉、食物等短任务，再扩展高价值进度。

本项目中的 FakeAPI 仅检验程序串联。真实世界的寻路和物品规则以实际线上结果为准，已验收的步骤见 [成员 C 验证结果](../docs/MEMBER_C_README.md#本轮验证结果)。
