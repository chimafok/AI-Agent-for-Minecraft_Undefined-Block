const { spawn } = require('node:child_process')
const { once } = require('node:events')
const { createWriteStream, mkdirSync, readFileSync, writeFileSync } = require('node:fs')
const { join, resolve } = require('node:path')
const { setTimeout: pause } = require('node:timers/promises')

const root = resolve(__dirname, '../..')
const api = resolve(process.env.MC_API_DIR || join(root, '../mc-agent-api'))
const port = Number(process.env.MC_FIXTURE_PORT || 6859)
const operator = process.env.MC_FIXTURE_OP || 'Route1201A6859'
const actor = process.env.MC_FIXTURE_BOT || 'MobFixture6859'
const python = join(root, '.venv', 'Scripts', 'python.exe')
const origin = [1632, 230, 1600]
const tag = 'mc_harness_combat_fixture'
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
const cover = fill([1, 0, -2], [5, 2, -2], 'bedrock')
const trap = [
  fill([-1, 0, -4], [1, 2, 1], 'bedrock'),
  fill([0, 0, -3], [0, 1, 0], 'air'),
]
const mine = [
  fill([-7, 0, -2], [6, 3, 2], 'bedrock'),
  fill([-6, 0, 0], [0, 1, 0], 'air'),
  fill([2, 0, 0], [5, 1, 0], 'air'),
  fill([0, 0, 1], [0, 1, 1], 'oak_log'),
]

const event = (rows, name, check = () => true) => rows.some(row => row.类型 === name && check(row.数据))
const action = (rows, check) => rows.some(row => row.类型 === '动作' && check(row.意图.action, row.结果))
const retreated = rows => event(rows, '撤离进度', data => data.位移 >= 0.25 && data.威胁距离变化 >= 0.1)
const gatheredLog = rows => action(rows, (act, result) => act.name === 'dig' && act.block === 'oak_log' && result?.状态 === '已确认')
const seenCreeper = rows => event(rows, '生存接管', data => data.敌情.some(entity => entity.名称 === 'creeper'))
const blockedWithShield = (rows, native) => event(rows, '举盾回执') && (native.shieldBlocks > 0 || native.shieldWear > 0)
const won = rows => event(rows, '指定击杀结果', data => data.结果 === '目标完成' && data.掉落?.物品 === 'rotten_flesh')
const swung = rows => event(rows, '指定攻击回执', data => data.挥击?.length > 0)
const firstFight = rows => rows.find(row => row.类型 === '接战')?.数据
const retreatAt = (rows, check) => event(rows, '生存接管', check)
const closeZombie = { mob: 'zombie', pos: [0.5, 0, -2.4] }
const secondZombie = { mob: 'zombie', pos: [-2.2, 0, 0.5] }
const distantZombie = { mob: 'zombie', pos: [0.5, 0, -7.5], nbt: 'NoAI:1b' }

const cases = {
  'zombie-unarmed': { ...closeZombie, unarmed: true, check: rows => retreated(rows) && !swung(rows), expect: '无武器时撤离' },
  'zombie-health-11': { ...closeZombie, health: 11,
    check: rows => retreatAt(rows, data => data.血量 === 11) && !swung(rows), expect: '11 点血时撤离' },
  'zombie-health-12': { ...closeZombie, health: 12, nbt: 'NoAI:1b',
    check: rows => firstFight(rows)?.血量 === 12 && swung(rows), expect: '12 点血时接战' },
  'zombie-without-shield': { ...closeZombie, noShield: true,
    check: rows => swung(rows) && !event(rows, '举盾回执'), expect: '无盾时持剑接战' },
  'two-with-distant-zombie': { ...closeZombie, extra: [secondZombie, distantZombie],
    check: rows => firstFight(rows)?.计入敌怪.length === 2 && swung(rows), expect: '8 格外的第三只僵尸不计入' },
  'two-with-distant-archer': { ...closeZombie, nbt: 'NoAI:1b', extra: [
    { ...secondZombie, nbt: 'NoAI:1b' }, { ...distantZombie, mob: 'skeleton', pos: [0.5, 0, -8.5] }],
    check: rows => {
      if (event(rows, '接战', data => data.计入敌怪?.length >= 3)) return false
      let threeThreats = false
      return rows.some(row => {
        if (row.类型 === '生存接管') threeThreats = row.数据.计入敌怪?.length === 3
        if (row.类型 === '接战') threeThreats = false
        if (!threeThreats || row.类型 !== '动作') return false
        const act = row.意图.action
        return act.name === 'control' && act.emergency && act.args.forward && row.结果?.状态 !== '派发前取消'
      })
    },
    expect: '8 格外有射线的骷髅计入第三只并触发撤退' },
  'two-with-isolated-zombie': { ...secondZombie, layout: mine, extra: [
    { ...secondZombie, pos: [-1.3, 0, 0.5] }, { ...distantZombie, pos: [3.75, 0, 0.5] }],
    check: rows => firstFight(rows)?.计入敌怪.length === 2 && swung(rows), expect: '隔绝的第三只僵尸不计入' },
  'creeper-escape': { mob: 'creeper', pos: [0.5, 0, -3.5], check: rows => seenCreeper(rows) && retreated(rows),
    expect: '从苦力怕身边撤离' },
  'creeper-shield': { mob: 'creeper', pos: [0.5, 0, -2], layout: trap,
    check: (rows, native) => seenCreeper(rows) && blockedWithShield(rows, native), expect: '无退路时举盾挡苦力怕爆炸' },
  'skeleton-escape': { mob: 'skeleton', pos: [0.5, 0, -7.5], layout: [cover], unarmed: true,
    check: rows => (event(rows, '躲避来箭', data => data.移动确认) || event(rows, '撤离进度'))
      && !action(rows, act => act.summary.includes('掩体')), expect: '无武器时横移或撤离，选路不依赖墙后掩体' },
  'skeleton-shield': { mob: 'skeleton', pos: [0.5, 0, -5], goalMob: 'skeleton', duration: 16, layout: [cover],
    check: (rows, native) => blockedWithShield(rows, native) && native.attackAfterBlock,
    expect: '先实际格挡骷髅射击，随后由 Bot 挥击目标' },
  'mining-isolated': { mob: 'zombie', pos: [3.75, 0, 0.5], layout: mine, goalItem: 'oak_log',
    check: gatheredLog, expect: '确认隔墙时继续采集矿道旁的原木' },
  'mining-open': { mob: 'zombie', pos: [3.75, 0, 0.5], layout: [...mine, fill([1, 0, 0], [1, 1, 0], 'air')], unarmed: true,
    goalItem: 'oak_log', check: rows => {
      const retreat = rows.findIndex(row => row.类型 === '生存接管' && row.数据.敌情.some(entity => entity.名称 === 'zombie'))
      return retreat >= 0 && !gatheredLog(rows.slice(0, retreat)) && retreated(rows)
    }, expect: '同一矿道打开连通口后，先撤离再工作' },
  'zombie-target': { mob: 'zombie', pos: [0.5, 0, -2.25], goalMob: 'zombie', duration: 16,
    nbt: 'equipment:{mainhand:{id:"minecraft:rotten_flesh",count:1}},drop_chances:{mainhand:1.0f}',
    check: won, expect: '指定击杀僵尸，取得对应死亡和新掉落证据' },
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
  const mode = ['--setup', '--reset'].includes(args[0]) ? args.shift() : 'run'
  const selected = args.length ? args : Object.keys(cases)
  if (selected.some(name => !Object.hasOwn(cases, name)) || !Number.isInteger(port) || port < 1 || port > 65535 ||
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
  const region = `x=${origin[0]-10},y=${origin[1]-1},z=${origin[2]-12},dx=20,dy=7,dz=24`
  const stamp = new Date().toISOString().replace(/[:.]/g, '-')
  const output = join(root, '.harness', 'lan-combat-fixture', stamp)
  let original
  let ownsRoom = false

  const ensureQuietRoom = () => {
    const others = Object.values(admin.players).filter(entry => {
      if (entry.username === operator || entry.gamemode === 3 || !entry.entity) return false
      const [x, y, z] = entry.entity.position.toArray().map((value, axis) => value - origin[axis])
      return Math.abs(x) < 11 && y >= -1 && y < 7 && Math.abs(z) < 13
    })
    if (others.length) throw new Error(`场地内有其他玩家: ${others.map(entry => entry.username).join(', ')}`)
  }

  async function reset() {
    await command(`/kill @e[type=!minecraft:player,${region}]`)
    await command(fill([-9, 0, -11], [9, 5, 11], 'air'))
    await until(() => block([0, 0, 0]) === 'air' && block([0, 4, 0]) === 'air', '场地复位')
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

  async function stage(name, scene, directory) {
    await reset()
    for (const line of scene.layout || []) await command(line)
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
    const targets = new Set()
    const native = { shieldBlocks: 0, shieldWear: 0, firstBlock: null, firstAttack: null, attackAfterBlock: false, targetDied: false }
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
      if (targets.has(packet.entityId) && packet.sourceCauseId - 1 === player()?.id) {
        const time = Date.now()
        native.firstAttack ??= time
        if (native.firstBlock !== null && time >= native.firstBlock) native.attackAfterBlock = true
      }
    }
    const onDeath = entity => { if (entity.id === targetId) native.targetDied = true }
    admin._client.on('entity_status', onStatus)
    admin._client.on('damage_event', onDamage)
    admin.on('entityEquip', onEquipment)
    admin.on('entityDead', onDeath)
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

      for (const entry of [scene, ...(scene.extra || [])]) {
        const nbt = [`Tags:["${tag}"]`, 'PersistenceRequired:1b',
          ...(entry.mob === 'zombie' ? ['IsBaby:0b', 'CanPickUpLoot:0b'] : []),
          ...(entry.mob === 'skeleton' ? ['equipment:{mainhand:{id:"minecraft:bow",count:1}}'] : []),
          entry.nbt].filter(Boolean).join(',')
        await command(`/summon minecraft:${entry.mob} ${coords(entry.pos)} {${nbt}}`)
        const mob = await until(() => Object.values(admin.entities).find(entity => entity.name === entry.mob &&
          !targets.has(entity.id) && entity.position.distanceTo(localPos(entry.pos)) < 2), `生成 ${entry.mob}`)
        targets.add(mob.id)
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
      console.log(`${name} 开始，怪物实体 ${[...targets].join(',')}`)
      child.stdin.end('go\n')
      if (scene.projectile) {
        await pause(1200)
        await command(`/summon minecraft:fireball ${coords(scene.projectile)} {Tags:["${tag}"],` +
          `Owner:[I;${uuidInts(targetUuid).join(',')}],Motion:[0.0d,0.0d,0.18d],ExplosionPower:0}`)
      }
      const [code] = await exited
      if (code !== 0) throw new Error(tail || `测试进程退出码 ${code}`)
      const rows = readFileSync(join(directory, 'events.jsonl'), 'utf8').trim().split('\n').map(line => JSON.parse(line))
      return { case: name, pass: scene.check(rows, native) && !event(rows, '死亡'), expect: scene.expect, mob: targetId,
        tool: scene.unarmed ? null : tool, shield: scene.noShield ? null : shield, native,
        deaths: rows.filter(row => row.类型 === '死亡').length,
        outcome: rows.findLast(row => row.类型 === '结束')?.数据.原因, directory }
    } finally {
      admin._client.off('entity_status', onStatus)
      admin._client.off('damage_event', onDamage)
      admin.off('entityEquip', onEquipment)
      admin.off('entityDead', onDeath)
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
    await command(`/execute in minecraft:overworld run tp @s ${coords([0.5, 8, 0.5])}`)
    await until(() => admin.entity.position.distanceTo(localPos([0.5, 8, 0.5])) < 1 &&
      block(marker) && block([10, 6, 12]), '加载场地')
    ensureQuietRoom()
    if (mode === '--reset' && block(marker) !== 'lodestone') throw new Error('未找到场地标记')
    await setup()
    console.log(`${port} 场地中心 ${origin.join(', ')}，钻石剑、副手盾和全套钻石护甲`)

    if (mode === 'run') {
      const results = []
      mkdirSync(output, { recursive: true })
      for (const [index, name] of selected.entries()) {
        ensureQuietRoom()
        const directory = join(output, `${index + 1}-${name}`)
        try {
          results.push(await stage(name, cases[name], directory))
        } catch (error) {
          results.push({ case: name, pass: false, error: error.message, directory })
        }
        console.log(JSON.stringify(results.at(-1)))
        writeFileSync(join(output, 'summary.json'), JSON.stringify(results, null, 2) + '\n')
      }
      if (results.some(result => !result.pass)) process.exitCode = 1
    }
  } finally {
    try {
      if (ownsRoom) {
        ensureQuietRoom()
        await reset()
      }
    } finally {
      if (original && admin.entity) {
        const dimension = original.dimension.replace(/^minecraft:/, '')
        await command(`/execute in minecraft:${dimension} run tp @s ${original.pos.join(' ')}`)
        admin.creative.stopFlying()
        if (original.mode !== 'spectator') await command(`/gamemode ${original.mode} @s`)
      }
      admin.quit()
    }
  }
}

main().catch(error => { console.error(error.message); process.exitCode = 1 })
