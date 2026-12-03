'use strict'

const path = require('node:path')
const { installMovementApi, usesWaterCorridor } = require('./lan_movement.cjs')
const BOW_MOBS = new Set(['skeleton', 'stray', 'bogged', 'parched'])

function limitLongMoves (bot, session) {
  const pathfinder = bot.pathfinder
  const goto = pathfinder?.goto
  if (!goto || goto.dryLongMove) return
  const walk = async function (goal, ...args) {
    const origin = bot.entity?.position.floored()
    const movements = pathfinder.movements
    if (session.busy?.name !== 'move_to' || !movements || !origin || usesWaterCorridor(bot) ||
        !(Math.hypot(goal.x - origin.x, goal.z - origin.z) > 24)) {
      return goto.call(this, goal, ...args)
    }
    const water = bot.registry.blocksByName.water?.id
    const saved = {
      allowParkour: movements.allowParkour,
      allowSprinting: movements.allowSprinting,
      maxDropDown: movements.maxDropDown,
      infiniteLiquidDropdownDistance: movements.infiniteLiquidDropdownDistance,
      liquidCost: movements.liquidCost,
      blocksToAvoid: movements.blocksToAvoid,
    }
    Object.assign(movements, {
      allowParkour: false,
      allowSprinting: false,
      maxDropDown: 1,
      infiniteLiquidDropdownDistance: false,
      liquidCost: 100,
      blocksToAvoid: new Set(water === undefined ? saved.blocksToAvoid : [...saved.blocksToAvoid, water]),
    })
    try {
      return await goto.call(this, goal, ...args)
    } finally {
      Object.assign(movements, saved)
    }
  }
  walk.dryLongMove = true
  pathfinder.goto = walk
}

exports.create = (session, options) => {
  installMovementApi(require(path.join(options.apiDir, 'src', 'session.js')))
  const direct = require(path.join(options.apiDir, 'src', 'readiness', 'direct.js')).create(session)
  return {
    ...direct,
    attach (bot) {
      direct.attach(bot)
      bot.on('spawn', () => limitLongMoves(bot, session))
      const tracked = new Set()
      const drawing = new Set()
      const charging = new Set()
      const fireballs = new Map()
      const ghastImpacts = new Map()
      const botHits = new Map()
      bot.once('spawn', () => {
        const blockAtCursor = bot.blockAtCursor
        if (typeof blockAtCursor !== 'function') return
        bot.blockAtCursor = function (range, ...args) {
          const block = blockAtCursor.call(this, range, ...args)
          if (session.bot !== bot || session.busy?.name !== 'control' || range !== 3) return block
          // Large fireballs can travel several blocks between position packets.
          // Use the current estimate just for the API's synchronous crosshair ray.
          for (const [id, flight] of fireballs) {
            const entity = bot.entities[id]
            if (!entity?.isValid || flight.gone || flight.reflected || !flight.ray || Date.now() - flight.ray > 115) continue
            const previous = entity.position
            const predicted = flight.point
            entity.position = predicted
            queueMicrotask(() => { if (entity.position === predicted) entity.position = previous })
          }
          return block
        }
      })
      const updateBow = entity => {
        if (!BOW_MOBS.has(entity.name) || !direct.isReady() || session.bot !== bot || !bot.entity) return
        const key = bot.registry.entitiesByName[entity.name].metadataKeys.indexOf('living_entity_flags')
        const flags = entity.metadata[key] || 0
        const item = flags & 2 ? entity.equipment[1] : entity.heldItem
        const active = item?.name === 'bow' && (flags & 1) !== 0 && entity.position.distanceTo(bot.entity.position) <= 16
        if (active === drawing.has(entity.id)) return
        if (active) drawing.add(entity.id)
        else drawing.delete(entity.id)
        session.pushEvent('bow_draw', { id: entity.id, drawing: active })
      }
      bot.on('entityUpdate', updateBow)
      bot.on('entityEquip', updateBow)
      bot.on('entityUpdate', entity => {
        if (entity.name !== 'blaze' || !direct.isReady() || session.bot !== bot || !bot.entity) return
        const key = bot.registry.entitiesByName.blaze.metadataKeys.indexOf('flags')
        const active = (entity.metadata[key] & 1) !== 0 && entity.position.distanceTo(bot.entity.position) <= 16
        if (active === charging.has(entity.id)) return
        if (active) charging.add(entity.id)
        else charging.delete(entity.id)
        session.pushEvent('blaze_charge', { id: entity.id, charging: active })
      })
      bot._client.on('spawn_entity', packet => {
        const name = bot.registry?.entities[packet.type]?.name
        if (!['arrow', 'spectral_arrow', 'small_fireball', 'fireball'].includes(name)) return
        const start = bot.entity?.position
        const { entityId, x, y, z, velocity } = packet
        if (!direct.isReady() || session.bot !== bot || !start) return
        const owner = bot.entities[packet.objectData]
        if (name === 'fireball') {
          if (owner?.name !== 'ghast' || Math.hypot(x - start.x, y - start.y, z - start.z) > 28) return
          const point = start.offset(x - start.x, y - start.y, z - start.z)
          const raw = velocity && start.offset(velocity.x, velocity.y, velocity.z).minus(start)
          const motion = raw?.norm() > 0.02 ? raw : start.offset(0, 0.9, 0).minus(point).unit().scaled(0.1)
          fireballs.set(entityId, {
            shooter: owner.id, point, motion, heading: motion.unit(), at: Date.now(), tick: 0
          })
          return
        }
        if (Math.hypot(x - start.x, y - start.y, z - start.z) > 16) return
        if (name === 'small_fireball') {
          if (owner?.name === 'blaze') session.pushEvent('blaze_fireball', { id: owner.id })
          return
        }
        if (!velocity) return
        // Java 1.21.11's lpVec3 is already in blocks per tick.
        const motion = [velocity.x, velocity.y, velocity.z].map(component => component * 20)
        if (Math.hypot(motion[0], motion[2]) < 4) return
        const shooter = BOW_MOBS.has(owner?.name) ? owner.id : undefined
        tracked.add(entityId)
        session.pushEvent('arrow_flight', { id: entityId, pos: [x, y, z], velocity: motion, shooter })
      })
      const observeReflection = (id, velocity) => {
        const flight = fireballs.get(id)
        if (flight && velocity && velocity.x * flight.heading.x + velocity.y * flight.heading.y +
            velocity.z * flight.heading.z < -0.15) flight.reflected = true
      }
      bot._client.on('entity_velocity', packet => observeReflection(packet.entityId, packet.velocity))
      bot._client.on('sync_entity_position', packet => {
        observeReflection(packet.entityId, { x: packet.dx, y: packet.dy, z: packet.dz })
      })
      bot._client.on('damage_event', packet => {
        if (session.bot !== bot) return
        if (packet.sourceCauseId - 1 !== bot.entity?.id) {
          botHits.delete(packet.entityId)
          return
        }
        const id = packet.sourceDirectId - 1
        if (id === bot.entity.id) botHits.set(packet.entityId, Date.now())
        if (fireballs.get(id)?.shooter === packet.entityId) {
          ghastImpacts.set(packet.entityId, { id, at: Date.now() })
        }
      })
      bot.on('entityDead', entity => {
        if (session.bot !== bot || !direct.isReady()) return
        if (Date.now() - botHits.get(entity.id) < 700) {
          session.pushEvent('target_defeated', { id: entity.id, pos: entity.position.toArray() })
        }
        botHits.delete(entity.id)
        if (entity.name !== 'ghast') return
        const impact = ghastImpacts.get(entity.id)
        if (impact && Date.now() - impact.at < 700) {
          session.pushEvent('ghast_reflection_kill', { id: entity.id, projectile: impact.id, pos: entity.position.toArray() })
        }
        ghastImpacts.delete(entity.id)
      })
      bot.on('physicsTick', () => {
        if (!fireballs.size || session.bot !== bot || !direct.isReady() || !bot.entity) return
        const eye = bot.entity.position.offset(0, bot.entity.eyeHeight || 1.62, 0)
        for (const [id, flight] of fireballs) {
          const age = Date.now() - flight.at
          if (age > 7000) {
            fireballs.delete(id)
            continue
          }
          const entity = bot.entities[id]
          const ghast = bot.entities[flight.shooter]
          if (flight.reflected || flight.gone || !entity?.isValid || !ghast?.isValid || age > 2800) continue
          const tick = Math.floor(age / 50 + 0.4)
          for (; flight.tick < tick; flight.tick++) {
            flight.motion = flight.motion.plus(flight.heading.scaled(0.1)).scaled(0.95)
            flight.point = flight.point.plus(flight.motion)
          }
          const toBot = eye.minus(flight.point)
          const distance = toBot.norm()
          if (distance > 7 || toBot.dot(flight.heading) < -0.25) continue
          const towardGhast = ghast.position.offset(0, (ghast.height || 4) / 2, 0).minus(eye)
          const dir = towardGhast.unit()
          const center = flight.point.offset(0, (entity.height || 1) / 2, 0).minus(eye)
          const projection = center.dot(dir)
          const aligned = projection > 0 && center.minus(dir.scaled(projection)).norm() < 0.48
          const onRay = distance < 3.35 && center.norm() < 3.35
          const aim = aligned ? towardGhast : center
          flight.ray = onRay ? Date.now() : null
          session.pushEvent('ghast_flight', {
            id, shooter: flight.shooter, pos: flight.point.toArray(), direction: flight.heading.toArray(),
            distance, aligned, aim: onRay
              ? [Math.atan2(-aim.x, -aim.z), Math.atan2(aim.y, Math.hypot(aim.x, aim.z))] : null
          })
        }
      })
      bot.on('entityGone', entity => {
        if (session.bot !== bot) return
        if (tracked.delete(entity.id)) session.pushEvent('arrow_gone', { id: entity.id })
        if (fireballs.has(entity.id)) {
          fireballs.get(entity.id).gone = true
          session.pushEvent('ghast_flight_gone', { id: entity.id })
        }
        drawing.delete(entity.id)
        botHits.delete(entity.id)
        if (BOW_MOBS.has(entity.name)) session.pushEvent('bow_gone', { id: entity.id })
        if (entity.name === 'ghast') ghastImpacts.delete(entity.id)
        if (entity.name === 'blaze') {
          charging.delete(entity.id)
          session.pushEvent('blaze_gone', { id: entity.id })
        }
      })
      bot.on('respawn', () => {
        tracked.clear()
        drawing.clear()
        charging.clear()
        fireballs.clear()
        ghastImpacts.clear()
        botHits.clear()
      })
    }
  }
}
