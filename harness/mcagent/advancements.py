"""Member B: Advancement catalogue and progress analysis.

The scoring table lives here as *data*, never inside the system prompt, because
the competition rules are a draft: ``RULES_VERSION`` records which revision the
numbers came from, and every entry carries ``points=None`` until the official
table confirms it.  Updating the rules must be a data edit, not a prompt rewrite.

Advancement IDs follow Minecraft Java 1.21.  The server is the source of truth:
``completed_from_world`` only trusts what the API actually reported.
"""
from __future__ import annotations

RULES_VERSION = "RULES_20261113_draft"
RULES_DATE = "2026-11-13"
DATA_SOURCE = "reference/RULES_20261113_草案.md 附录计分表（草案，未确认）"

# id -> {name, category, difficulty (0-3), points (None = 草案未确认),
#        requires: [advancement ids], items: [所需物品/工具],
#        api_capable: 公开 API 是否具备完成能力}
ADVANCEMENTS = {
    # ---- story ----
    "minecraft:story/root": {
        "name": "Minecraft", "category": "story", "difficulty": 0, "points": None,
        "requires": [], "items": [], "api_capable": True},
    "minecraft:story/mine_stone": {
        "name": "Stone Age", "category": "story", "difficulty": 1, "points": None,
        "requires": ["minecraft:story/root"], "items": ["wooden_pickaxe"],
        "api_capable": True},
    "minecraft:story/upgrade_tools": {
        "name": "Getting an Upgrade", "category": "story", "difficulty": 2, "points": None,
        "requires": ["minecraft:story/mine_stone"], "items": ["stone_pickaxe"],
        "api_capable": True},
    "minecraft:story/smelt_iron": {
        "name": "Acquire Hardware", "category": "story", "difficulty": 2, "points": None,
        "requires": ["minecraft:story/upgrade_tools"], "items": ["furnace", "iron_ore", "fuel"],
        "api_capable": True},
    "minecraft:story/obtain_armor": {
        "name": "Suit Up", "category": "story", "difficulty": 3, "points": None,
        "requires": ["minecraft:story/smelt_iron"], "items": ["iron_chestplate"],
        "api_capable": True},
    "minecraft:story/lava_bucket": {
        "name": "Hot Stuff", "category": "story", "difficulty": 3, "points": None,
        "requires": ["minecraft:story/smelt_iron"], "items": ["bucket", "lava"],
        "api_capable": True},
    "minecraft:story/iron_tools": {
        "name": "Isn't It Iron Pick", "category": "story", "difficulty": 3, "points": None,
        "requires": ["minecraft:story/smelt_iron"], "items": ["iron_pickaxe"],
        "api_capable": True},
    "minecraft:story/mine_diamond": {
        "name": "Diamonds!", "category": "story", "difficulty": 4, "points": None,
        "requires": ["minecraft:story/iron_tools"], "items": ["diamond"],
        "api_capable": False},
    "minecraft:story/enter_the_nether": {
        "name": "We Need to Go Deeper", "category": "story", "difficulty": 4, "points": None,
        "requires": ["minecraft:story/form_obsidian"], "items": ["obsidian", "flint_and_steel"],
        "api_capable": False},
    "minecraft:story/form_obsidian": {
        "name": "Ice Bucket Challenge", "category": "story", "difficulty": 3, "points": None,
        "requires": ["minecraft:story/smelt_iron"], "items": ["bucket", "water", "lava"],
        "api_capable": False},
    "minecraft:story/enchant_item": {
        "name": "Enchanter", "category": "story", "difficulty": 4, "points": None,
        "requires": ["minecraft:story/mine_diamond"], "items": ["enchanting_table", "lapis"],
        "api_capable": False},
    "minecraft:story/enter_the_end": {
        "name": "The End?", "category": "story", "difficulty": 5, "points": None,
        "requires": ["minecraft:story/follow_ender_eye"], "items": ["ender_eye", "stronghold"],
        "api_capable": False},

    # ---- husbandry ----
    "minecraft:husbandry/root": {
        "name": "Husbandry", "category": "husbandry", "difficulty": 0, "points": None,
        "requires": [], "items": [], "api_capable": True},
    "minecraft:husbandry/plant_seed": {
        "name": "A Seedy Place", "category": "husbandry", "difficulty": 1, "points": None,
        "requires": ["minecraft:husbandry/root"], "items": ["seeds", "hoe"],
        "api_capable": True},
    "minecraft:husbandry/breed_animals": {
        "name": "The Parrots and the Bats", "category": "husbandry", "difficulty": 2,
        "points": None, "requires": ["minecraft:husbandry/root"],
        "items": ["wheat", "animals"], "api_capable": True},
    "minecraft:husbandry/tame_animals": {
        "name": "Best Friends Forever", "category": "husbandry", "difficulty": 2, "points": None,
        "requires": ["minecraft:husbandry/root"], "items": ["bones", "wolf"],
        "api_capable": True},
    "minecraft:husbandry/fishy_business": {
        "name": "Fishy Business", "category": "husbandry", "difficulty": 2, "points": None,
        "requires": ["minecraft:husbandry/root"], "items": ["fishing_rod", "water"],
        "api_capable": True},

    # ---- adventure ----
    "minecraft:adventure/root": {
        "name": "Adventure", "category": "adventure", "difficulty": 0, "points": None,
        "requires": [], "items": [], "api_capable": True},
    "minecraft:adventure/kill_a_mob": {
        "name": "Monster Hunter", "category": "adventure", "difficulty": 1, "points": None,
        "requires": ["minecraft:adventure/root"], "items": ["sword"],
        "api_capable": True},
    "minecraft:adventure/sleep_in_bed": {
        "name": "Sweet Dreams", "category": "adventure", "difficulty": 2, "points": None,
        "requires": ["minecraft:adventure/root"], "items": ["bed"],
        "api_capable": True},
    "minecraft:adventure/kill_all_mobs": {
        "name": "Monsters Hunted", "category": "adventure", "difficulty": 5, "points": None,
        "requires": ["minecraft:adventure/kill_a_mob"], "items": ["weapons"],
        "api_capable": False},

    # ---- nether / end ----
    "minecraft:nether/root": {
        "name": "Nether", "category": "nether", "difficulty": 4, "points": None,
        "requires": ["minecraft:story/enter_the_nether"], "items": ["portal"],
        "api_capable": False},
    "minecraft:nether/obtain_blaze_rod": {
        "name": "Into Fire", "category": "nether", "difficulty": 5, "points": None,
        "requires": ["minecraft:nether/root"], "items": ["blaze_rod"],
        "api_capable": False},
    "minecraft:end/root": {
        "name": "The End", "category": "end", "difficulty": 5, "points": None,
        "requires": ["minecraft:story/enter_the_end"], "items": [],
        "api_capable": False},
    "minecraft:end/kill_dragon": {
        "name": "Free the End", "category": "end", "difficulty": 6, "points": None,
        "requires": ["minecraft:end/root"], "items": ["bow", "arrows", "bed"],
        "api_capable": False},
}

# Short-game ids worth pursuing first: reachable on a survival island with the
# public API, no cross-dimension travel.
EARLY_GAME = (
    "minecraft:story/root",
    "minecraft:story/mine_stone",
    "minecraft:story/upgrade_tools",
    "minecraft:story/smelt_iron",
    "minecraft:story/iron_tools",
    "minecraft:husbandry/root",
    "minecraft:husbandry/plant_seed",
    "minecraft:adventure/root",
    "minecraft:adventure/kill_a_mob",
)


def all_ids():
    """Every catalogue id, stable ordering."""
    return tuple(ADVANCEMENTS)


def by_category(category):
    """Ids belonging to one category, in catalogue order."""
    return tuple(aid for aid, meta in ADVANCEMENTS.items() if meta["category"] == category)


def get(advancement_id):
    """Metadata for one id, or None when the server reports an unknown id."""
    return ADVANCEMENTS.get(advancement_id)


def completed_from_world(world):
    """Advancement ids the server reported as completed, as a set.

    Accepts either ``world["advancements"]`` (list of ids, the Runner format) or
    a raw list of dicts to stay tolerant of API variants.
    """
    raw = (world or {}).get("advancements") or []
    out = set()
    for entry in raw:
        if isinstance(entry, str):
            out.add(entry)
        elif isinstance(entry, dict) and entry.get("id"):
            out.add(entry["id"])
    return out


def is_completed(world, advancement_id):
    return advancement_id in completed_from_world(world)


def pending(completed, category=None, api_only=False):
    """Ids not yet completed, optionally filtered by category / API capability."""
    done = set(completed or ())
    result = []
    for aid, meta in ADVANCEMENTS.items():
        if aid in done:
            continue
        if category and meta["category"] != category:
            continue
        if api_only and not meta["api_capable"]:
            continue
        result.append(aid)
    return result


def requirements_met(advancement_id, completed):
    """True when every prerequisite of the id is already completed."""
    meta = ADVANCEMENTS.get(advancement_id)
    if not meta:
        return False
    done = set(completed or ())
    return all(req in done for req in meta["requires"])


def next_targets(completed, counts=None, limit=5):
    """Reachable, not-yet-completed advancements, cheapest first.

    ``counts`` is accepted for future item gating; the current heuristic ranks
    by difficulty and skips entries that are clearly out of API reach.
    """
    done = set(completed or ())
    reachable = [aid for aid in pending(done, api_only=True)
                 if requirements_met(aid, done)]
    reachable.sort(key=lambda aid: (ADVANCEMENTS[aid]["difficulty"], aid))
    return reachable[:limit]


def progress(world, total=None):
    """Completion summary for logs and prompts."""
    done = completed_from_world(world)
    known = done & set(ADVANCEMENTS)
    return {
        "rules_version": RULES_VERSION,
        "completed": len(known),
        "known_total": total or len(ADVANCEMENTS),
        "unknown_ids": sorted(done - set(ADVANCEMENTS)),
        "categories": {cat: len([a for a in known if ADVANCEMENTS[a]["category"] == cat])
                       for cat in {m["category"] for m in ADVANCEMENTS.values()}},
    }


def score(ids, points=None):
    """Sum of configured points for the ids; unknown weights count as zero.

    ``points`` lets a caller inject an official table later without editing this
    module.  The default table is a draft, so the total is an estimate only.
    """
    table = points or {aid: meta.get("points") or 0 for aid, meta in ADVANCEMENTS.items()}
    return sum(table.get(aid, 0) for aid in ids or ())


def rules_metadata():
    """Provenance block that prompts and reports must quote."""
    return {"rules_version": RULES_VERSION, "date": RULES_DATE, "source": DATA_SOURCE,
            "confirmed": False}


def describe_candidates(ids):
    """Compact lines for the planner prompt; no scores unless confirmed."""
    lines = []
    for aid in ids:
        meta = ADVANCEMENTS.get(aid)
        if not meta:
            continue
        lines.append(f"- {aid} ({meta['name']}, {meta['category']}, "
                     f"difficulty {meta['difficulty']})")
    return lines
