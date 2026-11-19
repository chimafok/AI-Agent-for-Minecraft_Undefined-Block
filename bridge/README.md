# 本地桥接（走单机世界）

把 harness 的 HTTP 协议翻译成 Minecraft 协议，让 Agent 进你的**单人存档**。

```
Minecraft 存档（对局域网开放）
        ↑  Minecraft 协议
    mineflayer（Node.js）
        ↑  HTTP（mc-api 协议）
    本桥接服务  ←  harness
```

---

## 一、准备（你来做）

### 1. 打开单机世界并开放到局域网

游戏里按 `Esc` → **对局域网开放** → 记住游戏弹出的端口，例如：

```
本地游戏世界已在端口 54321 开放
```

**注意**：
- 端口每次开都可能变，记当前的
- 如果开了「允许作弊」，可以 `/gamemode creative` 类似操作（但桥接本身不发命令）
- 建议先造一个**测试场**：平地、放好箱子/熔炉/矿

### 2. 启动桥接服务

```powershell
cd bridge
$env:MC_PORT = "54321"        # 换成游戏里显示的端口
$env:MC_USERNAME = "Test_Bot" # 你的世界里没这个玩家也行
node server.js
```

看到这行就成功了：

```
[bridge] listening on http://127.0.0.1:8765/api/v1
```

### 3. 让 harness 指向桥接

```powershell
$env:MC_AGENT_API_URL = "http://127.0.0.1:8765/api/v1"
```

---

## 二、验证连接

```powershell
# 登录（触发 bot 进入世界）
curl -X POST http://127.0.0.1:8765/api/v1/auth/login `
  -H "Content-Type: application/json" `
  -d '{"username":"Test_Bot","password":"x"}'

# 看状态
curl http://127.0.0.1:8765/api/v1/status `
  -H "Authorization: Bearer local-lan-token"
```

正常返回：

```json
{"ok":true,"result":{"ready":true,"alive":true,"health":20,"food":20,"pos":[...],"dimension":"overworld"}}
```

---

## 三、已实现的端点

| 端点 | 说明 |
|---|---|
| `POST auth/login` | 连接 bot 进世界 |
| `GET status` | 位置/血量/饥饿/忙碌 |
| `GET inventory` | 背包物品与数量 |
| `POST find_blocks` | 按类型搜索附近方块 |
| `POST get_block` | 查单个方块 |
| `POST get_entities` | 附近实体 |
| `POST advancements` | 成就进度 |
| `GET events?since=N` | 事件流 |
| `POST dig` | 挖方块 |
| `POST move_to` | 寻路移动（坐标或实体） |
| `POST craft` | 合成 |
| `POST place` | 放置方块 |
| `POST attack` | 攻击实体 |
| `POST use_item` | 使用物品 |
| `POST equip` | 装备 |
| `POST chat` | 发消息（禁命令） |
| `POST posture` | 潜行 |
| `POST stop` | 停止动作 |
| `POST wait` | 等待 |

### 还没实现的

| 端点 | 原因 |
|---|---|
| `window/act` | 熔炉/工作台窗口操作未桥接（挖铁链会卡在熔炼） |
| `shoot` | 射箭未实现 |

**熔炼**是下一个要补的，跑铁锭链之前必须做。

---

## 四、参数

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `MC_HOST` | 127.0.0.1 | 局域网地址 |
| `MC_PORT` | 25565 | 游戏显示的端口 |
| `MC_USERNAME` | Test_Bot | bot 登录名 |
| `MC_VERSION` | 自动 | 一般不用填 |
| `BRIDGE_PORT` | 8765 | 桥接监听端口 |

---

## 五、限制

1. **只支持 Java 版**（mineflayer 不支持基岩版）
2. **必须开 LAN**（否则桥接连不上）
3. **创造模式的部分能力未实现**（比如直接给物品）
4. **窗口操作未桥接**（熔炉/附魔台/村民交易）

---

## 六、测试场建议

在单机世界造一个：

```
- 一片平地（30×30）
- 放一个箱子里全是材料（木头/煤/铁/圆石）
- 一块石头山（测试挖矿）
- 一个深坑（测试洞穴逻辑）
- 一些僵尸笼子（测试战斗）
```

这样挖铁链、战斗、洞穴、火把全部能在可控环境验证。
