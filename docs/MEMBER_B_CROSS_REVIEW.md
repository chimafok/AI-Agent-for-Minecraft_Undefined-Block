# 给 C 分支的对照审查建议

> 写于 2026-11-19 深夜。B 组（本人）从 `codex/integrate-b-c` 视角对
> `codex/harness-rewrite` 做了一次只读审查。纯建议，不改代码。

## 一、值得肯定（真的，不是客套）

你的 `skills/` 拆分是这次审查里最扎实的部分：

- `mining.py` 的 `failed_ore_route` / `in_blocked_vein` 把"哪条矿路走过不通"
  记下来了，比我们只在 `_exhausted_targets` 里记一个粗粒度目标要细。
- `navigation.py` 的 `descent_step` / `return_step` / `local_exits` 是一套
  正经的向下挖路线系统，我们只有"挖脚下"和"横向绕开"两种土办法。
- `swimming.py` 我们完全没有——掉水里基本等于卡住，你至少有
  `swim_control` / `swim_obstruction` 的闭环。
- `memory.py` 用 SQLite 持久化技能成功率，思路是对的。

如果单看代码结构，`harness-rewrite` 比 `codex/integrate-b-c` 更"像"一个
工程化的 agent。这句话我认。

## 二、但是（重点来了）

架构完整和跑得通是两回事。以下是我们实际观测到的：

### 1. 效率

B 分支昨天的实测：**从零开始 2 小时挖到 y=25**，背包里有铁镐、铁锭、
火把、熔炉，钻石层就在脚下 9 格。

你的 13 个提交重写了 action lifecycle、curriculum、skill runtime，但
`codex/live-session-retreat` 和 `codex/harness-rewrite` 两个分支加起来
**没有任何一条公开的运行日志能证明挖到铁**，更别说钻石。

`MEMBER_C_ISSUES.md` 里你自己也写了："原木到石镐的线上端到端仍待通过"。
一个连"木→石"的线上链路都还没验完的 harness，重写 67 个文件、11000 行
新增代码，风险收益比有点感人了。

### 2. 抄作业要消化

`combat.py` 的 docstring 直接写了 "Mindcraft's self_defense mode"，
`defense_attack` 加了 `self_defense: True` 和 `max_hits` / `timeout` 参数。
问题是：**伺服器的 A 接口有没有这些参数？** 我们查过 `INTERFACES.md`，
`attack` 的契约里没有 `max_hits` / `self_defense`。如果伺服器忽略未知
参数，这段就是心理安慰；如果 servo 拒绝未知字段，这一步直接 400。

抄来的模式不是不能用，但要对着**我们的 API 契约**重新验一遍。这一环节
看起来跳过了。

### 3. 模型集成

`curriculum.decide` 里 `consult = self.mode == "llm" or request_model or
origin != self.last_recovery_origin` —— 也就是说，导航恢复只在"换了一个
原点"时才问模型。这个设计在理想 world 里很优雅，但我们的实测是：
**模型干预恰恰是 B 分支唯一挖到铁的路径**（模型在规则死循环里强行改道）。
把模型调用降到"换原点才咨询"，等于把最有效的那层判断又关掉了。

另外 `LLM_ENABLE_THINKING=1` 的 qwen 会输出 `reasoning_content`，B 分支
的 `OpenAIPlanner` 已经处理了 content 为空 + reasoning 兜底 + max_tokens
不足的截断问题（`max_tokens` 从 800 提到 8192，因为 800 时模型思考完
JSON 被挤掉，表现为 `invalid LLM response`）。如果你那边还留着旧的 800
或 4096 上限，深地下复杂观察会稳定复现这个错。

### 4. 会话生命周期

`SessionAccess` / `wait_for_session_ready` 这一套比我们原来的裸 `login`
健壮，但注意 `SESSION_END_OUTCOMES` 里加了 `plan_blocked`。B 分支的
教训是：**任何"计划阻塞"都不该直接结束会话**，应该先原地观察、换目标，
实在不行才停。我们为此把 `path_not_found` / `nothing_to_dig` /
`unknown_endpoint` 全部加进可恢复列表，才止住了"跑 10 分钟退 8 次"的
情况。`plan_blocked` 直接进 `SESSION_END_OUTCOMES`，历史可能会重演。

## 三、给下一步的几条具体建议

1. **先跑通再重写**。挑一条最短链路（空背包 → 木镐 → 石镐 → 挖 3 铁 →
   熔炼 → 铁镐），在伺服器上跑出一次完整日志。这比 13 个提交有说服力。
2. **对 A 接口做契约测试**。`attack` / `place` / `window/act` 的 args
   逐个对照 `INTERFACES.md`，别让抄来的参数静默变成 no-op。
3. **保留模型兜底**。规则做不了的场景（怪堵路、地形死循环、目标不可达）
   让模型接。B 分支的经验：模型兜底是最后那根救命绳。
4. **失败记忆要分场景**。`failed_ore_route` 很好，但别忘了区分"这条路
   当时有怪"和"这条路几何上不通"，否则一次被怪挡住的路会被永久拉黑。
5. **别把"架构完整"当成"功能完成"**。你现在的 `skills/` 像一套很漂亮的
   工具箱，但工具箱不等于家具。

## 四、结语

这次审查我学到不少：模块化技能库、失败记忆、地形路线、游泳闭环，
B 分支后面会挑实用的往自己的流水线里搬（如果还有时间）。

但也说句实话：**比赛看的是谁先挖到钻石，不是谁的文件拆得多。** 重写
harness 的勇气值得肯定，不过先把一条链路跑通，再谈"重写"和"替换"。

共勉。
