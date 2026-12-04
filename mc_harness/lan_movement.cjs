'use strict'

const configured = new WeakSet()
const corridorMoves = new WeakSet()
const limitedMoves = new WeakSet()
const waterBlocks = new Set(['water', 'bubble_column', 'seagrass', 'tall_seagrass', 'kelp', 'kelp_plant'])

function isWaterBlock (block) {
  if (!block) return false
  if (waterBlocks.has(block.name)) return true
  try { return !!block.getProperties?.()?.waterlogged } catch { return false }
}

function corridorContains ({ x, z }, { start: [sx, sz], width, min_y: minY }) {
  const center = value => Number(value) + (Number.isInteger(Number(value)) ? 0.5 : 0)
  const dx = center(x) - sx
  const dz = center(z) - sz
  const lengthSquared = dx * dx + dz * dz
  return (px, py, pz) => {
    const projection = lengthSquared ? ((px - sx) * dx + (pz - sz) * dz) / lengthSquared : 0
    const t = Math.min(1, Math.max(0, projection))
    return py >= minY && Math.hypot(px - sx - t * dx, pz - sz - t * dz) <= width
  }
}

async function withTravelLimits (bot, move, allowWater = false) {
  const movements = bot.pathfinder?.movements
  if (!movements || limitedMoves.has(bot)) return move()
  const water = bot.registry?.blocksByName?.water?.id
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
    liquidCost: allowWater ? saved.liquidCost : 100,
    blocksToAvoid: allowWater || water === undefined ? saved.blocksToAvoid : new Set([...(saved.blocksToAvoid || []), water]),
  })
  limitedMoves.add(bot)
  try {
    return await move()
  } finally {
    limitedMoves.delete(bot)
    Object.assign(movements, saved)
  }
}

async function withFullPath (bot, contains, move) {
  const movements = bot.pathfinder.movements
  const getNeighbors = movements?.getNeighbors
  const ownNeighbors = contains && Object.hasOwn(movements, 'getNeighbors')
  const constrainedNeighbors = contains && function (node) {
    return getNeighbors.call(this, node).filter(next => contains(next.x + 0.5, next.y, next.z + 0.5))
  }
  if (constrainedNeighbors) {
    movements.getNeighbors = constrainedNeighbors
    corridorMoves.add(bot)
  }

  // Pathfinder consumes this same result after emitting path_update.
  const check = result => {
    if (!Array.isArray(result?.path)) return
    if (result.status === 'partial') result.path.length = 0
    if (result.status === 'success' && contains && result.path.some(node => !contains(node.x, node.y, node.z))) {
      result.path.length = 0
      result.status = 'noPath'
    }
  }
  bot.prependListener('path_update', check)
  try {
    return await move()
  } finally {
    bot.removeListener('path_update', check)
    if (constrainedNeighbors) {
      corridorMoves.delete(bot)
      if (movements.getNeighbors === constrainedNeighbors) {
        if (ownNeighbors) movements.getNeighbors = getNeighbors
        else delete movements.getNeighbors
      }
    }
  }
}

function installMovementApi ({ api, fail }) {
  if (configured.has(api)) return
  configured.add(api)
  const readStatus = api.status
  const moveTo = api.move_to

  api.status = async function (session, ...args) {
    const status = await readStatus.call(this, session, ...args)
    const bot = session.bot
    const entity = bot?.entity
    if (status.ready !== true || !entity?.position) return status
    const feet = bot.blockAt(entity.position)
    const head = bot.blockAt(entity.position.offset(0, entity.eyeHeight || 1.62, 0))
    status.submerged = isWaterBlock(head)
    status.in_water = !!entity.isInWater || isWaterBlock(feet) || status.submerged
    status.move_to_require_full_path = typeof bot.pathfinder?.goto === 'function'
    status.move_to_path_corridor = status.move_to_require_full_path &&
      typeof bot.pathfinder.movements?.getNeighbors === 'function'
    status.move_to_allow_water = status.move_to_require_full_path && !!bot.pathfinder.movements
    return status
  }

  api.move_to = async function (session, args = {}) {
    const { require_full_path: full = false, allow_water: allowWater = false, path_corridor: corridor, ...move } = args
    if (typeof full !== 'boolean') fail('bad_args', 'require_full_path must be a boolean')
    if (typeof allowWater !== 'boolean' || (allowWater && !full)) {
      fail('bad_args', 'allow_water must be a boolean and requires require_full_path')
    }
    if (corridor !== undefined) {
      if (!full || move.entity_id !== undefined || move.y == null || move.range == null || Number(move.range) !== 0 ||
          !Array.isArray(corridor?.start) || corridor.start.length !== 2 || !corridor.start.every(Number.isFinite) ||
          !Number.isFinite(corridor.width) || corridor.width < 0 || !Number.isInteger(corridor.min_y)) {
        fail('bad_args', 'path_corridor requires an exact coordinate target, require_full_path, start [x,z], width and min_y')
      }
    }
    if (!full) return moveTo.call(this, session, move)
    if (move.allow_partial === true) fail('bad_args', 'require_full_path and allow_partial cannot both be true')
    const bot = session.bot
    if (bot?.vehicle) fail('bad_args', 'require_full_path requires pathfinder movement')
    if (typeof bot?.pathfinder?.goto !== 'function' ||
        (corridor && typeof bot.pathfinder.movements?.getNeighbors !== 'function')) {
      fail('not_ready', 'Pathfinder movements are unavailable')
    }
    const contains = corridor && corridorContains(move, corridor)
    const run = () => moveTo.call(this, session, move)
    return withFullPath(bot, contains, contains ? run : () => withTravelLimits(bot, run, allowWater))
  }
}

module.exports = { installMovementApi, usesWaterCorridor: bot => corridorMoves.has(bot), withTravelLimits }
