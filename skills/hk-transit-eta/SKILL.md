---
name: hk-transit-eta
description: Real-time Hong Kong arrival times for MTR trains (all 10 heavy-rail lines incl. Airport Express), MTR Light Rail (Tuen Mun / Yuen Long / Tin Shui Wai), KMB / Long Win (LWB) buses, Citybus (incl. Airport A/E/N routes and cross-harbour routes run jointly with KMB), green minibuses (all ~480 routes, HK Island / Kowloon / NT), New Lantao Bus (NLB, Lantau), and MTR Bus & Feeder Bus (routes 506, K12-K76S). Use when the user asks when the next train, bus or minibus is coming, what is arriving at a station or stop, transport near them, or a route's or line's stops - in English or Chinese (港鐵, 下一班車, 列車, 輕鐵, 九巴, 龍運, 城巴, 綠色小巴, 專線小巴, 新大嶼山巴士, 嶼巴, 港鐵巴士, 接駁巴士, 到站時間). Not for red minibuses, trams or ferries (no official real-time feeds exist).
license: MIT (see LICENSE.txt)
---

# Hong Kong transit ETA

One script answers each question in **one call**: about 0.4 s for the first question, then usually
0.1-0.2 s, because the first call leaves a helper running for 10 minutes that keeps the index loaded and
connections open (nothing to manage). Station and stop names are resolved offline from a bundled index,
so never look up IDs or codes first - pass names straight in.

```bash
python3 scripts/hk_eta.py <command> ...      # path is relative to this skill's directory
```

## Pick the command

| User asks | Command |
|---|---|
| "Next train at Mong Kok?" / "旺角下一班車?" | `train "mong kok"` / `train 旺角` |
| "Next Tsuen Wan Line train to Central from Mong Kok" | `train "mong kok" --to central` |
| One line only | `train admiralty --line "island line"` (or `--line ISL`) |
| "When is the next 1A at Mong Kok?" | `eta 1A --stop "mong kok"` |
| "Next 1A to Star Ferry from Nelson St" | `eta 1A --stop "nelson street" --to "star ferry"` |
| "K76 天恆幾時有車?" | `eta K76 --stop 天恆` |
| "Next A21 to the airport from Mong Kok?" (Citybus) | `eta A21 --stop "mong kok" --to airport` |
| "Next 101 at Morrison Hill?" (KMB + Citybus joint route) | `eta 101 --stop "morrison hill"` (both companies' buses, merged) |
| "Next minibus 11M at Hang Hau?" / "11M 小巴" | `eta 11M --stop "hang hau" --op gmb` |
| "Next 3M bus at Tung Chung?" (NLB, Lantau) | `eta 3M --stop "tung chung"` (add `--op nlb` if the user said NLB/嶼巴) |
| "Next Light Rail at Siu Hong?" / "兆康輕鐵" | `lrt "siu hong"` / `lrt 兆康` (every route and platform) |
| One Light Rail route, or towards a stop | `lrt "siu hong" --route 505` / `lrt "siu hong" --to "yuen long"` |
| Several buses and/or lines at one place | `eta 1A 2 TWL --stop "mong kok"` (one call, in parallel) |
| Bus route + the user's GPS location | `eta 1A --near 22.3193,114.1694` (closest stop per direction) |
| "What buses come to Tin Shui Wai Station?" | `stop "Tin Shui Wai Station"` (buses and minibuses, every operator) |
| "Buses near me" (GPS known) | `nearby 22.3193 114.1694` (buses and minibuses; `--radius 400` to widen) |
| Route or line stops | `route 1A` / `route TKL` / `route 505` (offline) |
| Unsure of a name | `find "kowloon tong"` (offline; stations, stops and Light Rail stops) |

For "what's coming at X station?" where X is an MTR station, run `train X`; where X is a Light Rail stop, run `lrt X`. Run `stop X` as well only if the user also wants buses.

## Matching rules

- Names: English, 繁體 or 简体, partial words and initials (`hkust`, `tst`) are fine. "Station"/"站" and "MTR"/"港鐵" are ignored for trains. Codes also work (`MOK`, `18492910339410B1`, `001027`, `K76-U010`).
- Route numbers cover every bus operator at once, so you never need to say which company runs a route. Some numbers mean different routes for KMB and Citybus (e.g. `1`): the script queries both and keeps the one with a matching stop.
- Minibus and NLB numbers often repeat bus numbers (minibus 1A, KMB 1A). A bus route wins unless none of its stops match; then the minibus/NLB route is tried. If the user says minibus (小巴), pass `--op gmb`; for NLB (嶼巴) pass `--op nlb`. A `note:` says when the minibus of that number also stops at the place asked about.
- A minibus number can exist in several districts (HK Island, Kowloon, NT): the stop name picks the right one, and the output names the district.
- Light Rail route numbers (505, 507, 610, 614, 614P, 615, 615P, 705, 706, 751, 761P) work with `eta ROUTE --stop`, but `lrt STOP` is the usual way.
- Joint KMB/Citybus routes (most cross-harbour routes, e.g. 101, 104, 112, 170, 307, 619, 680, 914, 948) are shown once, as `KMB/Citybus 101`, with both companies' buses merged into one list. Each company's feed only reports its own buses, so never answer from just one of them.
- An exact train station name wins: `mong kok` gives Mong Kok, not Mong Kok East.
- A district or landmark works for bus routes even when no stop carries the name (Citybus calls its Mong Kok stops "Grand Plaza, Nathan Road"): the route's nearest stop to that place is used, and a `note:` says so with the distance.
- `train --to STATION` keeps only trains that actually stop there. It handles branches and short trips (Tseung Kwan O → Yau Tong drops trains ending at Tiu Keng Leng; Admiralty → Lok Ma Chau drops Lo Wu trains). "no direct train" means the user must change lines.
- Bus `--to` is a partial destination name. Without it you get both directions.
- With no `--stop`/`--near`, `eta ROUTE` lists every stop on a bus route with its next 2 buses ("where is my bus?").
- Output language follows the query (Chinese in, Chinese out). Override it with `--lang en|tc|sc`.

## Reading the output

```
MTR Tsuen Wan Line @ Mong Kok [MOK]
  -> Central (plat 2): 2 min (11:45), 6 min (11:49)
KMB 1A -> STAR FERRY
  #27 NELSON STREET MONG KOK: 1 min (11:12), 14 min (11:25)*
KMB/Citybus 101 -> Kwun Tong (Yue Man Square)
  #18 South Pacific Hotel, Morrison Hill Road: 2 min (13:02), 5 min (13:05)
Minibus 11M (New Territories) -> Hong Kong University of Science and Technology (North Station)
  #1 Hang Hau Station Public Transport Interchange: 3 min (15:48)*, 8 min (15:53)*
Light Rail @ Siu Hong [100]
  610 -> Yuen Long (plat 1): 3 min (15:46), 14 min (15:57)
```
- `->` is the train's or bus's destination. `plat` is the platform. `#27` is the stop's position on the bus route.
- `KMB/Citybus` (or `(KMB+Citybus)` under a stop) is a joint route: the times already include both companies.
- `*` means a timetable estimate, not a live GPS fix (buses and minibuses; for a minibus, it has not left its terminus yet). Tell the user it may vary.
- `arriving` / `departing` means less than 1 minute. `departs` marks a first stop or terminus.
- `[via Racecourse]` marks East Rail trains that call at Racecourse. Other `[...]` after a time is the operator's remark (e.g. `[Delayed]`, an NLB `[Via: ...]` variant).
- Light Rail: `505*` is a special service; Light Rail clock times are computed from the minutes MTR gives.
- `no ETA now: 69X 269C` lists bus routes at that stop that are not running now.
- `note:` lines explain empty results, MTR special arrangements and delays (pass these on), or list a route's stops when a name did not match, so you can retry once.
- Add `--json` for structured output (`results[].etas[].min/time/plat`, with stop IDs). `--ids` adds bus stop IDs to the text.

## Rules

- Answer the user from the output. Give minutes and clock time, and the platform for trains.
- If a name is ambiguous, the script already queries the best matches together. Do not loop over candidates.
- Exit code 1 means nothing found (read the `note:`). Exit code 2 means an upstream API error: say the service is unreachable and do not guess times.
- Static data refreshes itself in the background once a day. Run `refresh` only if a route the user names is reported unknown.
- A Citybus `HTTP 403` note means the Citybus API is rate-limiting this machine for a few minutes. Give the other results, say Citybus times are unavailable right now, and do not retry in a loop.

Data sources and field details are in `references/data-schema.md`. Read it only when changing the script.
