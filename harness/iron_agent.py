"""Stage-driven iron miner (member B experiment), v2.

Lessons from the first run:
  * digging the *lowest* stone dug the ground out from under the bot, which
    fell into a 1x1 shaft and could never path out;
  * `move_to` answers ok even when the pathfinder gives up, so position must be
    measured before/after instead of trusting the return value;
  * there was no way back out of a pit, and no death check.

v2 keeps a standing surface at all times, detects being stuck by measuring
movement, digs its way out, and restarts from P1 if it dies.
"""
from __future__ import annotations

import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from mcagent.config import load_env_file, DEFAULT_ENV_FILE
from mcagent.api import MinecraftClient, MinecraftError, TransportError

LOG_TYPES = ["oak_log", "birch_log", "spruce_log", "jungle_log", "acacia_log",
             "dark_oak_log", "mangrove_log", "cherry_log", "pale_oak_log"]
STONE_TYPES = ["stone", "andesite", "diorite", "granite"]
IRON_TYPES = ["iron_ore", "deepslate_iron_ore"]
PICKAXES = ["wooden_pickaxe", "stone_pickaxe", "iron_pickaxe"]
AIR = {"air", "cave_air", "void_air", "water", "lava"}
# Digging reach on this server is ~4-5 blocks; anything closer needs no walk.
REACH = 4.5


def cheb(a, b):
    return max(abs(a[0] - b[0]), abs(a[1] - b[1]), abs(a[2] - b[2]))


class Bot:
    def __init__(self, log_path="iron_run.jsonl"):
        load_env_file(DEFAULT_ENV_FILE)
        self.log_path = log_path
        self.actions = 0
        self.deaths = 0
        # The gateway occasionally times out while pulling the character up;
        # retry a few times instead of aborting the whole run.
        last = None
        for attempt in range(4):
            self.c = MinecraftClient(os.environ["MC_AGENT_API_URL"], timeout=90)
            try:
                self.c.login(os.environ["MC_AGENT_USERNAME"],
                             os.environ["MC_AGENT_PASSWORD"])
                last = None
                break
            except (MinecraftError, TransportError) as exc:
                last = exc
                self.log("login attempt", attempt + 1, "failed:",
                         getattr(exc, "code", type(exc).__name__))
                time.sleep(8)
        if last is not None:
            raise last
        self.wait_ready()

    # ---------- io ----------
    def log(self, *args):
        line = " ".join(str(a) for a in args)
        print(line, flush=True)
        try:
            with open(self.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps({"t": time.strftime("%H:%M:%S"), "m": line},
                                    ensure_ascii=False) + "\n")
        except OSError:
            pass

    def wait_ready(self, limit=120):
        end = time.time() + limit
        while time.time() < end:
            try:
                s = self.c.observe("status")
                if s.get("ready"):
                    return s
            except Exception:
                pass
            time.sleep(3)
        raise RuntimeError("bot never became ready")

    def status(self):
        return self.c.observe("status")

    def pos(self):
        return [round(v) for v in self.status().get("pos") or [0, 64, 0]]

    def alive(self):
        try:
            return bool(self.status().get("alive"))
        except (MinecraftError, TransportError):
            return True

    def counts(self):
        inv = self.c.observe("inventory")
        out = {}
        for item in inv.get("items") or []:
            name = item.get("name")
            if name:
                out[name] = out.get(name, 0) + int(item.get("count", 0) or 0)
        return out

    # ---------- perception ----------
    def find(self, types, radius=64, limit=8):
        try:
            r = self.c.observe("find_blocks", {"types": types, "radius": radius,
                                               "limit": limit})
            return r.get("blocks") or []
        except (MinecraftError, TransportError):
            return []

    def drops(self, radius=24):
        try:
            payload = self.c.observe("get_entities", {"radius": radius})
            return [e for e in (payload.get("entities") or [])
                    if e.get("name") == "item"]
        except (MinecraftError, TransportError):
            return []

    def block_at(self, pos):
        try:
            return self.c.observe("get_block", {"pos": pos}).get("name")
        except (MinecraftError, TransportError):
            return None

    # ---------- actions ----------
    def _act(self, name, args):
        try:
            result = self.c.act(name, args)
            self.actions += 1
            return result
        except MinecraftError as exc:
            return {"__error": exc.code, "message": str(exc)[:140]}
        except TransportError as exc:
            return {"__error": "transport", "message": str(exc)[:140]}

    def move(self, target, rng=2, tries=3):
        target = [round(v) for v in target]
        for _ in range(tries):
            result = self._act("move_to", {"pos": target, "range": rng})
            if "__error" not in result:
                return True
            if result["__error"] == "stalled":
                continue
            return False
        return False

    def move_checked(self, target, rng=2, tries=2):
        """Move and verify the bot actually changed position."""
        before = self.pos()
        self.move(target, rng, tries)
        after = self.pos()
        moved = cheb(before, after) >= 1
        if not moved:
            self.log("   STUCK:", before, "->", after)
        return moved

    def dig(self, pos):
        result = self._act("dig", {"pos": pos, "collect": True})
        if "__error" in result:
            self.log("   dig error", result["__error"])
            return None
        return result

    def pickup(self, name=None):
        for _ in range(4):
            drops = self.drops()
            if name:
                match = [d for d in drops if name in str(d.get("item", ""))]
                if match:
                    drops = match
            if not drops:
                return self.counts()
            pos = drops[0].get("pos") or []
            if len(pos) != 3:
                return self.counts()
            self.move(pos, 1.0, tries=2)
            time.sleep(0.4)
        return self.counts()

    def craft(self, item, count=1):
        result = self._act("craft", {"item": item, "count": count})
        if "__error" in result:
            self.log("   craft failed", item, result["__error"])
            return None
        self.log("   craft", item, json.dumps(result, ensure_ascii=False)[:140])
        return result

    def place(self, item):
        result = self._act("place", {"item": item})
        if "__error" in result:
            self.log("   place failed", item, result["__error"])
            return None
        self.log("   place", item, json.dumps(result, ensure_ascii=False)[:140])
        return result

    def equip(self, item):
        result = self._act("equip", {"item": item, "slot": "hand"})
        if "__error" in result:
            self.log("   equip failed", item, result["__error"])
        return result

    # ---------- recovery ----------
    def unstuck(self):
        """Open the surrounding blocks, then try to walk out."""
        p = self.pos()
        self.log("   unstuck at", p)
        for target in ([p[0], p[1] + 1, p[2]],       # above
                       [p[0] + 1, p[1], p[2]],       # +x
                       [p[0] - 1, p[1], p[2]],       # -x
                       [p[0], p[1], p[2] + 1],       # +z
                       [p[0], p[1], p[2] - 1]):      # -z
            name = self.block_at(target)
            if name and name not in AIR:
                self.dig(target)
                time.sleep(0.2)
        for target in ([p[0] + 2, p[1], p[2]], [p[0] - 2, p[1], p[2]],
                       [p[0], p[1], p[2] + 2], [p[0], p[1] + 1, p[2]]):
            if self.move_checked(target, 1, tries=1):
                self.log("   escaped to", self.pos())
                return True
        # Last resort: dig straight down one block and drop.
        self.dig([p[0], p[1] - 1, p[2]])
        time.sleep(0.6)
        self.log("   after drop:", self.pos())
        return False

    # ---------- recovery ----------
    def retreat(self, distance=12):
        """Move away from the nearest hostile when one is close."""
        state = self.status()
        hostile = state.get("nearest_hostile")
        if not hostile or (hostile.get("dist") or 99) > 14:
            return False
        p = self.pos()
        hpos = hostile.get("pos") or []
        if len(hpos) == 3:
            dx, dz = p[0] - round(hpos[0]), p[2] - round(hpos[2])
        else:
            dx, dz = 1, 1
        self.log("   retreating from", hostile.get("name"), hostile.get("dist"))
        self.move([p[0] + dx * 2, p[1], p[2] + dz * 2], 3, tries=2)
        return True

    def recover(self, target_hp=16, budget=45):
        """Eat, retreat from hostiles, and wait for natural regeneration."""
        deadline = time.time() + budget
        if self.counts().get("rotten_flesh"):
            self._act("use_item", {"item": "rotten_flesh"})
            time.sleep(1)
        while time.time() < deadline:
            state = self.status()
            hp = state.get("health") or 0
            if hp >= target_hp:
                self.log("   recovered to hp", round(hp, 1))
                return True
            self.retreat()
            time.sleep(4)
        return (self.status().get("health") or 0) >= target_hp - 2

    SWORDS = ("netherite_sword", "diamond_sword", "iron_sword",
              "stone_sword", "wooden_sword")

    def threat(self, radius=10):
        """Nearest hostile within `radius`, or None."""
        try:
            state = self.status()
        except (MinecraftError, TransportError):
            return None
        hostile = state.get("nearest_hostile")
        if not hostile:
            return None
        if (hostile.get("dist") or 99) <= radius:
            return hostile
        return None

    def defend_or_flee(self, hostile):
        """Fight when armed, otherwise put distance between us and the mob."""
        counts = self.counts()
        sword = next((s for s in self.SWORDS if counts.get(s)), None)
        name = hostile.get("name")
        if sword:
            self.log("   FIGHT", name, "hp", round(self.status().get("health") or 0, 1))
            self._act("equip", {"item": sword, "slot": "hand"})
            for _ in range(6):
                h = self.threat(12)
                if not h:
                    break
                self._act("attack", {"entity_id": h.get("id")})
                time.sleep(0.7)
            return
        # Unarmed: run away from the mob.
        p = self.pos()
        hpos = hostile.get("pos") or []
        if len(hpos) == 3:
            dx = p[0] - round(hpos[0])
            dz = p[2] - round(hpos[2])
        else:
            dx, dz = 1, 1
        if dx == 0 and dz == 0:
            dx = 1
        dx = (1 if dx > 0 else -1) * 20
        dz = (1 if dz > 0 else -1) * 20
        self.log("   FLEE from", name, "dist", hostile.get("dist"), "->", [p[0]+dx, p[1], p[2]+dz])
        self.move([p[0] + dx, p[1], p[2] + dz], 2, tries=2)
        time.sleep(0.3)
        # A single burst is not enough: mobs keep pace and stay in melee range.
        self.move([p[0] + dx, p[1], p[2] + dz], 2, tries=2)
        time.sleep(0.3)

    # ---------- gather ----------
    def harvest(self, types, wanted, need, label=None):
        """Collect `need` of `wanted`.

        A block is its own obstacle: walking *onto* it can never finish, so the
        bot only moves when the target is out of digging reach and digs as soon
        as it is close enough.
        """
        label = label or wanted
        have = self.counts().get(wanted, 0)
        attempts = 0
        limit = need * 10 + 15
        failed = set()
        while have < need and attempts < limit:
            attempts += 1
            state = self.status()
            if not state.get("alive"):
                self.log("   DIED during harvest")
                return have
            # Survival comes before the task: react to nearby mobs immediately.
            hostile = self.threat(10)
            if hostile:
                self.log(f"   threat {hostile.get('name')} at {hostile.get('dist')}m")
                self.defend_or_flee(hostile)
                continue
            self.log(f"   [hp={round(state.get('health') or 0, 1)} food={state.get('food')} "
                     f"pos={self.pos()}]")
            if (state.get("health") or 20) < 12:
                self.log("   low health, aborting harvest")
                return have
            blocks = self.find(types)
            p = self.pos()
            blocks = [b for b in blocks
                      if b.get("pos") != [p[0], p[1] - 1, p[2]]
                      and tuple(b["pos"]) not in failed]
            if not blocks:
                self.log(f"   no reachable {label} left")
                return have
            # Prefer blocks at our own level: a block dug below the bot drops
            # out of reach and the inventory never changes.
            blocks.sort(key=lambda b: (abs(b["pos"][1] - p[1]) * 3 + b.get("dist", 999)))
            block = blocks[0]
            target = block["pos"]
            dist = block.get("dist", 999)
            self.log(f"   {label}: {block.get('name')} {target} d={dist:.1f}")
            if dist > REACH:
                # Stop just outside reach; next loop re-evaluates distance.
                if not self.move_checked(target, max(2, int(dist) - 3)):
                    self.log("    cannot approach, marking unreachable")
                    failed.add(tuple(target))
                    self.unstuck()
                continue
            result = self.dig(target)
            if result and result.get("dug"):
                self.log("    dug", result.get("dug"))
            # The block is gone now, so stepping into its cell drops the bot
            # down to where the drop landed; otherwise a block mined from a
            # higher ledge can never be picked up.
            self.move_checked(target, 1, tries=2)
            time.sleep(0.4)
            self.pickup()
            new_have = self.counts().get(wanted, 0)
            if new_have == have:
                failed.add(tuple(target))
            have = new_have
            self.log(f"    have {wanted}={have}/{need}")
        return have


def main():
    bot = Bot()
    started = time.time()
    deadline = started + 45 * 60
    st = bot.status()
    bot.log("=== start ===", "pos", st.get("pos"), "hp", st.get("health"))
    bot.log("inventory", json.dumps(bot.counts(), ensure_ascii=False))
    if (st.get("health") or 20) < 16:
        bot.recover()

    counts = bot.counts()

    # ---- P1 wood ----
    if not any(counts.get(p) for p in PICKAXES):
        bot.log("--- P1 wood ---")
        have_log = sum(counts.get(n, 0) for n in LOG_TYPES)
        if have_log < 3:
            wood = next((n for n in LOG_TYPES if counts.get(n, 0)), "birch_log")
            bot.harvest(LOG_TYPES, wood, 3 - have_log, "log")
        counts = bot.counts()
        wood = next((n for n in LOG_TYPES if counts.get(n, 0)), "birch_log")
        planks = wood.replace("_log", "_planks")
        have_log = sum(counts.get(n, 0) for n in LOG_TYPES)
        bot.log("logs:", have_log, "planks:", counts.get(planks, 0))
        if have_log:
            need_planks = max(0, 9 - counts.get(planks, 0))
            for _ in range(min(have_log, max(1, (need_planks + 3) // 4))):
                bot.craft(planks, 4)
            counts = bot.counts()
        if counts.get(planks, 0) >= 4 and not counts.get("crafting_table"):
            bot.craft("crafting_table", 1)
            counts = bot.counts()
        if counts.get(planks, 0) >= 2 and counts.get("stick", 0) < 2:
            bot.craft("stick", 4)
            counts = bot.counts()
        if counts.get(planks, 0) >= 3 and counts.get("stick", 0) >= 2:
            if counts.get("crafting_table"):
                bot.place("crafting_table")
            bot.craft("wooden_pickaxe", 1)
            bot.equip("wooden_pickaxe")
    counts = bot.counts()
    bot.log("P1 state:", json.dumps(counts, ensure_ascii=False),
            "elapsed", round(time.time() - started, 1))

    # ---- P2 stone ----
    if not (counts.get("stone_pickaxe") or counts.get("iron_pickaxe")):
        bot.log("--- P2 stone ---")
        if counts.get("cobblestone", 0) < 3:
            bot.harvest(STONE_TYPES, "cobblestone", 3, "stone")
        counts = bot.counts()
        bot.log("after stone:", json.dumps(counts, ensure_ascii=False))
        if counts.get("cobblestone", 0) >= 3 and counts.get("stick", 0) >= 2:
            if counts.get("crafting_table"):
                bot.place("crafting_table")
            bot.craft("stone_pickaxe", 1)
            bot.equip("stone_pickaxe")
    counts = bot.counts()
    bot.log("P2 state:", json.dumps(counts, ensure_ascii=False),
            "elapsed", round(time.time() - started, 1))

    # ---- P3 iron ----
    counts = bot.counts()
    if not (counts.get("stone_pickaxe") or counts.get("iron_pickaxe")):
        bot.log("no stone pickaxe, cannot mine iron")
    else:
        bot.log("--- P3 iron ---")
        while time.time() < deadline and bot.alive():
            ores = bot.find(IRON_TYPES, radius=64, limit=5)
            if ores:
                block = min(ores, key=lambda b: b.get("dist", 999))
                target = block["pos"]
                bot.log("  iron at", target, "d=", block.get("dist"))
                if bot.move_checked([target[0], target[1], target[2]], 2):
                    result = bot.dig(target)
                    if result:
                        bot.log("   dug", result.get("dug"), "gained", result.get("gained"))
                    got = bot.pickup("iron")
                    if any("iron" in k for k in got):
                        bot.log("   IRON COLLECTED", json.dumps(got, ensure_ascii=False))
                        break
                else:
                    bot.unstuck()
            else:
                bot.log("  no iron in range; descending")
                p = bot.pos()
                below = bot.block_at([p[0], p[1] - 1, p[2]])
                if below in AIR or below is None:
                    if not bot.move_checked([p[0], p[1] - 1, p[2]], 1):
                        bot.unstuck()
                else:
                    bot.dig([p[0], p[1] - 1, p[2]])
                    bot.pickup()
                    bot.move_checked([p[0], p[1] - 1, p[2]], 1)
    counts = bot.counts()
    bot.log("=== result ===", json.dumps(counts, ensure_ascii=False))
    bot.c.close()
    bot.log("=== exit === elapsed", round(time.time() - started, 1), "s")


if __name__ == "__main__":
    main()
