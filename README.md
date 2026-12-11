![Hong Kong Transportation ETA Skills：香港交通實時到站。卡通風格橫額：港鐵列車、輕鐵、九巴、城巴、專線小巴、嶼巴及港鐵接駁巴士，背景是維港及獅子山](assets/banner.png)

# Hong Kong Transportation ETA Skills

繁體中文 | [English](README.en.md)

讓 AI Agent 一個指令查到香港港鐵、輕鐵、巴士、小巴的實時到站時間。

這是一個 [Agent Skill](https://agentskills.io)（`SKILL.md` 加一個 Python script）。Agent 讀了 `SKILL.md`
就知道怎樣查：用中文或英文地名直接問，不用先找車站編號或路綫 ID。數據全部來自政府的資料一線通
（DATA.GOV.HK），免費、不用 API key、不用安裝任何 pip 套件，只要 Python 3.8 或以上。

| Skill | 涵蓋 | 狀態 |
|---|---|---|
| [`skills/hk-transit-eta`](skills/hk-transit-eta/SKILL.md) | 實時到站：港鐵（10 條綫）、輕鐵、九巴／龍運、城巴（九巴城巴聯營綫自動合併）、專線小巴（全港）、新大嶼山巴士、港鐵巴士及接駁巴士 | 可用 |

## 涵蓋範圍

| 交通工具 | 內容 |
|---|---|
| 港鐵 | 全部 10 條重鐵綫，包括機場快綫；`--to` 會判斷哪班車真的停目的地（例如分支、短程車） |
| 輕鐵 | 屯門、元朗、天水圍所有路綫及月台 |
| 九巴／龍運 | 所有路綫 |
| 城巴 | 所有路綫，包括機場 A／E／N 綫；與九巴聯營的過海綫（例如 101、104、170）兩間公司的班次合併成一個列表 |
| 專線小巴 | 港島、九龍、新界約 480 條路綫 |
| 新大嶼山巴士（嶼巴） | 大嶼山所有路綫 |
| 港鐵巴士及接駁巴士 | 506、K12 至 K76S |

**未包括：** 紅色小巴、電車、渡輪。官方沒有提供它們的實時到站數據（電車只有
[車站列表](https://data.gov.hk/tc-data/dataset/hktramways-hktramways-tram-stops)）。

## 安裝

需要 `python3`（3.8 或以上），以及可以經 HTTPS 連到 `data.etabus.gov.hk`、`data.etagmb.gov.hk`、
`rt.data.gov.hk`、`opendata.mtr.com.hk`（每日更新資料時另加 `static.data.gov.hk`）。沒有其他依賴。

把 `skills/hk-transit-eta` 整個資料夾複製到你的 Agent 的 skills 資料夾：

| Agent | 位置 |
|---|---|
| Claude Code | `~/.claude/skills/hk-transit-eta`（所有專案）或專案內的 `.claude/skills/hk-transit-eta` |
| Google Antigravity（IDE 及 `agy` CLI） | 工作區內的 `.agents/skills/hk-transit-eta`，或 `~/.gemini/config/skills/hk-transit-eta`（所有工作區） |
| 接受上載 zip 的 app（例如 Claude app） | 上載 [`dist/hk-transit-eta.zip`](dist/hk-transit-eta.zip) |
| 其他 Agent | 任何能讀 `SKILL.md` 並執行 shell 指令的 Agent 都可以用 |

```bash
cp -R skills/hk-transit-eta ~/.claude/skills/            # Claude Code
cp -R skills/hk-transit-eta ~/.gemini/config/skills/     # Google Antigravity
```

## 試一試

```bash
python3 skills/hk-transit-eta/scripts/hk_eta.py train "mong kok"
python3 skills/hk-transit-eta/scripts/hk_eta.py train 將軍澳 --to 油塘
python3 skills/hk-transit-eta/scripts/hk_eta.py eta 1A --stop "mong kok"
python3 skills/hk-transit-eta/scripts/hk_eta.py eta A11 --stop "north point"
python3 skills/hk-transit-eta/scripts/hk_eta.py eta 101 --stop 摩理臣山       # 九巴 + 城巴聯營綫，班次合併
python3 skills/hk-transit-eta/scripts/hk_eta.py eta 11M --stop "hang hau" --op gmb  # 專線小巴
python3 skills/hk-transit-eta/scripts/hk_eta.py eta 3M --stop "tung chung"           # 嶼巴（大嶼山）
python3 skills/hk-transit-eta/scripts/hk_eta.py lrt 兆康                              # 輕鐵
python3 skills/hk-transit-eta/scripts/hk_eta.py stop 天水圍站
python3 skills/hk-transit-eta/scripts/hk_eta.py nearby 22.3193 114.1694
```

輸出例子：

```
MTR Tsuen Wan Line @ Mong Kok [MOK]
  -> Central (plat 2): 2 min (11:45), 6 min (11:49)
KMB 1A -> STAR FERRY
  #27 NELSON STREET MONG KOK: 1 min (11:12), 14 min (11:25)*
```

`*` 代表時間表估算（巴士未有 GPS 實時位置）。用中文問，答案也會用中文。

## Agent 會怎樣用

| 用戶問 | Agent 執行 |
|---|---|
| 「旺角下一班車？」 | `train 旺角` |
| 「1A 喺旺角幾時到？」 | `eta 1A --stop "mong kok"` |
| 「K76 天恆幾時有車？」 | `eta K76 --stop 天恆` |
| 「坑口 11M 小巴幾時到？」 | `eta 11M --stop "hang hau" --op gmb` |
| 「兆康輕鐵」 | `lrt 兆康` |
| 「天水圍站有咩巴士？」 | `stop "Tin Shui Wai Station"` |
| 「附近有咩車？」（已知 GPS） | `nearby 22.3193 114.1694` |
| 同一個站查幾條綫 | `eta 1A 2 TWL --stop "mong kok"`（一次過並行查詢） |

完整規則見 [`SKILL.md`](skills/hk-transit-eta/SKILL.md)。

## 為甚麼這麼快

如果沒有這個 skill，Agent 要回答「旺角下一班 1A」，就要先下載 1 MB 的車站列表和 3 MB 的路綫車站列表，
自己搜尋，再呼叫到站 API：要 3 至 5 次工具呼叫、幾秒時間，還要讀幾千個 tokens 的 JSON。這個 skill
**一次呼叫**就完成：第一個問題約 0.4 秒，之後的問題通常 0.1 至 0.2 秒，輸出約 100 個 tokens。

1. **離綫查名。** 內置索引（880 KB）包含所有巴士和小巴的路綫、車站及停站次序，以及所有港鐵和輕鐵站。
   支援英文、繁體、簡體及部分字詞，識得 `stn`、`rd` 等縮寫及 `hkust`、`tst` 等簡稱，村／邨視為相同。
2. **提早連綫。** 程式一啟動就開始連接各 API 伺服器，查完名稱時連綫已經準備好；多個請求共用連綫。
3. **最少請求、並行發出。** 例如九巴一個請求就拿到整條路綫所有站的到站時間，`eta 1A 2 6 --stop "mong kok"`
   只需 3 個請求而不是 14 個；`train X --to Y` 離綫判斷哪些綫到達 Y，不會查到達不了的綫。
4. **短暫快取。** 20 秒內再問同一條綫或同一個站，不用再上網。
5. **常駐小助手。** 第一次呼叫後，背景會留一個小程式 10 分鐘，保持索引載入和連綫開啟，之後的問題省去
   Python 啟動、載入索引和建立連綫的時間。不用手動開關，如果不在或 skill 更新了就照常執行；
   設定 `HK_ETA_NO_SERVER=1` 可以關閉。只適用於 macOS／Linux。
6. **精簡輸出。** 只列分鐘和時間，暫停服務的路綫合併成一行，不列出巴士 ID；名稱對不上時會列出該路綫的
   車站，Agent 可以直接再試一次，不用反問用戶。
7. **背景更新。** 靜態資料每日更新一次，在答案輸出後才在背景進行，查詢永遠不用等。

## 速度實測

2026-12-11 以真實 API 量度（`python3 tests/bench.py 5`，5 次的中位數，計算由程式啟動到結束，即 Agent
看到的時間；網絡時間每次相差約 ±0.1 秒）。**首次**是沒有任何程式在執行時的呼叫（Agent 的第一個問題），
**之後**是由常駐小助手回答的呼叫。除最後一行外，20 秒快取都已關閉。

| 查詢 | 首次 | 之後 | 約輸出 tokens |
|---|---|---|---|
| `find chuk yuen`（離綫） | 0.10 s | 0.04 s | 135 |
| `eta 1 --stop "chuk yuen"` | 0.39 s | 0.14 s | 96 |
| `eta 1A 2 6 --stop "mong kok"` | 0.47 s | 0.10 s | 323 |
| `eta 1A --near 22.3193,114.1694` | 0.37 s | 0.13 s | 73 |
| `eta K76 --stop 天恆`（港鐵巴士） | 0.44 s | 0.21 s | 37 |
| `eta A11 --stop "north point"`（城巴） | 0.34 s | 0.14 s | 52 |
| `eta 101 --stop "morrison hill"`（九巴 + 城巴，合併） | 0.43 s | 0.15 s | 93 |
| `eta 11M --stop "hang hau" --op gmb`（專線小巴） | 0.42 s | 0.09 s | 65 |
| `eta 3M --stop "tung chung" --op nlb`（嶼巴） | 0.42 s | 0.10 s | 164 |
| `lrt "siu hong"`（輕鐵，所有路綫） | 0.44 s | 0.09 s | 190 |
| `stop "Tin Shui Wai Station"`（九巴 + 港鐵巴士） | 0.61 s | 0.36 s | 562 |
| `stop 金鐘`（九巴 + 城巴 + 小巴，約 100 個請求） | 0.69 s | 0.43 s | 1198 |
| `stop 坑口站`（小巴 + 巴士） | 0.52 s | 0.18 s | 284 |
| `nearby 22.3193 114.1694`（旺角） | 0.58 s | 0.20 s | 544 |
| `nearby 22.2794 114.1651`（金鐘） | 0.54 s | 0.14 s | 555 |
| `eta 1A --to "star ferry"`（全綫每個站） | 0.39 s | 0.09 s | 541 |
| `train "mong kok"` | 0.44 s | 0.12 s | 103 |
| `train admiralty`（4 條綫） | 0.40 s | 0.15 s | 157 |
| `train "tseung kwan o" --to "yau tong"` | 0.42 s | 0.15 s | 33 |
| `eta 1A TWL --stop "mong kok"`（巴士 + 港鐵） | 0.42 s | 0.08 s | 185 |
| `eta 1A --stop "mong kok"`（20 秒內再問，用快取） | 0.08 s | 0.03 s | 134 |

「之後」的時間主要是營辦商伺服器本身的回應時間（九巴及城巴每個請求約 50 至 370 毫秒）。

## 開發

```bash
python3 -m unittest discover -s tests -v                          # 離綫測試，HTTP 以模擬代替
HK_ETA_LIVE=1 python3 -m unittest discover -s tests -k TestLive   # 連接真實 API 測試
python3 tests/bench.py 3                                          # 速度測試，首次 vs 之後（真實 API）
python3 skills/hk-transit-eta/scripts/hk_eta.py refresh --bundle  # 更新內置索引（約 3,400 個城巴
                                                                  # 請求：數小時內不要執行多於一次）
```

各 API 的格式及實際數據中發現的特殊情況，記錄在
[`skills/hk-transit-eta/references/data-schema.md`](skills/hk-transit-eta/references/data-schema.md)（英文）。

## 數據來源

全部來自資料一線通（DATA.GOV.HK）：

- [九巴／龍運 實時到站數據](https://data.gov.hk/tc-data/dataset/hk-td-tis_21-etakmb)
- [城巴 實時到站數據](https://data.gov.hk/tc-data/dataset/ctb-eta-transport-realtime-eta)
- [港鐵巴士 實時到站數據](https://data.gov.hk/tc-data/dataset/mtr-mtr_bus-mtr-bus-eta-data)
- [港鐵 下一班列車](https://data.gov.hk/tc-data/dataset/mtr-data2-nexttrain-data)
- [輕鐵 下一班列車](https://data.gov.hk/tc-data/dataset/mtr-lrnt_data-light-rail-nexttrain-data)
- [專線小巴 實時到站數據](https://data.gov.hk/tc-data/dataset/hk-td-sm_7-real-time-arrival-data-of-gmb)
- [新大嶼山巴士 實時到站數據](https://data.gov.hk/tc-data/dataset/nlb-bus-nlb-bus-service-v2)

到站時間由各營辦商提供，可能與實際情況有出入。

## 授權

程式碼以 [MIT 授權](LICENSE) 發佈。內置索引（`data/index.json.gz`）及所有實時數據來自資料一線通（DATA.GOV.HK），
使用時須遵守 [DATA.GOV.HK 的使用條款](https://data.gov.hk/tc/terms-and-conditions)。
