"""Member B: Advancement catalogue built from the official scoring table.

Data source: reference/RULES_20261113_草案.md appendix (rules v2 draft).
Points are fixed by difficulty grade: 1=5, 2=15, 3=30, 4=60, 5=100.
The five category root nodes are worth 0 and are listed separately.

``scored`` marks whether an entry can count at all:
  yes         -> counts unconditionally
  conditional -> counts only if the final island has the listed feature
  no          -> never counts (API gap, shared end dragon, random weather)
"""
from __future__ import annotations

RULES_VERSION = "RULES_20261113_draft_v2"
RULES_DATE = "2026-11-13"
DATA_SOURCE = "reference/RULES_20261113_草案.md 附录计分表（草案 v2）"

SCORE_BY_DIFFICULTY = {1: 5, 2: 15, 3: 30, 4: 60, 5: 100}

ROOT_NODES = {
    "minecraft:story/root": "Minecraft",
    "minecraft:nether/root": "Nether",
    "minecraft:end/root": "The End",
    "minecraft:adventure/root": "Adventure",
    "minecraft:husbandry/root": "Husbandry",
}

ADVANCEMENTS = {
    "minecraft:story/cure_zombie_villager": {"name": "Zombie Doctor", "category": "story", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有下界要塞时计分（不出意外，应该是要保证有要塞的）"},
    "minecraft:story/enter_the_end": {"name": "The End?", "category": "story", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:story/follow_ender_eye": {"name": "Eye Spy", "category": "story", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:story/shiny_gear": {"name": "Cover Me with Diamonds", "category": "story", "difficulty": 4, "points": 60, "scored": "yes", "condition": "计分"},
    "minecraft:story/enchant_item": {"name": "Enchanter", "category": "story", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:story/enter_the_nether": {"name": "We Need to Go Deeper", "category": "story", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:story/deflect_arrow": {"name": "Not Today, Thank You", "category": "story", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:story/form_obsidian": {"name": "Ice Bucket Challenge", "category": "story", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:story/lava_bucket": {"name": "Hot Stuff", "category": "story", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:story/mine_diamond": {"name": "Diamonds!", "category": "story", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:story/iron_tools": {"name": "Isn't It Iron Pick", "category": "story", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:story/mine_stone": {"name": "Stone Age", "category": "story", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:story/obtain_armor": {"name": "Suit Up", "category": "story", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:story/smelt_iron": {"name": "Acquire Hardware", "category": "story", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:story/upgrade_tools": {"name": "Getting an Upgrade", "category": "story", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:nether/all_effects": {"name": "How Did We Get Here?", "category": "nether", "difficulty": 5, "points": 100, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:nether/all_potions": {"name": "A Furious Cocktail", "category": "nether", "difficulty": 5, "points": 100, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:nether/create_full_beacon": {"name": "Beaconator", "category": "nether", "difficulty": 5, "points": 100, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:nether/netherite_armor": {"name": "Cover Me in Debris", "category": "nether", "difficulty": 5, "points": 100, "scored": "conditional", "condition": "岛上有堡垒遗迹时计分"},
    "minecraft:nether/summon_wither": {"name": "Withering Heights", "category": "nether", "difficulty": 5, "points": 100, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:nether/uneasy_alliance": {"name": "Uneasy Alliance", "category": "nether", "difficulty": 5, "points": 100, "scored": "yes", "condition": "计分"},
    "minecraft:nether/create_beacon": {"name": "Bring Home the Beacon", "category": "nether", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:nether/fast_travel": {"name": "Subspace Bubble", "category": "nether", "difficulty": 4, "points": 0, "scored": "no", "condition": "如果岛不够大就不计分"},
    "minecraft:nether/get_wither_skull": {"name": "Spooky Scary Skeleton", "category": "nether", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:nether/obtain_ancient_debris": {"name": "Hidden in the Depths", "category": "nether", "difficulty": 4, "points": 60, "scored": "yes", "condition": "计分"},
    "minecraft:nether/ride_strider_in_overworld_lava": {"name": "Feels Like Home", "category": "nether", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有主世界 50 格以上的岩浆湖时计分"},
    "minecraft:nether/charge_respawn_anchor": {"name": "Not Quite 'Nine' Lives", "category": "nether", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:nether/explore_nether": {"name": "Hot Tourist Destinations", "category": "nether", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有下界五种群系都在时计分"},
    "minecraft:nether/find_bastion": {"name": "Those Were the Days", "category": "nether", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有堡垒遗迹时计分"},
    "minecraft:nether/find_fortress": {"name": "A Terrible Fortress", "category": "nether", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:nether/loot_bastion": {"name": "War Pigs", "category": "nether", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有堡垒遗迹时计分"},
    "minecraft:nether/obtain_blaze_rod": {"name": "Into Fire", "category": "nether", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:nether/return_to_sender": {"name": "Return to Sender", "category": "nether", "difficulty": 3, "points": 0, "scored": "yes", "condition": "按目前API无法完成"},
    "minecraft:nether/ride_strider": {"name": "This Boat Has Legs", "category": "nether", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:nether/brew_potion": {"name": "Local Brewery", "category": "nether", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有下界要塞时计分"},
    "minecraft:nether/obtain_crying_obsidian": {"name": "Who is Cutting Onions?", "category": "nether", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:nether/distract_piglin": {"name": "Oh Shiny", "category": "nether", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:end/elytra": {"name": "Sky's the Limit", "category": "end", "difficulty": 4, "points": 60, "scored": "yes", "condition": "计分"},
    "minecraft:end/find_end_city": {"name": "The City at the End of the Game", "category": "end", "difficulty": 4, "points": 60, "scored": "yes", "condition": "计分"},
    "minecraft:end/kill_dragon": {"name": "Free the End", "category": "end", "difficulty": 4, "points": 0, "scored": "no", "condition": "不计分，按照规则没有末影龙的存在"},
    "minecraft:end/levitate": {"name": "Great View From Up Here", "category": "end", "difficulty": 4, "points": 60, "scored": "yes", "condition": "计分"},
    "minecraft:end/respawn_dragon": {"name": "The End... Again...", "category": "end", "difficulty": 4, "points": 0, "scored": "no", "condition": "不计分"},
    "minecraft:end/dragon_breath": {"name": "You Need a Mint", "category": "end", "difficulty": 3, "points": 0, "scored": "no", "condition": "不计分"},
    "minecraft:end/dragon_egg": {"name": "The Next Generation", "category": "end", "difficulty": 3, "points": 0, "scored": "no", "condition": "不计分"},
    "minecraft:end/enter_end_gateway": {"name": "Remote Getaway", "category": "end", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/adventuring_time": {"name": "Adventuring Time", "category": "adventure", "difficulty": 5, "points": 0, "scored": "no", "condition": "不计分：54 个群系，岛上不够"},
    "minecraft:adventure/arbalistic": {"name": "Arbalistic", "category": "adventure", "difficulty": 5, "points": 100, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/kill_all_mobs": {"name": "Monsters Hunted", "category": "adventure", "difficulty": 5, "points": 0, "scored": "yes", "condition": "岛上做不到"},
    "minecraft:adventure/trim_with_all_exclusive_armor_patterns": {"name": "Smithing with Style", "category": "adventure", "difficulty": 5, "points": 0, "scored": "no", "condition": "不计分：要林地府邸、远古城市、海底神殿、末地城等"},
    "minecraft:adventure/very_very_frightening": {"name": "Very Very Frightening", "category": "adventure", "difficulty": 5, "points": 0, "scored": "no", "condition": "不计分：依赖雷暴，天气随机"},
    "minecraft:adventure/blowback": {"name": "Blowback", "category": "adventure", "difficulty": 4, "points": 0, "scored": "no", "condition": "不计分：API 缺反弹动作"},
    "minecraft:adventure/fall_from_world_height": {"name": "Caves & Cliffs", "category": "adventure", "difficulty": 4, "points": 0, "scored": "no", "condition": "不计分：缺跳跃控制；虚空岛底下没有地面"},
    "minecraft:adventure/hero_of_the_village": {"name": "Hero of the Village", "category": "adventure", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有村庄（交易、铁傀儡、袭击）时计分"},
    "minecraft:adventure/lightning_rod_with_villager_no_fire": {"name": "Surge Protector", "category": "adventure", "difficulty": 4, "points": 0, "scored": "no", "condition": "不计分：依赖雷暴，天气随机"},
    "minecraft:adventure/overoverkill": {"name": "Over-Overkill", "category": "adventure", "difficulty": 4, "points": 0, "scored": "no", "condition": "不计分：缺落地攻击；重锤核心来自不祥宝库"},
    "minecraft:adventure/revaulting": {"name": "Revaulting", "category": "adventure", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有试炼密室时计分"},
    "minecraft:adventure/spear_many_mobs": {"name": "Mob Kabob", "category": "adventure", "difficulty": 4, "points": 0, "scored": "no", "condition": "不计分：API 缺长矛冲锋"},
    "minecraft:adventure/spyglass_at_dragon": {"name": "Is It a Plane?", "category": "adventure", "difficulty": 4, "points": 0, "scored": "no", "condition": "不计分：龙赛前已被杀"},
    "minecraft:adventure/throw_trident": {"name": "A Throwaway Joke", "category": "adventure", "difficulty": 4, "points": 60, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/totem_of_undying": {"name": "Postmortal", "category": "adventure", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有村庄（交易、铁傀儡、袭击）时计分"},
    "minecraft:adventure/trade_at_world_height": {"name": "Star Trader", "category": "adventure", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有村庄（交易、铁傀儡、袭击）时计分"},
    "minecraft:adventure/two_birds_one_arrow": {"name": "Two Birds, One Arrow", "category": "adventure", "difficulty": 4, "points": 60, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/craft_decorated_pot_using_only_sherds": {"name": "Careful Restoration", "category": "adventure", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有可疑沙砾/沙子（沙漠井、沙漠神殿、海底废墟、古迹废墟）时计分"},
    "minecraft:adventure/heart_transplanter": {"name": "Heart Transplanter", "category": "adventure", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有苍白之园（嘎枝之心）时计分"},
    "minecraft:adventure/kill_mob_near_sculk_catalyst": {"name": "It Spreads", "category": "adventure", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有深暗之域（幽匿感测体/催发体）时计分"},
    "minecraft:adventure/play_jukebox_in_meadows": {"name": "Sound of Music", "category": "adventure", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有草甸时计分"},
    "minecraft:adventure/sniper_duel": {"name": "Sniper Duel", "category": "adventure", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/summon_iron_golem": {"name": "Hired Help", "category": "adventure", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/trim_with_any_armor_pattern": {"name": "Crafting a New Look", "category": "adventure", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/under_lock_and_key": {"name": "Under Lock and Key", "category": "adventure", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有试炼密室时计分"},
    "minecraft:adventure/voluntary_exile": {"name": "Voluntary Exile", "category": "adventure", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/who_needs_rockets": {"name": "Who Needs Rockets?", "category": "adventure", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有试炼密室时计分"},
    "minecraft:adventure/avoid_vibration": {"name": "Sneak 100", "category": "adventure", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有深暗之域（幽匿感测体/催发体）时计分"},
    "minecraft:adventure/brush_armadillo": {"name": "Isn't It Scute?", "category": "adventure", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有热带草原/恶地（犰狳）时计分"},
    "minecraft:adventure/bullseye": {"name": "Bullseye", "category": "adventure", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/crafters_crafting_crafters": {"name": "Crafters Crafting Crafters", "category": "adventure", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/honey_block_slide": {"name": "Sticky Situation", "category": "adventure", "difficulty": 2, "points": 0, "scored": "no", "condition": "不计分：缺跳跃控制，待复测"},
    "minecraft:adventure/lighten_up": {"name": "Lighten Up", "category": "adventure", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有试炼密室时计分"},
    "minecraft:adventure/minecraft_trials_edition": {"name": "Minecraft: Trial(s) Edition", "category": "adventure", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有试炼密室时计分"},
    "minecraft:adventure/ol_betsy": {"name": "Ol' Betsy", "category": "adventure", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/read_power_of_chiseled_bookshelf": {"name": "The Power of Books", "category": "adventure", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/salvage_sherd": {"name": "Respecting the Remnants", "category": "adventure", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有可疑沙砾/沙子（沙漠井、沙漠神殿、海底废墟、古迹废墟）时计分"},
    "minecraft:adventure/spyglass_at_ghast": {"name": "Is It a Balloon?", "category": "adventure", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/spyglass_at_parrot": {"name": "Is It a Bird?", "category": "adventure", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有丛林（鹦鹉）时计分"},
    "minecraft:adventure/trade": {"name": "What a Deal!", "category": "adventure", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有村庄（交易、铁傀儡、袭击）时计分"},
    "minecraft:adventure/use_lodestone": {"name": "Country Lode, Take Me Home", "category": "adventure", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/walk_on_powder_snow_with_leather_boots": {"name": "Light as a Rabbit", "category": "adventure", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有细雪（雪坡/雪林）时计分"},
    "minecraft:adventure/whos_the_pillager_now": {"name": "Who's the Pillager Now?", "category": "adventure", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/kill_a_mob": {"name": "Monster Hunter", "category": "adventure", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/shoot_arrow": {"name": "Take Aim", "category": "adventure", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:adventure/sleep_in_bed": {"name": "Sweet Dreams", "category": "adventure", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:husbandry/balanced_diet": {"name": "A Balanced Diet", "category": "husbandry", "difficulty": 5, "points": 0, "scored": "no", "condition": "不计分：附魔金苹果、热带鱼等，岛上凑不齐"},
    "minecraft:husbandry/bred_all_animals": {"name": "Two by Two", "category": "husbandry", "difficulty": 5, "points": 0, "scored": "no", "condition": "不计分：骆驼、熊猫、哞菇等多群系"},
    "minecraft:husbandry/complete_catalogue": {"name": "A Complete Catalogue", "category": "husbandry", "difficulty": 5, "points": 0, "scored": "no", "condition": "不计分：11 种猫"},
    "minecraft:husbandry/whole_pack": {"name": "The Whole Pack", "category": "husbandry", "difficulty": 5, "points": 0, "scored": "no", "condition": "不计分：9 种狼要 9 种群系"},
    "minecraft:husbandry/feed_snifflet": {"name": "Little Sniffs", "category": "husbandry", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有暖水海底废墟（嗅探兽蛋）时计分"},
    "minecraft:husbandry/froglights": {"name": "With Our Powers Combined!", "category": "husbandry", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有冷/温/暖三种群系都在（三种青蛙）时计分"},
    "minecraft:husbandry/leash_all_frog_variants": {"name": "When the Squad Hops into Town", "category": "husbandry", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有冷/温/暖三种群系都在（三种青蛙）时计分"},
    "minecraft:husbandry/obtain_netherite_hoe": {"name": "Serious Dedication", "category": "husbandry", "difficulty": 4, "points": 60, "scored": "conditional", "condition": "岛上有堡垒遗迹时计分"},
    "minecraft:husbandry/allay_deliver_cake_to_note_block": {"name": "Birthday Song", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有掠夺者前哨站（悦灵）时计分"},
    "minecraft:husbandry/allay_deliver_item_to_player": {"name": "You've Got a Friend in Me", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有掠夺者前哨站（悦灵）时计分"},
    "minecraft:husbandry/axolotl_in_a_bucket": {"name": "The Cutest Predator", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有繁茂洞穴（美西螈）时计分"},
    "minecraft:husbandry/kill_axolotl_target": {"name": "The Healing Power of Friendship!", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有繁茂洞穴（美西螈）时计分"},
    "minecraft:husbandry/make_a_sign_glow": {"name": "Glow and Behold!", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "yes", "condition": "计分"},
    "minecraft:husbandry/obtain_sniffer_egg": {"name": "Smells Interesting", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有暖水海底废墟（嗅探兽蛋）时计分"},
    "minecraft:husbandry/plant_any_sniffer_seed": {"name": "Planting the Past", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有暖水海底废墟（嗅探兽蛋）时计分"},
    "minecraft:husbandry/remove_wolf_armor": {"name": "Shear Brilliance", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有热带草原/恶地（犰狳）时计分"},
    "minecraft:husbandry/repair_wolf_armor": {"name": "Good as New", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有热带草原/恶地（犰狳）时计分"},
    "minecraft:husbandry/ride_a_boat_with_a_goat": {"name": "Whatever Floats Your Goat!", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有山地（山羊）时计分"},
    "minecraft:husbandry/silk_touch_nest": {"name": "Total Beelocation", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有蜂巢（花林/平原/草甸的蜂巢）时计分"},
    "minecraft:husbandry/tadpole_in_a_bucket": {"name": "Bukkit Bukkit", "category": "husbandry", "difficulty": 3, "points": 30, "scored": "conditional", "condition": "岛上有沼泽/红树林沼泽（青蛙、史莱姆）时计分"},
    "minecraft:husbandry/fishy_business": {"name": "Fishy Business", "category": "husbandry", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:husbandry/place_dried_ghast_in_water": {"name": "Stay Hydrated!", "category": "husbandry", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有灵魂沙峡谷（下界化石里的失水恶魂）时计分"},
    "minecraft:husbandry/safely_harvest_honey": {"name": "Bee Our Guest", "category": "husbandry", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有蜂巢（花林/平原/草甸的蜂巢）时计分"},
    "minecraft:husbandry/tactical_fishing": {"name": "Tactical Fishing", "category": "husbandry", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:husbandry/tame_an_animal": {"name": "Best Friends Forever", "category": "husbandry", "difficulty": 2, "points": 15, "scored": "yes", "condition": "计分"},
    "minecraft:husbandry/wax_on": {"name": "Wax On", "category": "husbandry", "difficulty": 2, "points": 15, "scored": "conditional", "condition": "岛上有蜂巢（花林/平原/草甸的蜂巢）时计分"},
    "minecraft:husbandry/breed_an_animal": {"name": "The Parrots and the Bats", "category": "husbandry", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:husbandry/plant_seed": {"name": "A Seedy Place", "category": "husbandry", "difficulty": 1, "points": 5, "scored": "yes", "condition": "计分"},
    "minecraft:husbandry/wax_off": {"name": "Wax Off", "category": "husbandry", "difficulty": 1, "points": 5, "scored": "conditional", "condition": "岛上有蜂巢（花林/平原/草甸的蜂巢）时计分"},
}

PREREQUISITES = {
    "minecraft:story/mine_stone": ['minecraft:story/root'],
    "minecraft:story/upgrade_tools": ['minecraft:story/mine_stone'],
    "minecraft:story/smelt_iron": ['minecraft:story/upgrade_tools'],
    "minecraft:story/obtain_armor": ['minecraft:story/smelt_iron'],
    "minecraft:story/iron_tools": ['minecraft:story/smelt_iron'],
    "minecraft:story/lava_bucket": ['minecraft:story/smelt_iron'],
    "minecraft:story/form_obsidian": ['minecraft:story/lava_bucket'],
    "minecraft:story/enter_the_nether": ['minecraft:story/form_obsidian'],
    "minecraft:story/mine_diamond": ['minecraft:story/iron_tools'],
    "minecraft:story/shiny_gear": ['minecraft:story/mine_diamond'],
    "minecraft:story/enchant_item": ['minecraft:story/mine_diamond'],
    "minecraft:nether/root": ['minecraft:story/enter_the_nether'],
    "minecraft:end/root": ['minecraft:story/enter_the_nether'],
    "minecraft:adventure/kill_a_mob": ['minecraft:adventure/root'],
    "minecraft:husbandry/plant_seed": ['minecraft:husbandry/root'],
    "minecraft:husbandry/breed_an_animal": ['minecraft:husbandry/root'],
}

def all_ids():
    """Every catalogue id, stable ordering."""
    return tuple(ADVANCEMENTS)


def by_category(category):
    return tuple(aid for aid, meta in ADVANCEMENTS.items() if meta["category"] == category)


def scored_ids():
    """Ids that can contribute points at all (yes or conditional)."""
    return tuple(aid for aid, meta in ADVANCEMENTS.items() if meta["scored"] != "no")


def get(advancement_id):
    return ADVANCEMENTS.get(advancement_id)


COMPLETED_QUERY = {"status": "completed", "include_recipes": False}


def completed_from_result(result):
    """Return None when the server has not supplied a usable progress snapshot."""
    if not isinstance(result, dict) or result.get("ready") is False:
        return None
    entries = result.get("advancements")
    if not isinstance(entries, list):
        return None
    return [entry["id"] for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
            and entry.get("status", "completed") == "completed"]


def completed_from_world(world):
    """Advancement ids the server reported as completed, as a set."""
    raw = (world or {}).get("advancements") or []
    out = set()
    for entry in raw:
        if isinstance(entry, str):
            out.add(entry)
        elif isinstance(entry, dict) and entry.get("id"):
            out.add(entry["id"])
    return out


def requirements_met(advancement_id, completed):
    done = set(completed or ())
    return all(req in done for req in PREREQUISITES.get(advancement_id, ()))


def pending(completed, category=None, scored_only=False):
    done = set(completed or ())
    result = []
    for aid, meta in ADVANCEMENTS.items():
        if aid in done:
            continue
        if category and meta["category"] != category:
            continue
        if scored_only and meta["scored"] == "no":
            continue
        result.append(aid)
    return result


def next_targets(completed, limit=5, include_conditional=True):
    """Reachable entries that still score, most valuable first."""
    done = set(completed or ())
    out = []
    for aid in pending(done):
        meta = ADVANCEMENTS[aid]
        if meta["scored"] == "no":
            continue
        if meta["scored"] == "conditional" and not include_conditional:
            continue
        if not requirements_met(aid, done):
            continue
        out.append(aid)
    out.sort(key=lambda aid: (-ADVANCEMENTS[aid]["points"], aid))
    return out[:limit]


def score(ids, points=None):
    """Sum of points for the given ids; unknown ids count as zero."""
    table = points or {aid: meta["points"] for aid, meta in ADVANCEMENTS.items()}
    return sum(table.get(aid, 0) for aid in ids or ())


def unclaimed_points(completed):
    """Scoring points still obtainable."""
    done = set(completed or ())
    return sum(meta["points"] for aid, meta in ADVANCEMENTS.items()
               if meta["scored"] != "no" and aid not in done)


def progress(world):
    done = completed_from_world(world)
    known = done & set(ADVANCEMENTS)
    return {
        "rules_version": RULES_VERSION,
        "completed": len(known),
        "known_total": len(ADVANCEMENTS),
        "points": score(known),
        "unknown_ids": sorted(done - set(ADVANCEMENTS)),
        "categories": {c: len([a for a in known if ADVANCEMENTS[a]["category"] == c])
                       for c in ("story", "nether", "end", "adventure", "husbandry")},
    }


def rules_metadata():
    return {"rules_version": RULES_VERSION, "date": RULES_DATE, "source": DATA_SOURCE,
            "confirmed": False, "score_by_difficulty": dict(SCORE_BY_DIFFICULTY)}


def describe_candidates(ids, with_points=True):
    """Compact lines for the planner prompt."""
    lines = []
    for aid in ids:
        meta = ADVANCEMENTS.get(aid)
        if not meta:
            continue
        pts = f" {meta['points']}分" if with_points and meta["points"] else ""
        flat = "" if meta["scored"] == "yes" else f" [{meta['scored']}]"
        lines.append(f"- {aid} ({meta['name']}, {meta['category']}, 难度{meta['difficulty']}{pts}){flat}")
    return lines
