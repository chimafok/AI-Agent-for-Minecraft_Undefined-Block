const { spawn } = require('node:child_process')
const { once } = require('node:events')
const { createWriteStream, mkdirSync, readFileSync, writeFileSync } = require('node:fs')
const { join, resolve } = require('node:path')
const { setTimeout: pause } = require('node:timers/promises')

const root = resolve(__dirname, '../..')
const api = resolve(process.env.MC_API_DIR || join(root, '.harness', 'mc-agent-api'))
const port = Number(process.env.MC_FIXTURE_PORT || 6859)
const operator = process.env.MC_FIXTURE_OP || 'Route1201A6859'
const actor = process.env.MC_FIXTURE_BOT || 'MobFixture6859'
const python = join(root, '.venv', 'Scripts', 'python.exe')
let origin = [1632, 230, 1600]
const dryGround = /^(grass_block|dirt|coarse_dirt|podzol|stone|andesite|granite|diorite|sand|red_sand|gravel|calcite|tuff|clay|mud)$/
const wetOrHazard = /water|lava|bubble|kelp|seagrass|powder_snow|fire|magma|cactus|berry/
const cornerLand = { start: [1568.5, 63, 1658.5], enemies: [
  [1568.5, 63, 1660.02], [1568.5, 63, 1660.70], [1568.5, 63, 1661.38],
] }
const landSites = {
  open: { start: [1637.5, 63, 1660.5] },
  'skeleton-pursuit-exit': { start: [1638.5, 68, 1550.5] },
  'blaze-shield': { start: [1638.5, 68, 1550.5], enemies: [[1638.5, 68, 1542.5]] },
  'three-zombies-corner': cornerLand,
  'zombie-corner-unarmed': cornerLand,
  'creeper-shield': cornerLand,
  'two-with-isolated-zombie': { start: [1703.5, 94, 1623.5], enemies: [
    [1704.6, 94, 1623.5], [1703.5, 94, 1622.4], [1702.5, 91, 1624.5],
  ] },
  'mining-isolated': { start: [1633.5, 63, 1734.5], enemies: [[1636.5, 63, 1733.5]] },
  'mining-open': { start: [1615.5, 69, 1655.5], enemies: [[1615.5, 68, 1653.5]] },
}
let tag = 'mc_harness_combat_fixture'
const tool = 'diamond_sword'
const shield = 'shield'
const armor = ['helmet', 'chestplate', 'leggings', 'boots']
const armorSlots = ['head', 'chest', 'legs', 'feet']
const near = [0.5, 0, 0.5]
const at = (offset) => origin.map((value, axis) => value + offset[axis])
const coords = (offset) => at(offset).join(' ')
const uuidInts = uuid => uuid.replaceAll('-', '').match(/.{8}/g).map(part => Number.parseInt(part, 16) | 0)
const fill = (from, to, block) => `/fill ${coords(from)} ${coords(to)} minecraft:${block}`
const set = (point, block) => `/setblock ${coords(point)} minecraft:${block}`
const cover = [[[1, 0, -2], [5, 2, -2], 'bedrock']]
const trap = [
  [[-1, 0, -4], [1, 2, 1], 'bedrock'],
  [[0, 0, -3], [0, 1, 0], 'air'],
]
const mine = [
  [[-7, 0, -2], [6, 3, 2], 'bedrock'],
  [[-6, 0, 0], [0, 1, 0], 'air'],
  [[2, 0, 0], [5, 1, 0], 'air'],
  [[0, 0, 1], [0, 1, 1], 'oak_log'],
]

const event = (rows, name, check = () => true) => rows.some(row => row.类型 === name && check(row.数据))
const action = (rows, check) => rows.some(row => row.类型 === '动作' && check(row.意图.action, row.结果))
const retreated = rows => event(rows, '撤离进度', data => data.位移 >= 0.25 && data.威胁距离变化 >= 0.1)
const gatheredLog = rows => action(rows, (act, result) => act.name === 'dig' && act.block === 'oak_log' && result?.状态 === '已确认')
const seenCreeper = rows => event(rows, '生存接管', data => data.敌情.some(entity => entity.名称 === 'creeper'))
const blockedWithShield = (rows, native) => event(rows, '举盾回执') && (native.shieldBlocks > 0 || native.shieldWear > 0)
const swung = rows => event(rows, '指定攻击回执', data => data.挥击?.length > 0)
const firstFight = rows => rows.find(row => row.类型 === '接战')?.数据
const retreatAt = (rows, check) => event(rows, '生存接管', check)
const withdrewFromThree = rows => {
  let retreating = false
  let withdrew = false
  for (const row of rows) {
    if (row.类型 === '生存接管' && row.数据.计入敌怪?.length >= 3) retreating = true
    if (row.类型 === '撤退结束') retreating = false
    if (row.类型 === '接战' && (retreating || row.数据.计入敌怪?.length >= 3)) return false
    if (retreating && row.类型 === '动作' && row.结果?.状态 !== '派发前取消') {
      const act = row.意图.action
      if (act.name === 'attack') return false
      if ((act.name === 'control' && act.emergency && act.args.forward) || act.purpose === 'retreat_walk') withdrew = true
    }
  }
  return withdrew
}
const closeZombie = { mob: 'zombie', pos: [0.5, 0, -2.4] }
const cornerZombie = { ...closeZombie, pos: [0.5, 0, -1.4], nbt: 'NoAI:1b' }
const secondZombie = { mob: 'zombie', pos: [-2.2, 0, 0.5] }
const distantZombie = { mob: 'zombie', pos: [0.5, 0, -7.5], nbt: 'NoAI:1b' }
const noThreatAction = (rows, id) => !retreatAt(rows, data => data.计入敌怪?.includes(id))
  && !action(rows, act => act.target_entity === id)
const avoided = (rows, native) => {
  const { id, position } = native.spawnedMobs[0]
  const distance = point => Math.hypot(...point.map((value, axis) => value - position[axis]))
  const started = rows.findIndex(row => row.类型 === '生存接管' && row.数据.计入敌怪?.includes(id))
  return started >= 0 && event(rows.slice(started + 1), '撤离进度', data => data.位移 >= 0.25
    && distance(data.坐标) > distance(data.起点) + 0.1)
    && !action(rows, act => act.name === 'attack' && act.target_entity === id)
}
const fightsAsZombie = (rows, native) => {
  const id = native.spawnedMobs[0].id
  const guard = rows.findIndex(row => action([row], act => act.purpose === 'engagement_guard' && act.target_entity === id))
  return guard >= 0 && event(rows, '接战', data => data.目标 === id && data.血量 === 12)
    && event(rows.slice(guard + 1), '指定攻击回执', data => data.目标 === id && data.挥击?.length > 0)
}
const zombiePolicy = { ...closeZombie, health: 12, nbt: 'NoAI:1b', check: fightsAsZombie }

const cases = {
  'neutral-mobs': { ...cornerZombie, mob: 'zombified_piglin', extra: [
    { ...cornerZombie, mob: 'piglin', pos: [-1.5, 0, 0.5], nbt: 'NoAI:1b,IsImmuneToZombification:1b' },
    { ...cornerZombie, mob: 'enderman', pos: [2.5, 0, 0.5] }],
    check: (rows, native) => native.spawnedMobs.every(mob => noThreatAction(rows, mob.id)),
    expect: '僵尸猪灵、猪灵、末影人默认不计入敌情，也不主动攻击' },
  'hoglin-avoid': { ...closeZombie, mob: 'hoglin', nbt: 'NoAI:1b,IsImmuneToZombification:1b',
    check: avoided, expect: '持剑满血遇到疣猪兽也直接躲避' },
  'magma-cube-avoid': { ...cornerZombie, mob: 'magma_cube',
    check: avoided, expect: '持剑满血遇到岩浆怪也直接躲避' },
  'slime-avoid': { ...cornerZombie, mob: 'slime',
    check: avoided, expect: '持剑满血遇到史莱姆也直接躲避' },
  'warden-escape': { ...distantZombie, mob: 'warden', check: avoided,
    expect: '持剑满血遇到尚未进入挥击距离的监守者就撤离' },
  'witch-zombie-policy': { ...zombiePolicy, mob: 'witch',
    expect: '12 点血遇到女巫，按僵尸规则举盾再挥击' },
  'phantom-zombie-policy': { ...zombiePolicy, mob: 'phantom',
    expect: '12 点血遇到幻翼，按僵尸规则举盾再挥击' },
  'drowned-zombie-policy': { ...zombiePolicy, mob: 'drowned',
    expect: '12 点血遇到溺尸，按僵尸规则举盾再挥击' },
  'shulker-attack': { ...closeZombie, mob: 'shulker', health: 11, nbt: 'NoAI:1b',
    check: (rows, native) => !retreatAt(rows, data => data.计入敌怪?.includes(native.spawnedMobs[0].id))
      && native.firstAttack !== null,
    expect: '11 点血仍在有效站位直接攻击潜影贝' },
  'shulker-bullet': { ...distantZombie, mob: 'shulker', shulkerBullet: true,
    check: (rows, native) => native.projectileGoneDistance > 0.9
      && event(rows, '击打潜影弹', data => data.实体 === native.projectile && data.命中),
    expect: '锁定潜影弹，命中相同实体，并观测到它在碰撞前消失' },
  'zombie-unarmed': { ...closeZombie, unarmed: true, check: rows => retreated(rows) && !swung(rows), expect: '无武器时撤离' },
  'zombie-health-11': { ...closeZombie, health: 11,
    check: rows => retreatAt(rows, data => data.血量 === 11) && !swung(rows), expect: '11 点血时撤离' },
  'zombie-health-12': { ...closeZombie, health: 12, nbt: 'NoAI:1b',
    check: rows => firstFight(rows)?.血量 === 12 && swung(rows), expect: '12 点血时接战' },
  'zombie-without-shield': { ...closeZombie, noShield: true,
    check: rows => swung(rows) && !event(rows, '举盾回执'), expect: '无盾时持剑接战' },
  'three-zombies': { ...closeZombie, extra: [secondZombie, { ...closeZombie, pos: [-1.5, 0, -1.7] }],
    check: (rows, native) => withdrewFromThree(rows) && retreated(rows) && !event(rows, '撤退结束')
      && native.movementSamples > 0 && native.longestMovementGapMs <= 1500,
    expect: '三只活跃僵尸触发撤退，确认脱离前持续拉开距离' },
  'three-zombies-corner': { ...cornerZombie, layout: trap, extra: [
    { ...cornerZombie, pos: [0.5, 0, -2.1] }, { ...cornerZombie, pos: [0.5, 0, -2.8] }],
    check: (rows, native) => {
      const guard = rows.findIndex(row => row.类型 === '动作' && row.意图.action.purpose === 'retreat_guard')
      return guard >= 0 && retreatAt(rows, data => data.计入敌怪.length === 3) && native.firstAttack !== null
        && action(rows.slice(guard + 1), (act, result) => act.purpose === 'retreat_counter' && result?.状态 === '已确认')
    },
    expect: '三只僵尸堵住走廊时，举盾后原地反击' },
  'zombie-corner-unarmed': { ...cornerZombie, layout: trap, unarmed: true,
    check: rows => retreatAt(rows, data => data.计入敌怪.length === 1) && !swung(rows),
    expect: '空手被堵住时保持防守' },
  'two-with-distant-zombie': { ...closeZombie, extra: [secondZombie, distantZombie],
    check: rows => firstFight(rows)?.计入敌怪.length === 2 && swung(rows), expect: '8 格外的第三只僵尸不计入' },
  'two-with-distant-archer': { ...closeZombie, nbt: 'NoAI:1b', extra: [
    { ...secondZombie, nbt: 'NoAI:1b' }, { ...distantZombie, mob: 'skeleton', pos: [0.5, 0, -8.5] }],
    check: rows => withdrewFromThree(rows) && !event(rows, '撤退结束'),
    expect: '8 格外有射线的骷髅计入第三只并触发撤退' },
  'skeleton-pursuit-exit': { mob: 'skeleton', pos: [0.5, 0, -10.5], nbt: 'NoAI:1b', unarmed: true, duration: 16,
    check: (rows, native) => event(rows, '撤退结束', data => Math.hypot(...data.坐标.map((value, axis) =>
      value - native.spawnedMobs[0].position[axis])) > 18), expect: '跑出骷髅追击距离后才结束撤退' },
  'two-with-isolated-zombie': { ...secondZombie, layout: mine, extra: [
    { ...secondZombie, pos: [-1.3, 0, 0.5] }, { ...distantZombie, pos: [3.75, 0, 0.5] }],
    check: (rows, native) => {
      const [nearOne, nearTwo, isolated] = native.spawnedMobs
      const excludesIsolated = data => data?.计入敌怪?.includes(nearOne.id) && data.计入敌怪.includes(nearTwo.id)
        && !data.计入敌怪.includes(isolated.id)
      return (excludesIsolated(firstFight(rows)) && swung(rows))
        || retreatAt(rows, data => excludesIsolated(data) && Math.hypot(...isolated.position.map((value, axis) =>
          value - data.坐标[axis])) <= 3.5)
    },
    expect: '仍在距离内的第三只僵尸确认隔绝后退出计数' },
  'creeper-escape': { mob: 'creeper', pos: [0.5, 0, -3.5], check: rows => seenCreeper(rows) && retreated(rows),
    expect: '从苦力怕身边撤离' },
  'creeper-shield': { mob: 'creeper', pos: [0.5, 0, -2], layout: trap,
    check: (rows, native) => seenCreeper(rows) && blockedWithShield(rows, native), expect: '无退路时举盾挡苦力怕爆炸' },
  'skeleton-escape': { mob: 'skeleton', pos: [0.5, 0, -7.5], layout: cover, unarmed: true,
    check: rows => (event(rows, '躲避来箭', data => data.移动确认) || event(rows, '撤离进度'))
      && !action(rows, act => act.summary.includes('掩体')), expect: '无武器时横移或撤离，选路不依赖墙后掩体' },
  'skeleton-shield': { mob: 'skeleton', pos: [0.5, 0, -5], goalMob: 'skeleton', duration: 16, layout: cover,
    check: (rows, native) => blockedWithShield(rows, native) && native.attackAfterBlock,
    expect: '先实际格挡骷髅射击，随后由 Bot 挥击目标' },
  'mining-isolated': { mob: 'zombie', pos: [3.75, 0, 0.5], layout: mine, goalItem: 'oak_log',
    check: gatheredLog, expect: '确认隔墙时继续采集矿道旁的原木' },
  'mining-open': { mob: 'zombie', pos: [3.75, 0, 0.5], layout: [...mine, [[1, 0, 0], [1, 1, 0], 'air']], unarmed: true,
    goalItem: 'oak_log', check: rows => {
      const retreat = rows.findIndex(row => row.类型 === '生存接管' && row.数据.敌情.some(entity => entity.名称 === 'zombie'))
      return retreat >= 0 && !gatheredLog(rows.slice(0, retreat)) && retreated(rows)
    }, expect: '同一矿道打开连通口后，先撤离再工作' },
  'zombie-target': { mob: 'zombie', pos: [0.5, 0, -2.25], goalMob: 'zombie', duration: 16,
    nbt: 'DeathLootTable:"minecraft:empty"', check: (rows, native) => native.targetDied && native.itemDrops === 0
      && event(rows, '指定击杀结果', data => data.结果 === '目标完成'),
    expect: '指定击杀无掉落的僵尸，重新查询后确认目标消失' },
  'blaze-shield': { mob: 'blaze', pos: [0.5, 0, -5], goalMob: 'blaze', duration: 20,
    nbt: 'Health:40.0f,attributes:[{id:"minecraft:max_health",base:40.0d}]',
    check: (rows, native) => blockedWithShield(rows, native) && native.attackAfterBlock,
    expect: '格挡烈焰人火球后挥击' },
  'ghast-reflect': { mob: 'ghast', pos: [0.5, 0, -8], goalMob: 'ghast', duration: 18, nbt: 'ExplosionPower:0',
    check: rows => event(rows, '恶魂火球挥击回执', data => data.匹配), expect: '近身反弹恶魂火球' },
  'ghast-retreat': { mob: 'ghast', pos: [0.5, 0, -8], goalMob: 'ghast', duration: 10, health: 11,
    nbt: 'NoAI:1b', projectile: [0.5, 1.25, -2.15], check: rows => {
      const reflection = rows.findIndex(row => row.类型 === '回击恶魂火球')
      return reflection >= 0 && rows[reflection].数据.撤退中 && rows[reflection].数据.命中
        && !event(rows.slice(reflection + 1), '回击恶魂火球') && retreated(rows.slice(reflection + 1))
    }, expect: '11 血撤退时，回击一次已经进入挥击距离的火球' },
}

async function until(check, label, timeout = 8000) {
  const deadline = Date.now() + timeout
  while (Date.now() < deadline) {
    const value = check()
    if (value) return value
    await pause(80)
  }
  throw new Error(`等待超时: ${label}`)
}

async function main() {
  const args = process.argv.slice(2)
  if (args[0] === '--list') {
    for (const [name, scene] of Object.entries(cases)) console.log(`${name}  ${scene.expect}`)
    return
  }
  const nightLand = args[0] === '--night-land'
  if (nightLand) {
    args.shift()
    tag += '_land'
  }
  const mode = ['--setup', '--reset'].includes(args[0]) ? args.shift() : 'run'
  const selected = args.length ? args : Object.keys(cases)
  if ((nightLand && mode !== 'run') || selected.some(name => !Object.hasOwn(cases, name)) ||
      !Number.isInteger(port) || port < 1 || port > 65535 ||
      operator === actor || [operator, actor].some(name => !/^[A-Za-z0-9_]{3,16}$/.test(name))) {
    throw new Error('请从 --list 选择场景，并使用有效且不同的管理员与测试 Bot 名称')
  }

  const mineflayer = require(join(api, 'node_modules/mineflayer'))
  const { Vec3 } = require(join(api, 'node_modules/vec3'))
  const admin = mineflayer.createBot({ host: '127.0.0.1', port, username: operator, version: '1.21.11', auth: 'offline' })
  const marker = [-10, 6, -12]
  const localPos = (point) => new Vec3(...at(point))
  const block = (point) => admin.blockAt(localPos(point))?.name
  const command = async (line) => {
    admin.chat(line)
    await pause(180)
  }
  const player = () => admin.players[actor]?.entity
  const region = () => `x=${origin[0]-10},y=${origin[1]-1},z=${origin[2]-12},dx=20,dy=7,dz=24`
  const stamp = new Date().toISOString().replace(/[:.]/g, '-')
  const output = join(root, '.harness', 'lan-combat-fixture', stamp)
  let original
  let originalClock
  let landActive = false
  let originalMobGriefing
  let ownsRoom = false
  const environment = { mode: nightLand ? 'night-land' : 'default' }

  const ensureQuietRoom = () => {
    const others = Object.values(admin.players).filter(entry => {
      if (entry.username === operator || entry.gamemode === 3 || !entry.entity) return false
      const [x, y, z] = entry.entity.position.toArray().map((value, axis) => value - origin[axis])
      return Math.abs(x) < 11 && y >= -1 && y < 7 && Math.abs(z) < 13
    })
    if (others.length) throw new Error(`场地内有其他玩家: ${others.map(entry => entry.username).join(', ')}`)
  }

  async function reset() {
    if (nightLand) {
      await command(`/kill @e[tag=${tag}]`)
      return
    }
    await command(`/kill @e[type=!minecraft:player,${region()}]`)
    await command(fill([-9, 0, -11], [9, 5, 11], 'air'))
    await until(() => block([0, 0, 0]) === 'air' && block([0, 4, 0]) === 'air', '场地复位')
  }

  function landFloor(point) {
    const surface = admin.blockAt(point.offset(0, -1, 0), false)
    const body = [point, point.offset(0, 1, 0)].map(part => admin.blockAt(part, false))
    return surface?.boundingBox === 'block' && dryGround.test(surface.name) &&
      body.every(part => part?.boundingBox === 'empty' && !wetOrHazard.test(part.name)) ? surface.name : null
  }

  async function enterLand(site) {
    const [x, y, z] = site.start
    origin = [x - 0.5, y, z - 0.5]
    const view = new Vec3(x, y + 8, z)
    if (admin.entity.position.distanceTo(view) >= 1) {
      await command(`/execute in minecraft:overworld run tp @s ${view.toArray().join(' ')}`)
    }
    await until(() => admin.entity.position.distanceTo(view) < 1 && block([0, -1, 0]), '加载天然地表')
    if (!landFloor(new Vec3(...site.start))) throw new Error(`天然落脚点已变化: ${site.start.join(' ')}`)
    ensureQuietRoom()
  }

  function spawnAt(entry, site, index) {
    const desired = site?.enemies?.[index] ?? at(entry.pos)
    if (!site || entry.mob === 'ghast') return desired
    for (const dy of site.enemies ? [0] : [0, 1, -1, 2, -2, 3, -3, 4, -4]) {
      const point = new Vec3(desired[0], desired[1] + dy, desired[2])
      if (landFloor(point)) return point.toArray()
    }
    throw new Error(`${entry.mob} 缺少干燥落脚点: ${desired.join(' ')}`)
  }

  async function freezeNight() {
    await until(() => admin.time.bigTime !== null && typeof admin.time.doDaylightCycle === 'boolean', '读取世界时钟')
    const time = admin.time.bigTime
    const night = time / 24000n * 24000n + 18000n
    if (time < 0n || night > 2147483647n || time > 2147483647n) throw new Error('当前世界时间超出可复位范围')
    originalClock = { time, advances: admin.time.doDaylightCycle }
    environment.originalClock = { time: Number(time), advances: originalClock.advances }
    writeFileSync(join(output, 'environment.json'), JSON.stringify(environment, null, 2) + '\n')
    await command('/gamerule minecraft:advance_time false')
    await until(() => admin.time.doDaylightCycle === false, '暂停昼夜循环')
    await command(`/time set ${night}`)
    await until(() => admin.time.bigTime === night && admin.time.isDay === false, '确认午夜')
    environment.testDayTime = Number(night)
  }

  async function restoreClock() {
    await command(`/time set ${originalClock.time}`)
    try {
      await until(() => admin.time.bigTime === originalClock.time, '还原测试前的世界时间')
    } finally {
      await command(`/gamerule minecraft:advance_time ${originalClock.advances}`)
      await until(() => admin.time.doDaylightCycle === originalClock.advances, '还原昼夜循环')
    }
    environment.clockRestored = true
  }

  async function mobGriefing() {
    let value
    const message = line => {
      const match = line.match(/\bmob_griefing\b.*\b(true|false)\b/)
      if (match) value = match[1] === 'true'
    }
    admin.on('messagestr', message)
    try {
      await command('/gamerule minecraft:mob_griefing')
      await until(() => value !== undefined, '读取爆炸地形规则')
      return value
    } finally {
      admin.off('messagestr', message)
    }
  }

  async function restoreMobGriefing() {
    if (originalMobGriefing === undefined) return
    await command(`/gamerule minecraft:mob_griefing ${originalMobGriefing}`)
    if (await mobGriefing() !== originalMobGriefing) throw new Error('未恢复爆炸地形规则')
    originalMobGriefing = undefined
    environment.mobGriefingRestored = true
  }

  async function setup() {
    if (block(marker) !== 'lodestone') {
      for (let x = -10; x <= 10; x++) for (let y = -1; y <= 6; y++) for (let z = -12; z <= 12; z++) {
        if (block([x, y, z]) !== 'air') throw new Error(`场地已有方块或未加载: ${coords([x, y, z])}`)
      }
      for (const line of [
        fill([-10, -1, -12], [10, -1, 12], 'bedrock'),
        fill([-10, 6, -12], [10, 6, 12], 'sea_lantern'),
        fill([-10, 0, -12], [-10, 5, 12], 'bedrock'),
        fill([10, 0, -12], [10, 5, 12], 'bedrock'),
        fill([-9, 0, -12], [9, 5, -12], 'bedrock'),
        fill([-9, 0, 12], [9, 5, 12], 'bedrock'),
      ]) await command(line)
      await until(() => block([0, -1, 0]) === 'bedrock' && block([0, 6, 0]) === 'sea_lantern' &&
        [[-10, 0, 0], [10, 0, 0], [0, 0, -12], [0, 0, 12]].every(point => block(point) === 'bedrock'), '外壳建成')
      await command(set(marker, 'lodestone'))
    }
    await until(() => block(marker) === 'lodestone', '场地标记')
    ownsRoom = true
  }

  async function stage(name, scene, directory, site) {
    if (site) await enterLand(site)
    await reset()
    if (!site) for (const placement of scene.layout || []) await command(fill(...placement))
    mkdirSync(directory, { recursive: true })
    const log = createWriteStream(join(directory, 'console.log'))
    const goal = scene.goalMob ? ['--goal-mob', scene.goalMob] : ['--goal-item', scene.goalItem || 'raw_iron']
    const child = spawn(python, ['-B', '-u', '-m', 'tests.lan.run_combat_case', '--state-dir', directory, '--run-id', name,
      '--mc-api-dir', api, '--lan-port', String(port), '--lan-auth', 'offline', '--lan-bot-name', actor,
      'run', '--duration', String(scene.duration || 10), ...goal],
    { cwd: root, windowsHide: true, env: { ...process.env, PYTHONIOENCODING: 'utf-8' } })
    const exited = once(child, 'close')
    // Attach before waiting for the join so an early process failure is retained.
    exited.catch(() => {})
    let connected = false
    let tail = ''
    let targetId
    let targetUuid
    let projectileSpawn
    let measuringMovement = false
    let lastMovement
    const targets = new Set()
    const native = { shieldBlocks: 0, shieldWear: 0, firstBlock: null, firstAttack: null, attackAfterBlock: false,
      targetDied: false, itemDrops: 0, incomingMobHits: 0, hitsDuringPause: 0, movementSamples: 0,
      longestMovementGapMs: 0, spawnedMobs: [] }
    const onStatus = packet => {
      if (targetId && packet.entityStatus === 29 && packet.entityId === player()?.id) {
        native.shieldBlocks++
        native.firstBlock ??= Date.now()
      }
    }
    const onEquipment = entity => {
      if (targetId && entity.username === actor && entity.equipment[1]?.name === shield) {
        const wear = entity.equipment[1].durabilityUsed || 0
        if (wear > native.shieldWear) native.firstBlock ??= Date.now()
        native.shieldWear = Math.max(native.shieldWear, wear)
      }
    }
    const onDamage = packet => {
      if (measuringMovement && packet.entityId === player()?.id && targets.has(packet.sourceCauseId - 1)) {
        native.incomingMobHits++
        if (lastMovement && Date.now() - lastMovement.at >= 250) native.hitsDuringPause++
      }
      if (targets.has(packet.entityId) && packet.sourceCauseId - 1 === player()?.id) {
        const time = Date.now()
        native.firstAttack ??= time
        if (native.firstBlock !== null && time >= native.firstBlock) native.attackAfterBlock = true
      }
    }
    const onMove = entity => {
      if (!measuringMovement || entity.id !== player()?.id) return
      const pos = entity.position.clone()
      if (lastMovement && Math.hypot(pos.x - lastMovement.pos.x, pos.z - lastMovement.pos.z) < 0.12) return
      const now = Date.now()
      if (lastMovement) {
        native.longestMovementGapMs = Math.max(native.longestMovementGapMs, now - lastMovement.at)
        native.movementSamples++
      }
      lastMovement = { pos, at: now }
    }
    const onDeath = entity => { if (entity.id === targetId) native.targetDied = true }
    const onSpawn = entity => {
      if (targetId && entity.name === 'item' && entity.position.distanceTo(localPos(near)) <= 16) native.itemDrops++
      if (projectileSpawn && entity.name === 'shulker_bullet' && entity.position.distanceTo(projectileSpawn) < 0.5) {
        native.projectile = entity.id
      }
    }
    const onGone = entity => {
      const bot = player()
      if (bot && entity.id === native.projectile) {
        native.projectileGoneDistance = entity.position.distanceTo(bot.position.offset(0, 0.9, 0))
      }
    }
    admin._client.on('entity_status', onStatus)
    admin._client.on('damage_event', onDamage)
    admin.on('entityEquip', onEquipment)
    admin.on('entityDead', onDeath)
    admin.on('entitySpawn', onSpawn)
    admin.on('entityGone', onGone)
    admin.on('entityMoved', onMove)
    child.stdout.on('data', chunk => {
      log.write(chunk)
      tail = (tail + chunk).slice(-3500)
      connected ||= tail.includes('FIXTURE_CONNECTED')
    })
    child.stderr.on('data', chunk => { log.write(chunk); tail = (tail + chunk).slice(-3500) })
    try {
      await until(() => (connected && admin.players[actor]) || child.exitCode !== null, '测试 Bot 登录', 12000)
      if (!connected || !admin.players[actor]) throw new Error(tail || '测试 Bot 提前退出')
      await command(`/gamemode spectator ${actor}`)
      await command(`/tp ${actor} ${coords(near)} 180 0`)
      await until(() => player()?.position.distanceTo(localPos(near)) < 0.35, '测试 Bot 到达场地')
      await command(`/clear ${actor}`)
      await command(`/effect clear ${actor}`)
      await command(`/spawnpoint ${actor} ${coords([0, 0, 0])}`)
      if (!scene.unarmed) await command(`/item replace entity ${actor} weapon.mainhand with minecraft:${tool}`)
      if (!scene.noShield) await command(`/item replace entity ${actor} weapon.offhand with minecraft:${shield}`)
      for (const [index, piece] of armor.entries()) {
        await command(`/item replace entity ${actor} armor.${armorSlots[index]} with minecraft:diamond_${piece}`)
      }
      await command(`/attribute ${actor} minecraft:max_health base set ${scene.health || 20}`)
      await command(`/effect give ${actor} minecraft:instant_health 1 4 true`)
      await command(`/effect give ${actor} minecraft:saturation 1 4 true`)

      for (const [index, entry] of [scene, ...(scene.extra || [])].entries()) {
        const spawn = spawnAt(entry, site, index)
        const existing = new Set(Object.keys(admin.entities).map(Number))
        const nbt = [`Tags:["${tag}"]`, 'PersistenceRequired:1b',
          ...(entry.mob === 'zombie' ? ['IsBaby:0b', 'CanPickUpLoot:0b'] : []),
          ...(entry.mob === 'skeleton' ? ['equipment:{mainhand:{id:"minecraft:bow",count:1}}'] : []),
          entry.nbt].filter(Boolean).join(',')
        await command(`/summon minecraft:${entry.mob} ${spawn.join(' ')} {${nbt}}`)
        const mob = await until(() => Object.values(admin.entities).find(entity => entity.name === entry.mob &&
          !existing.has(entity.id) && entity.position.distanceTo(new Vec3(...spawn)) < 1), `生成 ${entry.mob}`)
        targets.add(mob.id)
        native.spawnedMobs.push({ id: mob.id, position: spawn })
        if (targetId === undefined) {
          targetId = mob.id
          targetUuid = mob.uuid
        }
      }
      await command(`/gamemode survival ${actor}`)
      await until(() => {
        const bot = player()
        return bot && (scene.unarmed ? !bot.heldItem : bot.heldItem?.name === tool) &&
          (scene.noShield ? !bot.equipment[1] : bot.equipment[1]?.name === shield) &&
          armor.every(piece => bot.equipment.some(item => item?.name === `diamond_${piece}`))
      }, '核对测试装备')
      let conditions
      if (site) {
        const landed = await until(() => {
          const point = player()?.position
          if (!point || Math.abs(point.y - origin[1]) >= 0.08 || point.distanceTo(localPos(near)) >= 0.60) return null
          const floor = landFloor(point.floored())
          return floor ? { position: point.toArray(), floor } : null
        }, '确认测试 Bot 在天然陆地开局')
        if (admin.time.isDay !== false || admin.time.doDaylightCycle !== false || admin.time.timeOfDay !== 18000) {
          throw new Error('测试开局时未固定在午夜')
        }
        conditions = { ...landed, timeOfDay: admin.time.timeOfDay }
      }
      console.log(`${name} 开始，怪物实体 ${[...targets].join(',')}`)
      measuringMovement = true
      child.stdin.end('go\n')
      if (scene.projectile) {
        await pause(1200)
        await command(`/summon minecraft:fireball ${coords(scene.projectile)} {Tags:["${tag}"],` +
          `Owner:[I;${uuidInts(targetUuid).join(',')}],Motion:[0.0d,0.0d,0.18d],ExplosionPower:0}`)
      }
      if (scene.shulkerBullet) {
        await pause(1200)
        const bot = player()
        projectileSpawn = bot.position.offset(0, 1.1, -2.65)
        const target = uuidInts(bot.uuid).join(',')
        const owner = uuidInts(targetUuid).join(',')
        await command(`/summon minecraft:shulker_bullet ${projectileSpawn.toArray().join(' ')} ` +
          `{Tags:["${tag}"],Owner:[I;${owner}],Target:[I;${target}],Dir:"south",Steps:40,TZD:0.1d,Motion:[0.0d,0.0d,0.1d]}`)
      }
      const [code] = await exited
      if (code !== 0) throw new Error(tail || `测试进程退出码 ${code}`)
      if (site && (admin.time.isDay !== false || admin.time.timeOfDay !== 18000)) {
        throw new Error('测试期间世界时间发生变化')
      }
      const rows = readFileSync(join(directory, 'events.jsonl'), 'utf8').trim().split('\n').map(line => JSON.parse(line))
      return { case: name, pass: scene.check(rows, native) && !event(rows, '死亡'), expect: scene.expect, mob: targetId,
        tool: scene.unarmed ? null : tool, shield: scene.noShield ? null : shield, conditions, native,
        deaths: rows.filter(row => row.类型 === '死亡').length,
        outcome: rows.findLast(row => row.类型 === '结束')?.数据.原因, directory }
    } finally {
      admin._client.off('entity_status', onStatus)
      admin._client.off('damage_event', onDamage)
      admin.off('entityEquip', onEquipment)
      admin.off('entityDead', onDeath)
      admin.off('entitySpawn', onSpawn)
      admin.off('entityGone', onGone)
      admin.off('entityMoved', onMove)
      if (!child.stdin.destroyed && !child.stdin.writableEnded) child.stdin.end()
      await exited.catch(() => {})
      await new Promise(resolve => log.end(resolve))
      await until(() => !admin.players[actor], '测试 Bot 登出')
    }
  }

  admin.on('kicked', reason => console.error('测试管理员断开', JSON.stringify(reason)))
  admin.on('error', error => console.error(error.message))
  try {
    await until(() => admin.entity && admin.game.dimension, '测试管理员登录')
    if (admin.players[actor]) throw new Error('专用测试 Bot 已在线，请先结束正在运行的测试')
    original = { pos: admin.entity.position.toArray(), dimension: admin.game.dimension, mode: admin.game.gameMode }
    await command('/gamemode spectator @s')
    await until(() => admin.game.gameMode === 'spectator', '确认管理员权限')
    admin.creative.startFlying()
    admin.entity.velocity.set(0, 0, 0)
    if (nightLand) {
      await enterLand(landSites.open)
      landActive = true
      environment.terrain = 'natural'
      mkdirSync(output, { recursive: true })
      await freezeNight()
    } else {
      await command(`/execute in minecraft:overworld run tp @s ${coords([0.5, 8, 0.5])}`)
      await until(() => admin.entity.position.distanceTo(localPos([0.5, 8, 0.5])) < 1 &&
        block(marker) && block([10, 6, 12]), '加载场地')
      ensureQuietRoom()
      if (mode === '--reset' && block(marker) !== 'lodestone') throw new Error('未找到场地标记')
      await setup()
    }
    console.log(`${port} 参考起点 ${origin.join(', ')}${nightLand ? '，天然陆地，固定午夜' : ''}，钻石剑、副手盾和全套钻石护甲`)

    if (mode === 'run') {
      const results = []
      mkdirSync(output, { recursive: true })
      for (const [index, name] of selected.entries()) {
        const directory = join(output, `${index + 1}-${name}`)
        const scene = cases[name]
        const site = nightLand ? landSites[name] ?? landSites.open : null
        try {
          if (!nightLand) ensureQuietRoom()
          if (site && scene.mob === 'creeper') {
            originalMobGriefing = await mobGriefing()
            if (originalMobGriefing) await command('/gamerule minecraft:mob_griefing false')
            if (await mobGriefing()) throw new Error('未确认爆炸不会破坏天然地形')
          }
          results.push(await stage(name, scene, directory, site))
        } catch (error) {
          results.push({ case: name, pass: false, error: error.message, directory })
        } finally {
          if (originalMobGriefing !== undefined) {
            await reset()
            await restoreMobGriefing()
          }
        }
        console.log(JSON.stringify(results.at(-1)))
        writeFileSync(join(output, 'summary.json'), JSON.stringify(results, null, 2) + '\n')
      }
      if (results.some(result => !result.pass)) process.exitCode = 1
    }
  } finally {
    try {
      if (landActive) {
        await reset()
        environment.testEntitiesRemoved = true
      } else if (ownsRoom) {
        ensureQuietRoom()
        await reset()
      }
    } finally {
      try {
        try {
          await restoreMobGriefing()
        } finally {
          if (originalClock) await restoreClock()
        }
      } finally {
        if (landActive) writeFileSync(join(output, 'environment.json'), JSON.stringify(environment, null, 2) + '\n')
        try {
          if (original && admin.entity) {
            const dimension = original.dimension.replace(/^minecraft:/, '')
            await command(`/execute in minecraft:${dimension} run tp @s ${original.pos.join(' ')}`)
            admin.creative.stopFlying()
            if (original.mode !== 'spectator') await command(`/gamemode ${original.mode} @s`)
          }
        } finally {
          admin.quit()
        }
      }
    }
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1 })
