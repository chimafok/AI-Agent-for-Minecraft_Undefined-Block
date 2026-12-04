'use strict'

const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const test = require('node:test')
const { installMovementApi, usesWaterCorridor, withTravelLimits } = require('../../mc_harness/lan_movement.cjs')

function fixture (performMove = async (session, params) => params) {
  const bot = new EventEmitter()
  const neighbors = [{ x: 3, y: 63, z: 0 }, { x: 3, y: 62, z: 0 }, { x: 3, y: 63, z: 2 }]
  const prototype = { getNeighbors: () => neighbors }
  const movements = Object.create(prototype)
  bot.pathfinder = { movements, goto () {} }
  bot.entity = { eyeHeight: 0.4, isInWater: true, position: { y: 63, offset: (_x, dy) => ({ y: 63 + dy }) } }
  bot.blockAt = point => ({ name: point.y === 63.4 ? 'water' : 'air' })
  const api = { status: async session => ({ ready: session.ready ?? true }), move_to: performMove }
  const fail = (code, message) => { throw Object.assign(new Error(message), { code }) }
  installMovementApi({ api, fail })
  return { api, bot, movements, neighbors, prototype }
}

test('LAN status advertises path capabilities and uses the current eye height', async () => {
  const { api, bot } = fixture()
  const status = await api.status({ bot })
  assert.equal(status.move_to_require_full_path, true)
  assert.equal(status.move_to_path_corridor, true)
  assert.equal(status.move_to_allow_water, true)
  assert.equal(status.submerged, true)
  assert.equal(status.in_water, true)
  bot.entity.eyeHeight = 1.62
  const swimming = await api.status({ bot })
  assert.equal(swimming.submerged, false)
  assert.equal(swimming.in_water, true)
  assert.deepEqual(await api.status({ bot, ready: false }), { ready: false })
})

test('full-path move filters neighbors and never exposes partial or out-of-corridor paths', async () => {
  const coords = { x: 32.5, y: 63, z: 0.5, range: 0 }
  const { api, bot, movements, neighbors, prototype } = fixture(async ({ bot }, params) => {
    assert.deepEqual(params, coords)
    assert.equal(usesWaterCorridor(bot), true)
    assert.deepEqual(movements.getNeighbors(null), [neighbors[0]])
    for (const status of ['partial', 'success']) {
      const result = { status, path: [{ x: 3.5, y: 63, z: 2.5 }] }
      bot.emit('path_update', result)
      assert.deepEqual(result, { status: status === 'partial' ? 'partial' : 'noPath', path: [] })
    }
    const complete = { status: 'success', path: [{ x: 3.5, y: 63, z: 0.5 }] }
    bot.emit('path_update', complete)
    assert.equal(complete.path.length, 1)
    return complete
  })
  const result = await api.move_to({ bot }, {
    ...coords, require_full_path: true, path_corridor: { start: [0.5, 0.5], width: 0.8, min_y: 63 }
  })
  assert.equal(result.status, 'success')
  assert.equal(usesWaterCorridor(bot), false)
  assert.equal(movements.getNeighbors, prototype.getNeighbors)
  assert.equal(Object.hasOwn(movements, 'getNeighbors'), false)
  assert.equal(bot.listenerCount('path_update'), 0)
})

test('invalid options and interrupted actions leave ordinary LAN moves untouched', async () => {
  const options = { x: 32, y: 63, z: 0, range: 0, require_full_path: true,
    path_corridor: { start: [0.5, 0.5], width: 0.8, min_y: 63 } }
  const { api, bot, movements, prototype } = fixture(async ({ bot }, params) => {
    if (usesWaterCorridor(bot)) throw Object.assign(new Error('stopped'), { code: 'interrupted' })
    return params
  })
  await assert.rejects(api.move_to({ bot }, { ...options, allow_partial: true }), { code: 'bad_args' })
  await assert.rejects(api.move_to({ bot }, { ...options, require_full_path: false }), { code: 'bad_args' })
  await assert.rejects(api.move_to({ bot }, options), { code: 'interrupted' })
  const ordinary = { x: 10, z: 5, allow_partial: true }
  assert.deepEqual(await api.move_to({ bot }, ordinary), ordinary)
  assert.equal(usesWaterCorridor(bot), false)
  assert.equal(movements.getNeighbors, prototype.getNeighbors)
  assert.equal(bot.listenerCount('path_update'), 0)
})

test('a complete dry move applies dry limits at short distances and restores settings', async () => {
  const coords = { x: 3.5, y: 63, z: 0.5, range: 0 }
  const { api, bot, movements } = fixture(async ({ bot }, params) => {
    assert.deepEqual(params, coords)
    assert.equal(usesWaterCorridor(bot), false)
    assert.equal(movements.allowParkour, false)
    assert.equal(movements.allowSprinting, false)
    assert.equal(movements.maxDropDown, 1)
    assert.equal(movements.infiniteLiquidDropdownDistance, false)
    assert.deepEqual(movements.blocksToAvoid, new Set([1, 2]))
    throw Object.assign(new Error('stopped'), { code: 'interrupted' })
  })
  const saved = { allowParkour: true, allowSprinting: true, maxDropDown: 4,
    infiniteLiquidDropdownDistance: true, liquidCost: 1, blocksToAvoid: new Set([1]) }
  Object.assign(movements, saved)
  bot.registry = { blocksByName: { water: { id: 2 } } }
  await assert.rejects(api.move_to({ bot }, { ...coords, require_full_path: true }), { code: 'interrupted' })
  for (const [key, value] of Object.entries(saved)) assert.equal(movements[key], value)
  assert.equal(bot.listenerCount('path_update'), 0)
})

test('a complete ordinary move can use water through the long-distance guard', async () => {
  const coords = { x: 43.5, y: 63, z: 0.5, range: 0 }
  const { api, bot, movements } = fixture(async ({ bot }, params) => {
    assert.deepEqual(params, coords)
    return withTravelLimits(bot, async () => {
      assert.equal(usesWaterCorridor(bot), false)
      assert.equal(movements.blocksToAvoid.has(2), false)
      assert.equal(movements.liquidCost, 1)
      assert.equal(movements.maxDropDown, 1)
      assert.equal(movements.allowParkour, false)
      const result = { status: 'success', path: [{ x: 3.5, y: 62, z: 0.5 }] }
      bot.emit('path_update', result)
      assert.equal(result.path.length, 1)
      return result
    })
  })
  const saved = { allowParkour: true, maxDropDown: 4, liquidCost: 1, blocksToAvoid: new Set([1]) }
  Object.assign(movements, saved)
  bot.registry = { blocksByName: { water: { id: 2 } } }
  await assert.rejects(api.move_to({ bot }, { ...coords, allow_water: true }), { code: 'bad_args' })
  const result = await api.move_to({ bot }, { ...coords, require_full_path: true, allow_water: true })
  assert.equal(result.status, 'success')
  for (const [key, value] of Object.entries(saved)) assert.equal(movements[key], value)
  assert.equal(bot.listenerCount('path_update'), 0)
})
