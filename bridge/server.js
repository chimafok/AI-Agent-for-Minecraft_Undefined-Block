/**
 * Local HTTP bridge: speaks the mc-api protocol and drives a mineflayer bot.
 *
 * Why this exists
 * ---------------
 * The harness talks HTTP only.  A single-player world speaks the Minecraft
 * protocol only.  This process sits in between: open the world to LAN in the
 * game, start this server, point MC_AGENT_API_URL at it.
 *
 *   Minecraft (open to LAN)  <- mineflayer <- this bridge <- harness HTTP
 *
 * Endpoint shape matches mc-api:
 *   success  -> {"ok": true, "result": {...}}
 *   failure  -> {"ok": false, "error": {"code": "...", "message": "..."}}
 *   login    -> {"ok": true, "token": "..."} on the top level
 *
 * Environment:
 *   MC_HOST       default 127.0.0.1
 *   MC_PORT       default 25565 (the port Minecraft prints when opening to LAN)
 *   MC_USERNAME   default Test_Bot
 *   MC_VERSION    optional, let mineflayer guess when unset
 *   BRIDGE_PORT   default 8765
 */
"use strict";

const http = require("http");
const mineflayer = require("mineflayer");
const { pathfinder, Movements, goals } = require("mineflayer-pathfinder");
const { Vec3 } = require("vec3");

const CONFIG = {
  host: process.env.MC_HOST || "127.0.0.1",
  port: parseInt(process.env.MC_PORT || "25565", 10),
  username: process.env.MC_USERNAME || "Test_Bot",
  version: process.env.MC_VERSION || undefined,
  bridgePort: parseInt(process.env.BRIDGE_PORT || "8765", 10),
};

let bot = null;
let connected = false;
let busy = null;
// Emergency stop.  Anyone named in ADMIN_STOP_NAMES saying "stop" in public
// chat halts everything immediately, even mid-path, and the last activity is
// kept so the harness can report what was interrupted.
const ADMIN_STOP_NAMES = (process.env.ADMIN_STOP_NAMES || "AlysaC,AlsyaC")
  .split(",").map((n) => n.trim().toLowerCase()).filter(Boolean);
let currentActivity = null;
let stopSignal = null;

// Player commands typed in public chat with a leading "!" (status, come, help).
// The harness drains this queue every step and answers in chat.
const commandQueue = [];
const COMMAND_PREFIX = "!";

function recordActivity(action, args, note) {
  currentActivity = { action, args: args || {}, note: note || "", at: Date.now() };
}

function emergencyStop(player, message) {
  stopSignal = {
    player,
    message,
    at: Date.now(),
    lastActivity: currentActivity,
    pos: bot ? posArray(bot.entity) : null,
    health: bot ? bot.health : null,
  };
  pushEvent("emergency_stop", { player, message, lastActivity: currentActivity });
  if (bot) {
    try { bot.pathfinder.stop(); } catch (_) {}
    try { bot.clearControlStates(); } catch (_) {}
    try { bot.stopDigging(); } catch (_) {}
    try { bot.closeWindow(bot.currentWindow); } catch (_) {}
  }
  console.log("[bridge] EMERGENCY STOP by " + player + " (was: " +
              JSON.stringify(currentActivity) + ")");
}
const events = [];
let eventSeq = 0;
const TOKEN = "local-lan-token";

function pushEvent(type, extra) {
  eventSeq += 1;
  events.push(Object.assign({ seq: eventSeq, type }, extra || {}));
  if (events.length > 500) events.splice(0, events.length - 500);
}

function ok(result) {
  return { ok: true, result, ms: 0 };
}

function fail(code, message, details) {
  const error = { code, message };
  if (details) error.details = details;
  return { ok: false, error, ms: 0 };
}

// ---- bot lifecycle -------------------------------------------------------

function createBot() {
  return new Promise((resolve, reject) => {
    const settings = Object.assign({}, CONFIG);
    delete settings.bridgePort;
    console.log(`[bridge] connecting ${settings.username} -> ${settings.host}:${settings.port}`);
    const created = mineflayer.createBot(settings);
    let settled = false;

    created.once("spawn", () => {
      connected = true;
      if (!settled) { settled = true; resolve(created); }
    });
    created.once("error", (err) => {
      console.error("[bridge] error:", err && err.message);
      if (!settled) { settled = true; reject(err); }
    });
    created.once("end", (reason) => {
      connected = false;
      pushEvent("disconnect", { reason: String(reason) });
      if (!settled) { settled = true; reject(new Error("connection ended: " + reason)); }
    });
    created.on("kicked", (reason) => {
      console.error("[bridge] kicked:", reason);
      pushEvent("kicked", { reason: String(reason) });
    });
    // A dropped LAN connection must not wedge the harness: reconnect in the
    // background and let the next status call find a live bot.
    created.on("end", (reason) => {
      console.error("[bridge] disconnected:", reason);
      pushEvent("disconnected", { reason: String(reason) });
      if (bot === created) bot = null;
      setTimeout(() => {
        if (bot) return;
        createBot().then((fresh) => {
          bot = fresh;
          try { bot.pathfinder.setMovements(new Movements(bot)); } catch (_) {}
          console.error("[bridge] reconnected");
          pushEvent("reconnected", {});
        }).catch((err) => console.error("[bridge] reconnect failed:", err.message));
      }, 3000);
    });
    created.on("health", () => {
      pushEvent("health", { health: created.health, food: created.food });
    });
    created.on("death", () => {
      pushEvent("death", { pos: posArray(created) });
    });
    created.on("spawn", () => {
      pushEvent("spawn", { pos: posArray(created) });
    });
    created.on("chat", (username, message) => {
      pushEvent("chat", { player: username, username, message });
      const sender = String(username).toLowerCase();
      const text = String(message).trim();
      if (ADMIN_STOP_NAMES.includes(sender) && text.toLowerCase() === "stop") {
        emergencyStop(username, message);
        return;
      }
      if (ADMIN_STOP_NAMES.includes(sender) && text.startsWith(COMMAND_PREFIX)) {
        commandQueue.push({ player: username, command: text.slice(COMMAND_PREFIX.length).trim(), at: Date.now() });
        if (commandQueue.length > 20) commandQueue.shift();
      }
    });
    created.on("entityHurt", (entity) => {
      if (entity === created.entity) pushEvent("hurt", { health: created.health });
    });
    created.loadPlugin(pathfinder);
  });
}

function posArray(entity) {
  if (!entity || !entity.position) return [0, 0, 0];
  return [entity.position.x, entity.position.y, entity.position.z];
}

function floorPos(entity) {
  const p = posArray(entity);
  return [Math.floor(p[0]), Math.floor(p[1]), Math.floor(p[2])];
}

function requireBot() {
  if (!bot || !connected) throw Object.assign(new Error("bot not connected"), { code: "not_connected" });
  return bot;
}

// ---- world helpers -------------------------------------------------------

function blockName(block) {
  if (!block) return "air";
  return block.name || "air";
}

function makeVec(pos) {
  return new Vec3(Math.floor(pos[0]), Math.floor(pos[1]), Math.floor(pos[2]));
}

function itemCounts() {
  const counts = {};
  const items = [];
  if (!bot) return { counts, items, emptySlots: 36 };
  for (const item of bot.inventory.items()) {
    counts[item.name] = (counts[item.name] || 0) + item.count;
    items.push({ name: item.name, count: item.count, slot: item.slot });
  }
  return { counts, items, emptySlots: bot.inventory.emptySlotCount() };
}

// ---- tool selection ------------------------------------------------------

// Without a matching tool most blocks take forever or refuse to break, and the
// bot would retry the same dig until the run dies.  Equip the best item the
// inventory has before digging.
const TOOL_RULES = [
  { suffix: "_pickaxe", blocks: ["stone", "cobblestone", "andesite", "diorite",
    "granite", "deepslate", "cobbled_deepslate", "coal_ore", "iron_ore",
    "copper_ore", "gold_ore", "redstone_ore", "diamond_ore", "lapis_ore",
    "emerald_ore", "obsidian", "netherrack", "furnace"] },
  { suffix: "_axe", blocks: ["_log", "_wood", "_planks", "crafting_table",
    "oak_stairs", "birch_stairs"] },
  { suffix: "_shovel", blocks: ["dirt", "grass_block", "sand", "gravel",
    "clay", "snow", "snow_block", "farmland"] },
  { suffix: "_hoe", blocks: ["_leaves"] },
];

const TOOL_TIERS = ["wooden", "stone", "iron", "golden", "diamond", "netherite"];

function wantsTool(blockName, kind) {
  return TOOL_RULES.some((rule) => rule.suffix === kind
    && rule.blocks.some((b) => blockName === b || blockName.endsWith(b)));
}

async function equipBestTool(b, block) {
  if (!block) return null;
  const carried = b.inventory.items();
  for (const rule of TOOL_RULES) {
    if (!wantsTool(block.name, rule.suffix)) continue;
    const matches = carried.filter((item) => item.name.endsWith(rule.suffix));
    if (!matches.length) return null;
    matches.sort((a, c) => TOOL_TIERS.indexOf(a.name.split("_")[0])
                          - TOOL_TIERS.indexOf(c.name.split("_")[0]));
    const best = matches[matches.length - 1];
    if (b.heldItem && b.heldItem.name === best.name) return best;
    try {
      await b.equip(best, "hand");
      return best;
    } catch (_) {
      return null;
    }
  }
  return null;
}

// ---- drop pickup ---------------------------------------------------------

async function collectNearbyDrops(b, budgetMs) {
  const deadline = Date.now() + budgetMs;
  while (Date.now() < deadline) {
    const home = b.entity && b.entity.position;
    if (!home) return;
    // Drops scatter when a block breaks and can land further than arm's reach;
    // a tight radius leaves them behind and the planner later walks back.
    const drops = Object.values(b.entities).filter(
      (e) => e && e.name === "item" && e.position && home.distanceTo(e.position) <= 10);
    if (!drops.length) return;
    drops.sort((a, c) => home.distanceTo(a.position) - home.distanceTo(c.position));
    const target = drops[0];
    try {
      await b.pathfinder.goto(new goals.GoalNear(
        target.position.x, target.position.y, target.position.z, 1));
    } catch (_) {
      return;
    }
    await new Promise((r) => setTimeout(r, 250));
  }
}

// ---- action handlers -----------------------------------------------------

const handlers = {
  async "auth/login"(args) {
    if (args && args.username) CONFIG.username = args.username;
    // A new session must not inherit an old emergency stop: that latch belongs
    // to the run that was interrupted, not to every future one.
    stopSignal = null;
    if (!bot) {
      bot = await createBot();
    }
    bot.pathfinder.setMovements(new Movements(bot));
    return { token: TOKEN, username: CONFIG.username };
  },

  async "auth/logout"() {
    if (bot) { try { bot.quit(); } catch (_) {} bot = null; connected = false; }
    return { loggedOut: true };
  },

  async status() {
    const b = requireBot();
    return {
      light: (() => { try { return b.blockAt(b.entity.position).light; } catch (_) { return null; } })(),
      ready: connected && !busy && b.entity !== null,
      alive: b.health > 0,
      health: b.health,
      food: b.food,
      pos: posArray(b.entity),
      dimension: (b.game && b.game.dimension) || "overworld",
      busy,
      is_day: (b.time && b.time.day) || true,
    };
  },

  async inventory() {
    const info = itemCounts();
    return { items: info.items, counts: info.counts, empty_slots: info.emptySlots };
  },

  async find_blocks(args) {
    const b = requireBot();
    const types = Array.isArray(args.types) ? args.types : [];
    const radius = Math.min(args.radius || 32, 64);
    const limit = args.limit || 20;
    const matching = (block) => types.length === 0 || types.includes(block.name);
    const found = b.findBlocks({ matching, maxDistance: radius, count: limit });
    const home = posArray(b.entity);
    const blocks = found.map((p) => {
      const block = b.blockAt(p);
      const dx = p.x - home[0], dy = p.y - home[1], dz = p.z - home[2];
      return {
        name: blockName(block),
        pos: [p.x, p.y, p.z],
        dist: Math.sqrt(dx * dx + dy * dy + dz * dz),
      };
    }).sort((a, c) => a.dist - c.dist);
    return { total: blocks.length, blocks };
  },

  async interact(args) {
    const b = requireBot();
    const pos = args.pos || (args.target && args.target.pos);
    if (!pos) throw Object.assign(new Error("interact needs a pos"), { code: "invalid_target" });
    const block = b.blockAt(makeVec(pos));
    if (!block || block.name === "air") {
      // The cell was valid when the plan was built; wait one tick and retry so a
      // just-placed station is not reported as missing.
      await new Promise((r) => setTimeout(r, 400));
      const retry = b.blockAt(makeVec(pos));
      if (!retry || retry.name === "air") {
        throw Object.assign(new Error(`nothing to interact at ${JSON.stringify(pos)}`),
                            { code: "no_station" });
      }
      busy = "interact";
      try { await b.activateBlock(retry); } finally { busy = null; }
      return { interacted: retry.name, pos };
    }
    busy = "interact";
    try {
      await b.activateBlock(block);
    } finally { busy = null; }
    return { interacted: block.name, pos };
  },

  async drop(args) {
    const b = requireBot();
    const item = b.inventory.items().find((it) => it.name === args.item);
    if (!item) throw Object.assign(new Error("not carrying " + args.item), { code: "missing_item" });
    const count = Math.max(1, Math.min(args.count || item.count, item.count));
    busy = "drop";
    try {
      await b.toss(item.type, null, count);
    } finally { busy = null; }
    return { dropped: args.item, count, inventory: itemCounts().counts };
  },

  async get_block(args) {
    const b = requireBot();
    const block = b.blockAt(makeVec(args.pos));
    // Light level lets the planner judge spawn risk: 0 means torches are due.
    let light = null;
    try { light = typeof block.light === "number" ? block.light : null; } catch (_) {}
    return { name: blockName(block), pos: args.pos, light };
  },

  async get_entities(args) {
    const b = requireBot();
    const radius = args.radius || 32;
    const home = b.entity.position;
    const entities = [];
    for (const entity of Object.values(b.entities)) {
      if (!entity || !entity.position || entity === b.entity) continue;
      const dist = home.distanceTo(entity.position);
      if (dist > radius) continue;
      const hostile = entity.kind === "Hostile mobs";
      // Item entities carry their stack in the metadata; without it the entity
      // is just "item" and the planner cannot tell a dropped table from an ore.
      let itemName = null;
      if (entity.name === "item") {
        try {
          for (const entry of Object.values(entity.metadata || {})) {
            if (entry && typeof entry === "object") {
              if (entry.itemId !== undefined) {
                const reg = b.registry.items[entry.itemId];
                if (reg) itemName = reg.name;
              } else if (entry.name) {
                itemName = entry.name;
              }
              if (itemName) break;
            }
          }
        } catch (_) {}
      }
      entities.push({
        id: entity.id,
        name: entity.name || entity.displayName || "unknown",
        item: itemName,
        type: hostile ? "hostile" : "passive",
        pos: posArray(entity),
        dist: Math.round(dist * 10) / 10,
      });
    }
    entities.sort((a, c) => a.dist - c.dist);
    return { entities };
  },

  async advancements() {
    const b = requireBot();
    const list = [];
    const data = b.advancementProgress || null;
    if (data) {
      for (const entry of Object.values(data)) {
        list.push({ id: entry.id, state: entry.date ? "yes" : "no" });
      }
    }
    return { advancements: list };
  },

  async events(args) {
    const since = args.since || 0;
    return {
      events: events.filter((e) => e.seq > since),
      last_seq: eventSeq,
    };
  },

  async dig(args) {
    const b = requireBot();
    const block = b.blockAt(makeVec(args.pos));
    if (!block || block.name === "air") {
      throw Object.assign(new Error(`block at ${JSON.stringify(args.pos)} is air`),
                          { code: "nothing_to_dig" });
    }
    const before = itemCounts().counts;
    const tool = await equipBestTool(b, block);
    busy = "dig";
    try {
      await b.dig(block, true);
      // The hosted API honours collect=true by picking drops up; do the same
      // here so the executor's "inventory gained" postcondition holds.
      if (args.collect !== false) {
        await collectNearbyDrops(b, 4000);
      }
    } finally { busy = null; }
    const after = itemCounts().counts;
    const gained = {};
    for (const [name, count] of Object.entries(after)) {
      const delta = count - (before[name] || 0);
      if (delta > 0) gained[name] = delta;
    }
    return { dug: block.name, gained,
             inventory: after,
             tool: tool ? tool.name : (b.heldItem ? b.heldItem.name : "hand") };
  },

  async move_to(args) {
    const b = requireBot();
    busy = "move_to";
    // A target the pathfinder cannot reach otherwise parks the whole agent
    // forever: cap every walk and report it as a failed move.
    // Fail fast: a walk that cannot finish still blocks the whole loop while it
    // times out, and the harness recovers faster from a quick failure.
    const budgetMs = Math.min(Math.max((args.timeout || 8) * 1000, 2000), 45000);
    let timer = null;
    const expired = new Promise((_, reject) => {
      timer = setTimeout(() => reject(Object.assign(
        new Error("move timed out"), { code: "path_not_found" })), budgetMs);
    });
    try {
      if (args.entity_id !== undefined) {
        const target = b.entities[args.entity_id];
        if (!target) throw Object.assign(new Error("no such entity"), { code: "invalid_target" });
        await Promise.race([b.pathfinder.goto(new goals.GoalNear(
          target.position.x, target.position.y, target.position.z, args.range || 2)), expired]);
      } else {
        // The planner may send {x, z} without y (walk to that column) or a full
        // pos; a missing y means "keep the current height".
        let pos = args.pos;
        if (!pos && args.x !== undefined && args.z !== undefined) {
          const homeY = b.entity ? b.entity.position.y : 64;
          pos = [args.x, args.y === undefined ? homeY : args.y, args.z];
        }
        if (!pos || pos[0] === undefined || pos[2] === undefined) {
          throw Object.assign(new Error("move_to needs pos or x/z"), { code: "invalid_target" });
        }
        const y = pos[1] === undefined || pos[1] === null
          ? (b.entity ? b.entity.position.y : 64) : pos[1];
        const range = args.range === undefined ? 1 : args.range;
        // Getting off a tower: the pathfinder refuses a 3+ block drop, so the
        // bot sits up there forever.  When the target is clearly below, step
        // off the edge first and let gravity do the work.
        if (b.entity && y < b.entity.position.y - 2) {
          const here = b.entity.position;
          const bx0 = Math.floor(here.x), by0 = Math.floor(here.y), bz0 = Math.floor(here.z);
          const sides = [[1, 0], [-1, 0], [0, 1], [0, -1]];
          for (const [dx, dz] of sides) {
            const below = b.blockAt(new Vec3(bx0 + dx, by0 - 1, bz0 + dz));
            const air = b.blockAt(new Vec3(bx0 + dx, by0, bz0 + dz));
            if (air && air.name === "air" && below && below.name === "air") {
              b.setControlState("forward", true);
              await new Promise((r) => setTimeout(r, 400));
              b.setControlState("forward", false);
              await new Promise((r) => setTimeout(r, 700));
              break;
            }
          }
        }
        await Promise.race([b.pathfinder.goto(new goals.GoalNear(
          Math.floor(pos[0]), Math.floor(y), Math.floor(pos[2]), Math.max(1, range))), expired]);
      }
    } finally {
      if (timer) clearTimeout(timer);
      busy = null;
    }
    return { pos: posArray(b.entity) };
  },

  async craft(args) {
    const b = requireBot();
    const item = b.registry.itemsByName[args.item];
    if (!item) throw Object.assign(new Error("unknown item " + args.item), { code: "invalid_target" });
    const count = args.count || 1;
    // A nearby crafting table must be passed to recipesFor, otherwise 3x3
    // recipes (tools, furnace) come back empty and craft() asserts.
    const table = b.findBlock({
      matching: (blk) => blk.name.endsWith("crafting_table"),
      maxDistance: 4,
    });
    const recipes = b.recipesFor(item.id, null, 1, table || null);
    if (!recipes.length) {
      throw Object.assign(
        new Error(table ? "no recipe for " + args.item
                        : "no recipe for " + args.item + " (need a crafting table)"),
        { code: table ? "no_recipe" : "need_crafting_table" });
    }
    // Verify the ingredients before handing the craft to mineflayer: a missing
    // item otherwise surfaces as a 20s updateSlot timeout that reads like a
    // transport failure.
    const recipe = recipes[0];
    const need = (recipe && recipe.delta) || [];
    const missing = [];
    for (const entry of need) {
      if (!entry || entry.count >= 0) continue;
      const itemId = entry.id;
      let have = 0;
      for (const it of b.inventory.items()) if (it.type === itemId) have += it.count;
      if (have < -entry.count) {
        const name = (b.registry.items[itemId] && b.registry.items[itemId].name) || String(itemId);
        missing.push({ item: name, need: -entry.count, have });
      }
    }
    if (missing.length) {
      throw Object.assign(new Error("missing ingredients for " + args.item),
        { code: "missing_ingredients", details: { missing } });
    }
    busy = "craft";
    try {
      await b.craft(recipe, count, table || null);
    } finally { busy = null; }
    return { crafted: args.item, gained: count, inventory: itemCounts().counts };
  },

  async place(args) {
    const b = requireBot();
    const item = b.inventory.items().find((it) => it.name === (args.item || "torch"));
    if (!item) throw Object.assign(new Error("not carrying " + args.item), { code: "missing_item" });
    let pos = args.pos;
    if (!pos) {
      // The strategy often omits the cell and lets the game choose; pick the
      // first reachable spot next to the bot with solid ground under it.
      const home = b.entity.position;
      const bx = Math.floor(home.x), by = Math.floor(home.y), bz = Math.floor(home.z);
      // Never the cell the bot stands in: it is occupied and the server
      // refuses the placement there.
      const offsets = [[1, 0], [-1, 0], [0, 1], [0, -1]];
      // Try the feet level first, then one above: on uneven ground the only
      // free cell with a solid floor is often beside the head, not the feet.
      for (const dy of [0, 1, -1]) {
        for (const [dx, dz] of offsets) {
          const cell = b.blockAt(new Vec3(bx + dx, by + dy, bz + dz));
          const ground = b.blockAt(new Vec3(bx + dx, by + dy - 1, bz + dz));
          if (cell && cell.name === "air" && ground && ground.name !== "air") {
            pos = [bx + dx, by + dy, bz + dz];
            break;
          }
        }
        if (pos) break;
      }
      if (!pos) {
        // No ready support nearby: make one.  Put a block down next to the feet
        // if we carry one, otherwise dig a step out of the column we stand on
        // so the next placement has a surface.
        const home2 = b.entity.position;
        const bx2 = Math.floor(home2.x), by2 = Math.floor(home2.y), bz2 = Math.floor(home2.z);
        // Any building block will do as a footing, planks included: a table
        // that cannot be placed is worth less than two planks.
        const spare = b.inventory.items().find((it) =>
          ["dirt", "cobblestone", "cobbled_deepslate", "gravel", "sand", "stone"].includes(it.name)
          || it.name.endsWith("_planks") || it.name.endsWith("_log"));
        if (spare) {
          await b.equip(spare, "hand");
          const side = b.blockAt(new Vec3(bx2 + 1, by2 - 1, bz2));
          if (side && side.name !== "air") {
            const targetCell = b.blockAt(new Vec3(bx2 + 1, by2, bz2));
            if (targetCell && targetCell.name === "air") {
              try { await b.placeBlock(side, new Vec3(0, 1, 0)); } catch (_) {}
              await new Promise((r) => setTimeout(r, 250));
              pos = [bx2 + 1, by2, bz2];
            }
          }
        }
        if (!pos) {
          // Last resort: dig the cell beside the feet so its floor becomes the
          // support surface for the next call.
          const sideCell = b.blockAt(new Vec3(bx2 + 1, by2 - 1, bz2));
          if (sideCell && sideCell.name !== "air") {
            try { await b.dig(sideCell, true); } catch (_) {}
          }
          throw Object.assign(new Error("no_support"), { code: "no_support" });
        }
      }
    }
    if (!pos) throw Object.assign(new Error("no_support"), { code: "no_support" });
    const target = b.blockAt(makeVec(pos));
    const base = b.blockAt(makeVec([pos[0], pos[1] - 1, pos[2]]));
    if (!base || base.name === "air") {
      throw Object.assign(new Error("no_support"), { code: "no_support" });
    }
    busy = "place";
    try {
      await b.equip(item, "hand");
      // Place onto the top face of the supporting block.
      await b.placeBlock(base, new Vec3(0, 1, 0));
      // The inventory update lands a tick later; without this pause the
      // caller reads the pre-place stack and thinks nothing was consumed.
      await new Promise((r) => setTimeout(r, 350));
    } finally { busy = null; }
    return { placed: item.name, pos, inventory: itemCounts().counts };
  },

  async attack(args) {
    const b = requireBot();
    const target = b.entities[args.entity_id];
    if (!target) throw Object.assign(new Error("no such entity"), { code: "invalid_target" });
    busy = "attack";
    try { await b.attack(target); } finally { busy = null; }
    return { attacked: target.name, id: args.entity_id };
  },

  async use_item(args) {
    const b = requireBot();
    const item = b.inventory.items().find((it) => it.name === args.item);
    if (!item) throw Object.assign(new Error("not carrying " + args.item), { code: "missing_item" });
    await b.equip(item, "hand");
    await b.activateItem();
    return { used: args.item };
  },

  async equip(args) {
    const b = requireBot();
    const item = b.inventory.items().find((it) => it.name === args.item);
    if (!item) throw Object.assign(new Error("not carrying " + args.item), { code: "missing_item" });
    await b.equip(item, "hand");
    return { equipped: args.item };
  },

  async "window/view"(args) {
    const b = requireBot();
    const target = args.target || {};
    const pos = target.pos || args.pos;
    if (!pos) throw Object.assign(new Error("window/view needs a target pos"),
                                   { code: "invalid_target" });
    const block = b.blockAt(makeVec(pos));
    if (!block || block.name === "air") {
      throw Object.assign(new Error("no container at " + JSON.stringify(pos)),
                         { code: "no_station" });
    }
    let win = null;
    try {
      win = await b.openBlock(block);
    } catch (err) {
      throw Object.assign(new Error("cannot open " + block.name + ": " + err.message),
                         { code: "no_station" });
    }
    const items = [];
    try {
      for (const it of win.containerItems()) {
        items.push({ name: it.name, count: it.count, slot: it.slot });
      }
    } finally {
      try { win.close(); } catch (_) {}
    }
    return { container: block.name, pos, items };
  },

  async "window/act"(args) {
    const b = requireBot();
    const target = args.target || {};
    const pos = target.pos || args.pos;
    if (!pos) throw Object.assign(new Error("window/act needs a target pos"),
                                   { code: "invalid_target" });
    const block = b.blockAt(makeVec(pos));
    if (!block || !/furnace/.test(block.name)) {
      throw Object.assign(new Error("no furnace at " + JSON.stringify(pos)),
                         { code: "no_station" });
    }
    const furnace = await b.openFurnace(block);
    busy = "smelt";
    const FUEL = new Set(["coal", "charcoal", "oak_planks", "birch_planks",
                          "spruce_planks", "jungle_planks", "acacia_planks",
                          "dark_oak_planks", "oak_log", "birch_log"]);
    const moved = [];
    try {
      for (const op of args.ops || []) {
        if (op.op === "put") {
          const stack = b.inventory.items().find((it) => it.name === op.item);
          if (!stack) {
            throw Object.assign(new Error("not carrying " + op.item),
                                { code: "missing_item" });
          }
          const count = op.count || 1;
          if (FUEL.has(op.item)) {
            await furnace.putFuel(stack.type, null, count);
          } else {
            await furnace.putInput(stack.type, null, count);
          }
          moved.push({ put: op.item, count });
        } else if (op.op === "take") {
          // Give the furnace a moment; the window API needs a tick to update.
          if (!furnace.outputItem()) {
            await new Promise((r) => setTimeout(r, 1200));
          }
          const out = furnace.outputItem();
          await furnace.takeOutput();
          moved.push({ took: out ? out.name : op.item });
        }
      }
    } finally {
      furnace.close();
      busy = null;
    }
    return { window: "furnace", moved, inventory: itemCounts().counts };
  },

  async chat(args) {
    const b = requireBot();
    const message = String(args.message || "");
    if (message.startsWith("/")) throw Object.assign(new Error("server commands are forbidden"),
                                                     { code: "forbidden" });
    b.chat(message);
    return { sent: message };
  },

  async jump(args) {
    const b = requireBot();
    // Tap jump: hold for a moment so the physics tick registers it, then let go.
    const hold = Math.min(Math.max(args.hold_ms || 120, 50), 400);
    b.setControlState("jump", true);
    await new Promise((r) => setTimeout(r, hold));
    b.setControlState("jump", false);
    await new Promise((r) => setTimeout(r, 120));
    return { jumped: true, pos: posArray(b.entity) };
  },

  async pillar(args) {
    const b = requireBot();
    const itemName = args.item || "cobblestone";
    const item = b.inventory.items().find((it) => it.name === itemName)
      || b.inventory.items().find((it) => it.name.endsWith("_planks"))
      || b.inventory.items().find((it) => it.name === "dirt");
    if (!item) {
      throw Object.assign(new Error("no block to stack"), { code: "missing_item" });
    }
    busy = "pillar";
    let placed = false;
    try {
      // Stacking needs headroom: jumping into a ceiling does nothing.
      const p0 = b.entity.position;
      const head = b.blockAt(new Vec3(Math.floor(p0.x), Math.floor(p0.y) + 2, Math.floor(p0.z)));
      if (head && head.name !== "air" && head.name !== "cave_air") {
        throw Object.assign(new Error("no headroom to stack"), { code: "no_headroom" });
      }
      await b.equip(item, "hand");
      // Placement while airborne is timing sensitive; retry a few takes with
      // slightly different jump-hold windows before giving up.
      for (const hold of [120, 180, 240]) {
        const p = b.entity.position;
        const bx = Math.floor(p.x), by = Math.floor(p.y), bz = Math.floor(p.z);
        const base = b.blockAt(new Vec3(bx, by - 1, bz));
        if (!base || base.name === "air") break;
        b.setControlState("jump", true);
        await new Promise((r) => setTimeout(r, hold));
        try {
          await b.placeBlock(base, new Vec3(0, 1, 0));
        } catch (_) { /* try the next timing */ }
        b.setControlState("jump", false);
        await new Promise((r) => setTimeout(r, 300));
        const check = b.blockAt(new Vec3(bx, by, bz));
        if (check && check.name !== "air") { placed = true; break; }
      }
    } finally {
      try { b.setControlState("jump", false); } catch (_) {}
      busy = null;
    }
    if (!placed) {
      throw Object.assign(new Error("could not stack a block"), {
        code: "place_failed",
      });
    }
    return { stacked: item.name, placed, pos: posArray(b.entity),
             inventory: itemCounts().counts };
  },

  async posture(args) {
    const b = requireBot();
    if (args.sneak !== undefined) b.setControlState("sneak", !!args.sneak);
    return { sneak: !!b.getControlState("sneak") };
  },

  async connect() {
    if (!bot) bot = await createBot();
    return { connected: true };
  },

  async disconnect() {
    if (bot) { try { bot.quit(); } catch (_) {} bot = null; connected = false; }
    return { disconnected: true };
  },

  async stop() {
    if (bot) { try { bot.clearControlStates(); } catch (_) {} }
    return { stopped: true };
  },

  async commands() {
    const drained = commandQueue.splice(0, commandQueue.length);
    return { commands: drained };
  },

  async chat(args) {
    const b = requireBot();
    const text = String((args && args.text) || "").slice(0, 240);
    if (!text) throw Object.assign(new Error("empty chat"), { code: "invalid_target" });
    b.chat(text);
    return { sent: text };
  },

  async stop_signal() {
    const signal = stopSignal;
    // Reading it does not clear it: the harness decides when to resume.
    return { stop: signal !== null, signal };
  },

  async clear_stop() {
    const had = stopSignal;
    stopSignal = null;
    return { cleared: had !== null };
  },

  async wait(args) {
    const seconds = Math.min(Math.max(args.seconds || 1, 0), 10);
    await new Promise((r) => setTimeout(r, seconds * 1000));
    return { waited: seconds };
  },
};

// ---- HTTP server ---------------------------------------------------------

function readBody(req) {
  return new Promise((resolve) => {
    let raw = "";
    req.on("data", (chunk) => { raw += chunk; });
    req.on("end", () => {
      if (!raw) return resolve({});
      try { resolve(JSON.parse(raw)); } catch (_) { resolve({}); }
    });
  });
}

const server = http.createServer(async (req, res) => {
  const url = new URL(req.url, `http://${req.headers.host}`);
  const path = url.pathname.replace(/^\/api\/v1\/?/, "").replace(/\/$/, "");
  const method = req.method || "GET";

  res.setHeader("Content-Type", "application/json");
  const send = (status, payload) => {
    res.statusCode = status;
    res.end(JSON.stringify(payload));
  };

  try {
    const args = Object.assign({}, Object.fromEntries(url.searchParams), await readBody(req));
    const handler = handlers[path];
    if (!handler) return send(404, fail("unknown_endpoint", `no handler for ${path}`));

    if (path !== "auth/login" && path !== "auth/logout") {
      const header = req.headers["authorization"] || "";
      if (!header.startsWith("Bearer ")) return send(401, fail("unauthorized", "missing token"));
    }

    recordActivity(path, args);
    const result = await handler(args);
    // auth/login answers with the token on the top level, everything else
    // nests its payload under result, exactly like mc-api.
    if (path === "auth/login") return send(200, { ok: true, token: result.token, result });
    return send(200, ok(result));
  } catch (error) {
    const code = (error && error.code) || "bridge_error";
    const message = (error && error.message) || String(error);
    send(500, fail(code, message));
  }
});

server.listen(CONFIG.bridgePort, () => {
  console.log(`[bridge] listening on http://127.0.0.1:${CONFIG.bridgePort}/api/v1`);
  console.log("[bridge] open your world to LAN first, then set MC_PORT to the shown port");
});

process.on("SIGINT", () => {
  console.log("[bridge] shutting down");
  if (bot) { try { bot.quit(); } catch (_) {} }
  process.exit(0);
});
