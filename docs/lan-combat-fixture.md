# 6859 怪物场景复测

默认测试房间位于主世界 `(1632, 230, 1600)`。脚本会搭建房间，并逐场清除房内的非玩家实体、掉落和临时方块。请在获授权的专用测试世界运行，并保持房间内只有测试角色和旁观者。测试 Bot 默认使用钻石剑、副手盾和全套钻石护甲，单场按预期调整血量与装备。实际接战与撤退规则见 [开发与测试指南](development.md#夜间战斗)。

## 准备与运行

从仓库根目录运行。需要 Node.js、仓库的 Windows `.venv`、已安装依赖的本地 `mc-agent-api`，以及本机可用离线账号加入的 Java 1.21.11 世界。管理员角色须有权限运行传送、场地布置和游戏规则指令，且与测试 Bot 使用不同名字。环境安装见 [README](../README.md#连接局域网世界)。

```powershell
node tests/lan/combat_fixture.cjs --list
node tests/lan/combat_fixture.cjs --setup
node tests/lan/combat_fixture.cjs
node tests/lan/combat_fixture.cjs skeleton-shield creeper-shield
node tests/lan/combat_fixture.cjs --night-land skeleton-shield creeper-escape
node tests/lan/combat_fixture.cjs --reset
```

| 入口 | 用途 |
| --- | --- |
| `--list` | 列出场景键和预期结果，可离线运行。 |
| `--setup` / `--reset` | 只建置或复位房间。`--reset` 要求现有场地标记。 |
| 无选项或指定场景名 | 无场景名时运行全部场景。可依次列出要重跑的场景名。 |
| `--night-land` | 在配置的天然陆地点位运行。可追加要重跑的场景名。 |

默认连接 `127.0.0.1:6859`，管理员用 `Route1201A6859`，测试角色用 `MobFixture6859`。可用 `MC_FIXTURE_PORT`、`MC_FIXTURE_OP`、`MC_FIXTURE_BOT` 和 `MC_API_DIR` 覆盖端口、管理员、测试角色和 API 目录。

`--night-land` 的点位按 6859 测试世界的实际地形配置。切换端口时先确认这些坐标的地面和净空条件。每场核对午夜和天然落脚点。苦力怕场景会暂时关闭怪物对方块的破坏，保留对实体的爆炸效果。收尾移除带测试标记的怪物并恢复时钟与游戏规则，恢复证据写在 `environment.json`。

## 场景和通过条件

| 场景 | 核对证据 |
| --- | --- |
| `neutral-mobs` | 三种默认中立怪物均未计入撤退敌情，也未成为攻击目标。 |
| `hoglin-avoid` / `magma-cube-avoid` / `slime-avoid` / `warden-escape` | 满血持剑时仍触发撤退，按 Bot 实际坐标核对拉远距离。 |
| `witch-zombie-policy` / `phantom-zombie-policy` / `drowned-zombie-policy` | 在 12 点血时锁定目标，短暂举盾后挥击。 |
| `shulker-attack` / `shulker-bullet` | 11 点血时服务器记录对潜影贝造成伤害。弹丸场景核对挥击实体 ID，并观察弹丸在撞到 Bot 前消失。 |
| `zombie-health-11` / `zombie-health-12` | 首次生存接管或接战日志记录实际血量，核对 11 血撤退、12 血举盾后挥击。 |
| `zombie-unarmed` / `zombie-without-shield` | 空手时撤离，持剑无盾时仍主动接战。 |
| `three-zombies` | 三只活跃僵尸触发撤退，核对撤退派发、拉开距离和仍在追击范围内时的动作。报告另记录连续移动采样的最长间隔，以及停顿期间被场景怪物命中的次数。 |
| `three-zombies-corner` / `zombie-corner-unarmed` | 用同一条窄走廊核对持武器时的举盾与原地反击，以及空手时继续防守。 |
| `two-with-distant-zombie` / `two-with-distant-archer` / `two-with-isolated-zombie` | 比较第三只在自身距离之外、射线畅通或完全隔绝时的计数。已触发撤退时，等其余敌怪也超出各自的追击距离才结束。远程计数场景固定怪物起始位置，实际射击和格挡由 `skeleton-escape` 和 `skeleton-shield` 核验。 |
| `skeleton-pursuit-exit` | 固定骷髅的位置，核对越过 18 格追击判定线后才结束撤退。 |
| `creeper-escape` | 苦力怕触发生存接管，撤退日志出现距离增加。 |
| `creeper-shield` | 无退路时收到举盾回执，并观察到服务器格挡事件或盾耐久消耗。 |
| `skeleton-escape` | 空手遇射手时横移或撤退。 |
| `skeleton-shield` / `blaze-shield` | 对照服务器盾耐久变化和 Bot 对目标造成伤害的先后顺序。 |
| `mining-isolated` / `mining-open` | 复用同一矿道的隔离布置，核对确认隔绝时继续工作、空手遇通路内敌怪时先撤离。 |
| `zombie-target` | 指定接战无掉落的僵尸，核对服务端死亡和 Bot 在重新查询后的击杀结果。 |
| `ghast-reflect` / `ghast-retreat` | 核对火球回执匹配实际实体，并验证 11 血撤退时只尝试回击一次已进入挥击距离的火球。 |

## 日志与排查

每批日志保存在 `.harness/lan-combat-fixture/` 下的时间目录。先查看 `summary.json` 里的 `pass` 和场景目录，再用该场的 `events.jsonl` 核对动作、伤害与追击证据，或用 `console.log` 检查连接及运行输出。任一场景失败时，命令返回非零状态。启动前若提示测试 Bot 已在线，先结束原测试再重跑。提示天然落脚点变化时，检查对应地形或改用默认测试房间。过往真机结果见 [变更报告](../CHANGE_REPORT.md#2026-年-12-月-1-日怪物战斗-lan-验收)。
