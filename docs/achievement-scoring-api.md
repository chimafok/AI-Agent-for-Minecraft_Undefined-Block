# 成就分數、觸發條件與 API

分數與條件以官方 `mc-agent-api` 初賽規則草案 v2 為依據。Bot 難度反映材料、地形、動作、等待時間及失敗代價。場內流程見 [成就任務線](achievement-route.md)，程式採用的進度 ID 與分值見 [score_v2.json](../mc_harness/score_v2.json)。

## 官方計分分佈

| 草案難度 | 單項分值 | 固定計分 | 條件計分 | 不計分 |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 5 | 11 項／55 | 1 項／5 | 0 項 |
| 2 | 15 | 15 項／225 | 12 項／180 | 1 項 |
| 3 | 30 | 10 項／300 | 22 項／660 | 3 項 |
| 4 | 60 | 7 項／420 | 14 項／840 | 9 項 |
| 5 | 100 | 2 項／200 | 5 項／500 | 8 項 |
| 合計 |  | 45 項／1,200 | 54 項／2,185 | 21 項 |

120 項中固定計分的難度 1–2 有 26 項、合計 280 原始分。五個根節點為 0 分，3,385 是所有條件都成立時的草案上限。最終表確認後，在 `run` 後以 `--conditional 進度ID` 逐項啟用條件分。程式接受 `score_v2.json` 內 `条件` 欄位有值的成就 ID。 [計分規則](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L30-L69) · [草案計分表](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L121-L268)

## 鐵器主線與短支線

| 成就 | 官方難度／分數 | Bot 難度及觸發條件 |
| --- | ---: | --- |
| 取得圓石 | 1／5 | 低。木鎬挖石，確認得到圓石。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L140) |
| 石鎬 | 1／5 | 低。用圓石和木棍做石鎬。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L143) |
| 鐵錠 | 1／5 | 低至中。石鎬挖粗鐵，備燃料，熔爐取出鐵錠。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L142) |
| 鐵鎬 | 1／5 | 低。累計 3 鐵錠做鐵鎬。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L139) |
| 鐵甲 | 1／5 | 低。另用 4 鐵錠做鐵靴，任一件鐵甲入背包即可。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L141) |
| 睡床 | 1／5 | 低。附近有床或有羊毛可做床，入夜且周圍安全時睡。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L234) |
| 播種 | 1／5 | 低。用鋤頭翻土，再手持種子右鍵耕地。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L267) |
| 繁殖 | 1／5 | 低至中。找到一對同種可繁殖生物，備兩份正確食物。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L266) |
| 釣魚 | 2／15 | 中。就近自然水域且有魚竿，需真的釣到魚。垃圾和寶物不算。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L260) |
| 擊殺敵怪 | 1／5 | 中。武器、食物和退路就緒才打單隻可控敵怪。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L232) |
| 桶裝活魚 | 2／15 | 低至中。空桶加附近可裝桶活魚，留在容易上岸的水域。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L263) |
| 岩漿桶 | 2／15 | 中。從安全站位對岩漿源使用空桶。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L137) |

鐵器階段按鐵鎬（3 錠）、盾牌（1 錠）、鐵靴（4 錠）、兩個桶（6 錠）的順序合成。做完兩個桶後背包要有至少 2 個鐵錠，才進入鑽石階段。從零準備至少需 16 個鐵錠，木石到鐵器階段預計觸發五項共 25 分。睡床、播種、繁殖、釣魚、擊殺和桶裝魚可在適用階段順手完成。主線的黑曜石採集接在第 6 步的青金石前置之後。 [方塊及生物互動](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L426-L459) · [原版釣魚觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/husbandry/fishy_business.json) · [原版鐵甲觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/story/obtain_armor.json)

## 鑽石主線與主世界成就

| 成就 | 官方難度／分數 | Bot 難度及觸發條件 |
| --- | ---: | --- |
| 取得鑽石 | 2／15 | 中。取得一顆鑽石即可。自行挖需鐵鎬，優先沿已探明的礦脈或安全礦道。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L138) |
| 取得鑽石甲 | 4／60 | 中。官方成就由任一件鑽石甲進背包觸發。任務線要求做齊並穿上四件鑽石甲，背包也要有至少 2 顆鑽石，才算完成裝備階段。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L132) |
| 取得黑曜石 | 2／15 | 中。黑曜石要進背包。已有戰利品可直接確認，自行開採需鑽石鎬。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L136) |
| 完成附魔 | 3／30 | 中。準備附魔台、可附魔物品、青金石和足夠經驗，實際附魔一次。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L133) |
| 盾擋飛行物 | 2／15 | 中。盾確實擋到一次飛行物才算，設好掩體和撤退路徑。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L135) |
| 弓箭命中 | 1／5 | 中。要讓弓箭命中且傷到合格實體。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L233) |
| 馴服動物 | 2／15 | 低至中。有骨頭和已看見的狼時可做，材料用完就延後。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L264) |
| 完成村民交易 | 2／15（條件） | 低至中。最終表有計分，有可到達村民且負擔得起一筆交易。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L228) |
| 螢光告示牌 | 3／30 | 低至中。已有螢光墨囊時，用在可近距離操作且已有文字的告示牌。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L252) |

鑽石主線先做鑽石鎬（3 顆），再做鑽石劍（2 顆）及全套鑽石甲（24 顆）。穿齊後只檢查背包是否有至少 2 顆鑽石，先前取得的也算。從零合成並保留這個數量，合計至少需 31 顆鑽石。首次回程後若做附魔台，可用這兩顆鑽石與建門後保留的 4 塊黑曜石，另備 1 本書。 [原版鑽石甲觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/story/shiny_gear.json) · [原版黑曜石觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/story/form_obsidian.json) · [附魔台操作](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L665-L695)

## 第 6 步　青金石、岩漿桶與黑曜石

- **青金石前置。** 先用 `/dig` 挖掉一塊 `lapis_ore` 或 `deepslate_lapis_ore`，再確認背包有 `lapis_lazuli`。Bot 分開保存第 6 步的開採證據和檢查背包庫存，青金石用於後續附魔。

- **岩漿桶。** 對岩漿源用 `/interact` 和空桶，確認背包收到 `lava_bucket`，再對可放置的原位倒回，確認取回空桶。成就 ID 是 `minecraft:story/lava_bucket`。 [取放液體 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L449-L455) · [原版觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/story/lava_bucket.json)

- **黑曜石。** 取水並讓水流接觸岩漿源。確認方塊已變成黑曜石，用鑽石鎬挖取並拾取 14 塊，10 塊建下界門，4 塊合成附魔台。成就 `minecraft:story/form_obsidian` 在首次取得黑曜石時觸發。 [Minecraft 黑曜石說明](https://www.minecraft.net/en-us/article/block-week-obsidian) · [挖掘 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L394-L409) · [原版觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/story/form_obsidian.json)

- **順序可互換。** 主線從地下選可安全操作的岩漿源。先造黑曜石且岩漿桶尚未完成時，保留至少一格可安全舀取的岩漿源。詳細站位和取水流程見 [成就任務線](achievement-route.md)。

## 第 7 步　首次往返下界

進入下界值 30 分。用普通黑曜石搭門、以打火石點門並實際穿過。進門前記下主世界門，切到下界後記下下界門，再用下界門座標確認首次回程。兩側紀錄各包含維度、X、Y、Z。 [主世界計分](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L125-L143) · [打火石 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L512-L518)

<a name="stage-8"></a>

## 第 8 步　首次回程後的成就排序

| 項目 | 進度 ID | 原始分 | 操作及核對 |
| --- | --- | ---: | --- |
| 首次附魔 | `minecraft:story/enchant_item` | 30 | `/window/act` 一次提交放入物品與青金石、選擇方案、取回物品。Bot 優先附魔未附魔的鑽石鎬，並按附魔台回報補足經驗。 |
| 播種 | `minecraft:husbandry/plant_seed` | 5 | 用 `/interact` 持鋤頭翻土，再持小麥種子對空耕地播種。已有可用耕地時直接播種。 |
| 釣魚 | `minecraft:husbandry/fishy_business` | 15 | 在安全岸邊以 `/use_item` 使用魚竿，核對釣獲鱈魚、鮭魚、河豚或熱帶魚。 |
| 睡床 | `minecraft:adventure/sleep_in_bed` | 5 | 白天可準備床，夜間以 `/interact` 入睡。收到 `slept` 後，確認睡眠狀態再安排起床。 |
| 繁殖 | `minecraft:husbandry/breed_an_animal` | 5 | 對一對同種動物分別用 `/interact` 餵食。牛與羊用小麥，豬用胡蘿蔔，雞用小麥種子。 |
| 桶裝魚（順路） | `minecraft:husbandry/tactical_fishing` | 15 | 從安全站位手持水桶對可裝的活魚使用 `/interact`。此項獨立計分。 |

前五項合計 60 分，也是 `--unavailable-achievement '進度ID=已核實原因'` 接受的 ID。場次限制只作用於第 8 步的必做清單。沿途已完成的成就以 `/advancements` 結果核對，計分仍取決於場次時間窗。轉進條件與卡關紀錄見 [第 8 步流程](achievement-route.md#stage-8)。附魔與互動介面見 [附魔台操作](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L665-L695) · [方塊及生物互動](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L426-L459)。

## 第 9 步　第二次下界採礦與開箱

用原門進入下界，沿用礦物搜尋、採掘和拾取。需要模板時找堡壘遺跡，透過 `window/view` 讀箱子，再用 `window/act` 從 `container` 取用符合需求的物品。下界材料達到護甲目標後由原門返回。

<a name="second-nether-scoring"></a>
## 第二趟下界成就

以下是新版任務線的 13 項目標。固定 5 項共 125 原始分，條件 8 項共 370 原始分。首次進入下界另有 30 固定分。條件分按該場公布的清單使用 `--conditional` 啟用。全套獄髓護甲仍是任務線的終點。[專案計分表](../mc_harness/score_v2.json)

| 成就 | 進度 ID | 原始分 | 計分條件與觸發 |
| --- | --- | ---: | --- |
| 取得遠古殘骸 | `minecraft:nether/obtain_ancient_debris` | 60 | 固定。以鑽石鎬或更高等級的鎬挖取並拾取。 |
| 取得全套獄髓護甲 | `minecraft:nether/netherite_armor` | 100 | 有堡壘遺跡。用鍛造台升級四件鑽石護甲，回主世界也可完成。 |
| 取得哭泣的黑曜石 | `minecraft:nether/obtain_crying_obsidian` | 15 | 固定。採掘、開箱或交換後入包，兩個維度的取得結果共用。 |
| 用金錠轉移豬布林注意 | `minecraft:nether/distract_piglin` | 5 | 固定。對能安全接近的豬布林使用金錠。 |
| 充滿重生錨 | `minecraft:nether/charge_respawn_anchor` | 30 | 固定。在下界用螢石充至 4 格。 |
| 取得凋零骷髏頭顱 | `minecraft:nether/get_wither_skull` | 60 | 有下界要塞。擊殺凋零骷髏後確認掉落並拾取。 |
| 探索五種下界生態域 | `minecraft:nether/explore_nether` | 30 | 地圖包含五種下界生態域。記錄沿途所在的生態域，以伺服器進度確認。 |
| 找到堡壘遺跡 | `minecraft:nether/find_bastion` | 30 | 有堡壘遺跡。安全抵達後檢查伺服器進度。 |
| 搜刮堡壘遺跡的箱子 | `minecraft:nether/loot_bastion` | 30 | 有堡壘遺跡。沿寶箱回訪流程開啟遺跡箱，再核對成就。 |
| 找到下界要塞 | `minecraft:nether/find_fortress` | 30 | 有下界要塞。安全抵達後檢查伺服器進度。 |
| 取得烈焰棒 | `minecraft:nether/obtain_blaze_rod` | 30 | 有下界要塞。擊殺烈焰人並拾取掉落物。 |
| 取得獄髓鋤 | `minecraft:husbandry/obtain_netherite_hoe` | 60 | 有堡壘遺跡。護甲所需原料備齊後，用剩餘獄髓材料升級鑽石鋤。 |
| 用望遠鏡看惡魂 | `minecraft:adventure/spyglass_at_ghast` | 15 | 固定。有望遠鏡時，對安全可觀察的惡魂使用。 |

## API 操作與結果

| 目標 | API 操作 | 核對方式 |
| --- | --- | --- |
| 開箱取物 | 對已核對的箱子座標執行 `window/view`。用 `window/act` 的 `take` 從 `container` 取物。 | 刷新背包確認入包數量。堡壘開箱成就以伺服器進度為準。 |
| 記錄下界生態域 | 讀取 `status` 的 `biome`。 | 記錄實際到過的生態域並核對成就。 |
| 用望遠鏡觀察 | 對惡魂實體 ID 執行 `use_item`。 | 核對伺服器成就。 |
| 沿原門返回 | 在安全站位穿過已記錄的門。 | 從 `status` 核對目前維度與實際落點。 |
| 鍛造獄髓護甲 | 用 `window/act` 將模板、鑽石護甲及獄髓錠放入 `template`、`base` 和 `addition`，再從 `output` 領取。 | 以背包增量核對每件產物，用伺服器進度確認全套護甲。 |

## 成功判斷

動作回傳成功只確認該動作。Bot 以 `/advancements` 回報的 `id` 和 `status: completed` 確認已完成的成就。登記原始分還要求該項已啟用計分，且 `completed_at` 落在場次起止時間內。同一成就在一個場次只記一次。若回報暫缺，先更新觀察並保留待確認狀態。裁判以伺服器紀錄為準。 [進度 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L348-L354) · [計分規則](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L38-L69)
