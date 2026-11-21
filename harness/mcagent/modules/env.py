"""Environment model: where are we, in framework terms.

One module owns the question "am I on the surface, underground, in a cave or
in the deep dark?" so every other module can stop inventing its own partial
answer from a single probe (the "tree looks like a cave" class of bugs).

Sources, in order of reliability:
1. ``status.biome`` - the server tells us the biome at the bot's feet; a
   cave biome means we are in a cave even if blocks around us look normal.
2. Y level - classic surface/underground split around sea level and deepslate.
3. A block probe fallback for callers that pass a probe function.
"""
from __future__ import annotations

SEA_LEVEL = 63

# Biomes that only exist underground.
CAVE_BIOMES = {
    "dripstone_caves", "lush_caves", "deep_dark", "deep_dark_forest",
    "cave", "underground",
}
# Biomes that are always at/above the surface.
SURFACE_BIOMES = {
    "plains", "forest", "birch_forest", "dark_forest", "taiga",
    "snowy_taiga", "desert", "savanna", "jungle", "swamp", "meadow",
    "grove", "beach", "stony_shore", "ocean", "warm_ocean", "cold_ocean",
    "flower_forest", "sunflower_plains", "cherry_grove", "mangrove_swamp",
}

LAYER_SURFACE = "surface"
LAYER_UNDERGROUND = "underground"
LAYER_CAVE = "cave"
LAYER_DEEP = "deep"


class Environment:
    """Cached, updated once per tick from the live status."""

    def __init__(self):
        self.biome = ""
        self.pos = None
        self.layer = LAYER_SURFACE
        self.source = "none"          # biome | y | probe

    def update(self, status: dict) -> "Environment":
        status = status or {}
        biome = str(status.get("biome") or "").lower()
        pos = status.get("pos")
        self.biome = biome
        if not (isinstance(pos, list) and len(pos) == 3):
            return self
        self.pos = pos
        y = int(pos[1])
        if biome in CAVE_BIOMES:
            self.layer = LAYER_CAVE
            self.source = "biome"
        elif biome in SURFACE_BIOMES and y >= SEA_LEVEL - 8:
            self.layer = LAYER_SURFACE
            self.source = "biome"
        elif y < 0:
            self.layer = LAYER_DEEP
            self.source = "y"
        elif y < SEA_LEVEL - 8:
            self.layer = LAYER_UNDERGROUND
            self.source = "y"
        else:
            self.layer = LAYER_SURFACE
            self.source = "y"
        return self

    # ---- queries other modules use ---------------------------------------

    def in_cave(self) -> bool:
        return self.layer == LAYER_CAVE

    def on_surface(self) -> bool:
        return self.layer == LAYER_SURFACE

    def underground(self) -> bool:
        return self.layer in (LAYER_UNDERGROUND, LAYER_CAVE, LAYER_DEEP)

    def describe(self) -> str:
        return f"{self.layer} biome={self.biome or '?'} y={self.pos[1] if self.pos else '?'}"

    def depth_below_sea(self) -> int | None:
        if self.pos is None:
            return None
        return SEA_LEVEL - int(self.pos[1])



# ---------------------------------------------------------------------------
# Cave check that combines the biome view with a shallow block probe: a cave
# biome is decisive; otherwise require an actual 2-cell air gap that keeps
# going (a single air cell under a tree must not count).
# ---------------------------------------------------------------------------
def looks_like_cave(env: Environment, probe_name_of,
                    cell=None) -> tuple[bool, str]:
    """Return (is_cave, reason).

    ``probe_name_of(cell)`` must return the block name at a cell (may return
    "" when unknown).
    """
    if env is not None and env.in_cave():
        return True, f"cave biome {env.biome}"
    if env is None or env.pos is None:
        return False, "no position"
    x, y, z = (int(v) for v in (cell or env.pos))
    above = [str(probe_name_of([x, y + 1, z]) or ""),
             str(probe_name_of([x, y + 2, z]) or ""),
             str(probe_name_of([x, y + 3, z]) or "")]
    if env.on_surface() and y >= SEA_LEVEL - 8:
        return False, "open sky (surface cell)"
    airs = sum(1 for n in above if n in ("air", "cave_air", "void_air"))
    if airs >= 2 and y < SEA_LEVEL - 8:
        return True, f"{airs} air cells above while underground"
    return False, "open sky"
