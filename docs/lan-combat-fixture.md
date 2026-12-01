# 6859 怪物场景复测

场地位于主世界 `(1632, 230, 1600)`。脚本逐场清理怪物、掉落和临时方块，保留地板和外墙供复测。专用测试 Bot 默认使用钻石剑、副手盾和全套钻石护甲。血量、空手和无盾场景会调整相应条件。可以在房间内用旁观模式观看。

从仓库根目录运行。需要已安装依赖的本地 `mc-agent-api`、仓库的 Python `.venv`，以及可用离线账号加入的 Java 1.21.11 测试世界。

```powershell
node tests/lan/combat_fixture.cjs --list
node tests/lan/combat_fixture.cjs
node tests/lan/combat_fixture.cjs skeleton-shield creeper-shield
node tests/lan/combat_fixture.cjs --reset
```

`--setup` 只搭建或复位场地。默认连接本机 6859，管理员用 `Route1201A6859`，测试角色用 `MobFixture6859`。使用其他测试世界时，可分别通过 `MC_FIXTURE_PORT`、`MC_FIXTURE_OP`、`MC_FIXTURE_BOT` 和 `MC_API_DIR` 指定端口、已有权限的管理员、专用测试角色和 API 目录。

| 场景 | 核对证据 |
| --- | --- |
| `zombie-health-11` / `zombie-health-12` | 首次生存接管或接战日志记录实际血量，核对 11 血撤退、12 血举盾后挥击。 |
| `zombie-unarmed` / `zombie-without-shield` | 空手时撤离，持剑无盾时仍主动接战。 |
| `two-with-distant-zombie` / `two-with-distant-archer` / `two-with-isolated-zombie` | 比较两只近怪之外的第三只在自身距离之外、射线畅通或完全隔绝时的计数。远程计数场景固定怪物起始位置，实际射击和格挡由 `skeleton-escape` 和 `skeleton-shield` 核验。 |
| `creeper-escape` | 苦力怕触发生存接管，撤退日志出现距离增加。 |
| `creeper-shield` | 无退路时收到举盾回执，并观察到服务器格挡事件或盾耐久消耗。 |
| `skeleton-escape` | 空手遇射手时横移或撤退。 |
| `skeleton-shield` / `blaze-shield` | 对照服务器盾耐久变化和 Bot 对目标造成伤害的先后顺序。 |
| `mining-isolated` / `mining-open` | 复用同一矿道的隔离布置，核对确认隔绝时继续工作、空手遇通路内敌怪时先撤离。 |
| `zombie-target` | 指定接战僵尸，核对击杀结果与新掉落的腐肉。 |
| `ghast-reflect` / `ghast-retreat` | 核对火球回执匹配实际实体，并验证 11 血撤退时只尝试回击一次已进入挥击距离的火球。 |

每批日志保存在 `.harness/lan-combat-fixture/` 对应的时间目录下。`summary.json` 记录各场判定和进程结果，单场目录的 `events.jsonl` 保留动作和事件证据，`console.log` 用于查看连接与运行输出。任何一场证据未达预期时，命令返回非零状态。
