# 成就分數、觸發條件與 API

本頁以官方 `mc-agent-api` 的初賽規則草案 v2 為依據。各列的 Bot 難度是依材料、地形、動作、等待時間及失敗代價作出的規劃評估，須用賽前測試校正。

## 官方計分分佈

| 草案難度 | 單項分值 | 固定計分 | 條件計分 | 不計分 |
| ---: | ---: | ---: | ---: | ---: |
| 1 | 5 | 11 項／55 | 1 項／5 | 0 項 |
| 2 | 15 | 15 項／225 | 12 項／180 | 1 項 |
| 3 | 30 | 10 項／300 | 22 項／660 | 3 項 |
| 4 | 60 | 7 項／420 | 14 項／840 | 9 項 |
| 5 | 100 | 2 項／200 | 5 項／500 | 8 項 |
| 合計 |  | 45 項／1,200 | 54 項／2,185 | 21 項 |

120 項中固定計分的難度 1–2 有 26 項、合計 280 原始分。固定計分表示草案給分，完成仍取決於材料、地形和 API。五個根節點為 0 分，條件項待最終表確認。3,385 是所有條件都成立時的表面上限。 [計分規則](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L30-L69) · [草案計分表](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L121-L268)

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

鐵器階段按鐵鎬（3 錠）、盾牌（1 錠）、鐵靴（4 錠）、兩個桶（6 錠）的順序合成。做完兩個桶後背包要有至少 2 個鐵錠，才進入鑽石階段。從零準備至少需 16 個鐵錠，木石到鐵器階段預計觸發五項共 25 分。表內睡床、播種、繁殖、釣魚、擊殺和桶裝魚，主線途中條件合適即可順手做，完成後接回主線。岩漿桶與造黑曜石也可沿途完成，兩項可交換順序，裝備達標後優先補做尚未完成的項目。 [方塊及生物互動](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L426-L459) · [原版釣魚觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/husbandry/fishy_business.json) · [原版鐵甲觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/story/obtain_armor.json)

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

## 第 6 步　岩漿桶與黑曜石

- **岩漿桶。** 對岩漿源用 `/interact` 和空桶，確認背包收到 `lava_bucket`，再對可放置的原位倒回，確認取回空桶。成就 ID 是 `minecraft:story/lava_bucket`。 [取放液體 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L449-L455) · [原版觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/story/lava_bucket.json)

- **黑曜石。** 取水並讓水流接觸岩漿源。確認方塊已變成黑曜石，用鑽石鎬挖取並拾取 14 塊，10 塊建下界門，4 塊合成附魔台。成就 `minecraft:story/form_obsidian` 在首次取得黑曜石時觸發。 [Minecraft 黑曜石說明](https://www.minecraft.net/en-us/article/block-week-obsidian) · [挖掘 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L394-L409) · [原版觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/story/form_obsidian.json)

- **順序可互換。** 兩項都可使用地表或地下的岩漿源，優先選可安全到達的位置。有空桶時遇到岩漿源，便可順手完成岩漿桶。有鑽石鎬及可用的水源和岩漿源，也可在主線途中造並挖黑曜石。兩項按現場資源決定順序。先造黑曜石且岩漿桶尚未完成時，保留至少一格可安全舀取的岩漿源。

## 第 7 步　首次往返下界

進入下界值 30 分。用普通黑曜石搭門、以打火石點門並實際穿過。進門前記下主世界門，切到下界後記下下界門，再用下界門座標確認首次回程。兩側紀錄各包含維度、X、Y、Z。 [主世界計分](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L125-L143) · [打火石 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L512-L518)

### 第 8 步　首次回程後的成就排序

**首次附魔（30 分）**列為第 8 階段盡量完成的成就。已有附魔台、青金石和足夠經驗時，就實際附魔一次。自行做台另需 2 顆鑽石、4 塊普通黑曜石和 1 本書。材料未齊時先做其他可行的主世界成就，之後有材料再補做。 [主世界計分](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L125-L143) · [附魔台操作](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L665-L695)

預設先做主世界可完成的成就。磁石指南針（15）、播種（5）、睡床（5）、繁殖（5）、釣魚（15）、桶裝魚（15）、馴服（15）和擊殺敵怪（5）全未完成時合計最多 80 分。對照 `/advancements` 扣除沿途已完成的項目，再按材料、位置與時機挑選。 [主世界候選成就](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L218-L268)

主世界任務暫時做不了時，有已知缺件就先補，例如到已知礦點補青金石。缺位置線索時，在主世界走一段未探索的安全路線找資源。找到線索就接回第 8 步，偵察仍沒有收穫則轉去做第 9 步的下界任務。

## 第 9 步　回收傳送門並找下界要塞

已定位且可安全抵達的遠古殘骸（60），或最終表確認計分的要塞，可優先安排。主世界偵察仍沒收穫時，就轉做下界尚未完成的任務，按可用裝備、可達性和計分條件挑目標。要塞、烈焰棒和釀一瓶藥水合計 75 分，按未完成項目計。用已保存的主世界門前往下界。第 9 步回程使用在下界重建的門。 [下界候選成就](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L145-L170)

進入下界後，使用鑽石鎬和 `/dig` 採集原下界門框，按背包確認足夠重建的普通黑曜石，並保存門已拆除的狀態。找下界要塞取得烈焰棒，沿途可收末影珍珠並做已可行的下界成就。 [挖掘 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L394-L409) · [下界門說明](https://www.minecraft.net/en-us/article/visit-nether-)

回程在安全位置用 `/place` 搭門框，再用 `/interact` 帶 `flint_and_steel` 點火。記下重建的下界門座標。回到主世界後，從 `GET /status` 的 `dimension` 核對維度，確認出口在本島，再保存實際的主世界門座標，備齊 14 顆末影之眼後，接第 10 步掃末地門框。 [放置 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L410-L424) · [切維度回報](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L364-L378)

## 第 10 步　備齊末影之眼並找到主世界要塞

**找門前先備齊 14 顆末影之眼。** 其中最多 2 顆用於定位，預留最多 12 顆填空門框。由零合成需要 14 顆末影珍珠和 7 支烈焰棒。若打算用末影珍珠穿折躍門，可另外帶 1 顆珍珠。 [末影之眼配方](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/recipe/ender_eye.json) · [烈焰粉配方](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/recipe/blaze_powder.json) · [末地門說明](https://www.minecraft.net/en-us/article/stronghold)

最終表確認計分且背包達標後，先在主世界地表呼叫 `POST /find_blocks`，參數用 `{"types":["end_portal_frame"],"radius":128,"limit":12}`。掃描以 Bot 為中心，使用已載入區塊及三維距離。門框毗鄰空氣或透明方塊時可被掃到。找到後記下回傳的 `pos`。 [方塊搜尋 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L243-L277)

掃不到時，先記 Bot 的 X、Z，在站定時用 `/use_item` 投擲一次 `ender_eye`。確認回傳實體是末影之眼，才用 `bearing_deg` 選路。約每前進 32–64 格、附近區塊載入後重新掃描。 [末影之眼 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L483-L518) · [方向回傳實作](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/src/session.js#L3482-L3499)

沿途多次沒掃到，或地形迫使 Bot 大幅繞路時，再選有橫向偏移的第二個投擲點。用兩個方位估算 X、Z 搜尋範圍，移到附近再次掃門框。保存門框的實測座標及安全入口。 [原版定位目標](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/tags/worldgen/structure/eye_of_ender_located.json)

實際進入要塞後用 `/advancements` 核對 `minecraft:story/follow_ender_eye`。到達後接續第 11 步。 [官方計分](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L125-L143) · [原版觸發條件](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/story/follow_ender_eye.json)

## 第 11 步　啟動末地門並進入末地

到末地門後先數空框，記下門框及安全入口。用 `/interact` 持末影之眼逐格填入空框，確認門已啟動再穿過。實際切換到末地後，用 `/advancements` 核對成就，依最終計分表計 60 分。 [方塊互動 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L426-L443) · [官方計分](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L125-L143)

## 第 12 步　探索末地

進入末地後先記下落點和回程路，再依序做以下成就。

1. **穿過末地折躍門（30 分）。** 主島折躍門按草案已啟用。可用另外留下的末影珍珠穿門，抵達外島後記下可用的返回位置。 [比賽世界規則](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L15-L22) · [末地計分](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L172-L183)

2. **到達末地城（60 分）。** 實際抵達後先確認成就，再找附近可安全抵達的末地船。 [末地計分](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L172-L183)

3. **取得鞘翅（60 分）。** 末地船可安全抵達且鞘翅仍在時，拿進背包並核對成就。末地船的戰利品由參賽者共用。 [比賽世界規則](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L15-L22) · [末地計分](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L172-L183)

## 下界與末地成就一覽

| 成就 | 官方難度／分數 | Bot 難度及觸發條件 |
| --- | ---: | --- |
| 進入下界 | 3／30 | 中至高。門框建好後用打火石對方塊互動，實際切換到下界後確認成就。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L134) |
| 用金錠轉移豬布林注意 | 1／5 | 中。維持鑽石裝，對可安全接近的成年豬布林使用金錠。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L170) · [原版觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/nether/distract_piglin.json) |
| 取得哭泣的黑曜石 | 2／15 | 中。主世界或下界見到可安全挖取的方塊，可用鑽石鎬挖 1 塊。也可從可達箱子或豬布林交換取得，入背包後確認。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L169-L169) · [原版觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/nether/obtain_crying_obsidian.json) |
| 取得遠古殘骸 | 4／60 | 高。已觀察到且可安全到達時，用鑽石鎬挖取並拾取。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L158-L158) |
| 充滿重生錨 | 3／30 | 中至高。已備重生錨與足量螢石，在下界充至 4 格。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L160) |
| 找到下界要塞 | 3／30（條件） | 高。最終表有計分且可安全到達下界要塞後才追。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L163) |
| 取得烈焰棒 | 3／30（條件） | 高。有掩體、回血和退路，打烈焰人並拾取烈焰棒。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L165) |
| 進入主世界要塞 | 4／60（條件） | 高。先掃門框，掃不到再投 `ender_eye` 並沿途重掃。實際進入主世界要塞後確認成就。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L131) |
| 進入末地 | 4／60（條件） | 高。確認末地門可啟動，帶足末影之眼，實際切換到末地。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L130) |
| 穿過末地折躍門 | 3／30 | 高。用開賽前已開啟的末地折躍門，確認安全落點。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L183) |
| 到達末地城 | 4／60 | 高。實際抵達末地城，無需從箱子取戰利品。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L177) |
| 取得鞘翅 | 4／60 | 高。先到先得，鞘翅必須進背包。 [官方列](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L176) |

下界要塞與烈焰棒合計 60 條件分，主世界要塞與進末地合計 120 條件分。末地折躍門、末地城與鞘翅合計最多 150 分，按已完成項目分別確認。漂浮狀態下垂直移動 50 格另有 60 分，等能控制漂浮路線並安全落地再考慮。末影龍賽前已被擊敗，擊殺不計分，復活違規。 [比賽地圖與末地](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L15-L22) · [末地計分](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L172-L183) · [末地城觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/end/find_end_city.json) · [鞘翅觸發](https://github.com/misode/mcmeta/blob/1.21.11-data/data/minecraft/advancement/end/elytra.json)

跨維度後，從 `GET /status` 的 `dimension` 和 `pos` 核對落點。以維度及座標保存每一側門，拆除後停用舊紀錄，重建並過門後更新實際配對。賽前驗證重登後仍可讀取兩側有效座標。 [狀態 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L146-L222) · [切維度回報](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L364-L378)

## 第 13 步　賽末補做成就

末地路線完成，或準備、找門、探索暫時卡住時，只要比賽仍有時間，就用最終計分表和 `/advancements` 找出還能得分的未完成成就。

優先做材料已齊、位置已知的項目。例如首次附魔尚未做而材料已齊，就先完成附魔。同一趟可做幾項便合併安排。

把準備、移動和操作都算進剩餘時間，選有把握在截止前完成的任務。每完成一項都用 `/advancements` 核對，再用最新進度和剩餘時間選下一項。 [進度 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L348-L354) · [官方計分規則](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L38-L69)

## 成功判斷

動作回傳成功只確認該動作。Bot 收到 `/advancements` 的指定 ID 為 `completed` 才登記原始分，同一成就只記一次。若回報暫缺，先更新觀察及查進度，並保留待確認狀態。裁判以伺服器紀錄為準。 [進度 API](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/API.md#L348-L354) · [計分規則](https://github.com/Zyzzyva0381/mc-agent-api/blob/45f702a9adf868b276ba6c1043060d9d9079fe90/docs/RULES.md#L38-L69)
