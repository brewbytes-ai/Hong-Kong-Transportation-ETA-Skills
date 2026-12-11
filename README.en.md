![Hong Kong Transportation ETA Skills: real-time Hong Kong transport arrivals for AI agents. Cartoon banner: an MTR train, Light Rail, KMB and Citybus double-deckers, a green minibus, an NLB bus and an MTR feeder bus, with Victoria Harbour and Lion Rock behind](assets/banner.png)

# Hong Kong Transportation ETA Skills

[繁體中文](README.md) | English

Agent skills for Hong Kong public transport, built on the open
[Agent Skills](https://agentskills.io) format (`SKILL.md` plus scripts). Any agent that can read a
SKILL.md and run a shell command can use them.

| Skill | Covers | Status |
|---|---|---|
| [`skills/hk-transit-eta`](skills/hk-transit-eta/SKILL.md) | Real-time ETA: MTR trains (10 lines), MTR Light Rail, KMB / Long Win, Citybus (joint KMB/Citybus routes merged), green minibus (all regions), New Lantao Bus, MTR Bus & Feeder Bus | ready |

Data sources (data.gov.hk): [KMB/LWB ETA](https://data.gov.hk/en-data/dataset/hk-td-tis_21-etakmb),
[Citybus ETA](https://data.gov.hk/en-data/dataset/ctb-eta-transport-realtime-eta),
[MTR Bus ETA](https://data.gov.hk/en-data/dataset/mtr-mtr_bus-mtr-bus-eta-data),
[MTR Next Train](https://data.gov.hk/en-data/dataset/mtr-data2-nexttrain-data),
[Light Rail](https://data.gov.hk/en-data/dataset/mtr-lrnt_data-light-rail-nexttrain-data),
[green minibus](https://data.gov.hk/en-data/dataset/hk-td-sm_7-real-time-arrival-data-of-gmb),
[NLB](https://data.gov.hk/en-data/dataset/nlb-bus-nlb-bus-service-v2).

Not covered, because no official real-time feed exists: red minibuses, trams (data.gov.hk has only a
[tram stop list](https://data.gov.hk/en-data/dataset/hktramways-hktramways-tram-stops)) and ferries.

## Install

Copy (or symlink) `skills/hk-transit-eta` into your agent's skills directory. It needs only
`python3` 3.8+ and outbound HTTPS to `data.etabus.gov.hk`, `data.etagmb.gov.hk`, `rt.data.gov.hk`,
`opendata.mtr.com.hk` and (for refreshes) `static.data.gov.hk`.
There are no pip packages.

```bash
python3 skills/hk-transit-eta/scripts/hk_eta.py train "mong kok"
python3 skills/hk-transit-eta/scripts/hk_eta.py train 將軍澳 --to 油塘
python3 skills/hk-transit-eta/scripts/hk_eta.py eta 1A --stop "mong kok"
python3 skills/hk-transit-eta/scripts/hk_eta.py eta A11 --stop "north point"
python3 skills/hk-transit-eta/scripts/hk_eta.py eta 101 --stop 摩理臣山       # KMB + Citybus buses, merged
python3 skills/hk-transit-eta/scripts/hk_eta.py eta 11M --stop "hang hau" --op gmb  # green minibus
python3 skills/hk-transit-eta/scripts/hk_eta.py eta 3M --stop "tung chung"           # NLB (Lantau)
python3 skills/hk-transit-eta/scripts/hk_eta.py lrt 兆康                              # Light Rail
python3 skills/hk-transit-eta/scripts/hk_eta.py stop 天水圍站
python3 skills/hk-transit-eta/scripts/hk_eta.py nearby 22.3193 114.1694
```

## Why it is fast

Without a skill, an agent answering "next 1A at Mong Kok" has to pull the 1 MB stop list and the
3 MB route-stop list, search them, and then call the ETA API. That is 3–5 tool calls, several
seconds, and thousands of tokens of JSON to read. This skill does it in **one call**: about 0.4 s for
an agent's first question and usually 0.1–0.2 s for the ones after it. It returns about 100 tokens of text:

1. **Offline name resolution.** A bundled index (880 KB gz) holds every bus and minibus route, stop
   and route-stop sequence for all five bus and minibus operators, and every MTR and Light Rail
   station in line order. Fuzzy matching
   works in English, 繁體 and 简体, handles abbreviations (`stn`, `rd`, `est`) and treats 村/邨 alike, so
   a stop name never costs a network trip. After the first run, the parsed index loads from a local
   snapshot with every name already normalized (~12 ms instead of ~70 ms); the minibus and NLB part
   is a second file, read only by queries that need it.
2. **Connections opened before they are needed.** A new HTTPS connection costs three round trips
   (TCP, TLS, then the request). The launcher starts connecting to the API hosts as soon as it starts,
   so the connections are up by the time the index is loaded and the query resolved. Requests then
   share kept-alive connections, one pool per host. A request that finds no free connection takes
   whichever comes first: one another request frees, or a new one it dials.
3. **Fewest real-time calls, in parallel.** `route-eta` gives a KMB route's ETAs at every stop in one
   request, so `eta 1A 2 6 --stop "mong kok"` (7 matching stops) makes 3 requests instead of 14.
   `stop-eta` covers every KMB route at a stop. Citybus has no per-stop call, so a stop costs one
   request per route there (capped at 60 per query, up to 64 at a time). MTR Bus takes one POST per
   route, and a train station takes one GET per line. A minibus stop takes one request for all its
   routes, and a Light Rail stop one request for all its routes and platforms. For `train X --to Y`, the station sequences
   decide offline which lines and directions reach Y, so unreachable lines are never requested.
4. **Short-lived response cache.** An answer is reused for as long as the operator's CDN would serve
   it (`max-age` minus `Age`, at most 20 s), so a follow-up call about the same route or stop needs no
   network at all.
5. **Warm server.** The first call leaves a small helper running for 10 minutes. It keeps the index
   loaded and the HTTPS connections open (re-dialled before the hosts' keep-alive limits), so the
   agent's later calls skip Python start-up, the index load and every TCP+TLS handshake. The launcher
   hands it the arguments over a private Unix socket and prints its answer. It runs the same code, so
   the answer is the same, and if the helper is missing or the skill was updated the call simply runs
   in-process. Nothing to start or stop; `HK_ETA_NO_SERVER=1` turns it off.
6. **Quick start-up.** `hk_eta.py` is a small launcher. The code is in `hk_eta_core.py`, which Python
   imports and so keeps compiled (in the cache folder if the skill folder is read-only). Modules needed
   only for refreshes or typo hints are loaded on demand.
7. **Tail-latency guard.** Each attempt times out after 3.5 s and is retried once, because occasional
   upstream stalls were seen while testing. A kept-alive connection the server has dropped is retried
   at once on another.
8. **Stale-while-revalidate.** Static data changes once a day (~05:00 HKT). A stale index triggers a
   detached background refresh after the answer is printed, so a query never waits for one. Citybus
   has no bulk static files, and its API blocks clients that send thousands of requests in a few
   minutes, so its ~820 route-stop lists are re-crawled only when Citybus republishes them (its
   route list carries one batch timestamp). Usually a refresh costs a single Citybus request.
9. **Joint routes merged offline.** 94 cross-harbour routes are run by KMB and Citybus together, and
   each company's feed reports only its own buses. The index pairs the two companies' kerbs by
   position, which works even though they name stops differently and label directions the other way
   round. The script queries both kerbs in the same parallel wave and returns one merged list.
10. **Compact output, few retries.** Answers give minutes and clock time, mark timetable estimates
   with `*`, collapse routes that are not running into one line, and drop buses that terminate at the
   stop. Bus stop IDs (up to 16 hex digits each, which the agent never needs) appear only with `--ids`
   or `--json`. If a stop name does not match, the output lists the route's stops so the agent can
   retry once instead of asking the user. Initials such as `hkust` or `tst` match too.

Measured on live APIs on 2026-12-11 (`python3 tests/bench.py 5`, median of 5, wall time from process
start to exit as the agent's shell tool sees it; network time varies by ±0.1 s between runs). **Cold** is
a call with nothing running (an agent's first question). **Warm** is a later call answered by the warm
server. The local 20 s response cache is off except in the last row.

| Query | Cold | Warm | ~Output tokens |
|---|---|---|---|
| `find chuk yuen` (offline) | 0.10 s | 0.04 s | 135 |
| `eta 1 --stop "chuk yuen"` | 0.39 s | 0.14 s | 96 |
| `eta 1A 2 6 --stop "mong kok"` | 0.47 s | 0.10 s | 323 |
| `eta 1A --near 22.3193,114.1694` | 0.37 s | 0.13 s | 73 |
| `eta K76 --stop 天恆` (MTR Bus) | 0.44 s | 0.21 s | 37 |
| `eta A11 --stop "north point"` (Citybus) | 0.34 s | 0.14 s | 52 |
| `eta 101 --stop "morrison hill"` (KMB + Citybus, merged) | 0.43 s | 0.15 s | 93 |
| `eta 11M --stop "hang hau" --op gmb` (minibus) | 0.42 s | 0.09 s | 65 |
| `eta 3M --stop "tung chung" --op nlb` (NLB) | 0.42 s | 0.10 s | 164 |
| `lrt "siu hong"` (Light Rail, every route) | 0.44 s | 0.09 s | 190 |
| `stop "Tin Shui Wai Station"` (KMB + MTR Bus) | 0.61 s | 0.36 s | 562 |
| `stop 金鐘` (KMB + Citybus + minibus, ~100 requests) | 0.69 s | 0.43 s | 1198 |
| `stop 坑口站` (minibus + buses) | 0.52 s | 0.18 s | 284 |
| `nearby 22.3193 114.1694` (Mong Kok) | 0.58 s | 0.20 s | 544 |
| `nearby 22.2794 114.1651` (Admiralty) | 0.54 s | 0.14 s | 555 |
| `eta 1A --to "star ferry"` (every stop on the route) | 0.39 s | 0.09 s | 541 |
| `train "mong kok"` | 0.44 s | 0.12 s | 103 |
| `train admiralty` (4 lines) | 0.40 s | 0.15 s | 157 |
| `train "tseung kwan o" --to "yau tong"` | 0.42 s | 0.15 s | 33 |
| `eta 1A TWL --stop "mong kok"` (bus + train) | 0.42 s | 0.08 s | 185 |
| `eta 1A --stop "mong kok"` again within 20 s (local cache) | 0.08 s | 0.03 s | 134 |

What remains in a warm call is mostly the operators' own response time (KMB and Citybus take 50–370 ms per
request on a CDN miss). MTR Bus answers POSTs, which no CDN caches. The `stop` rows wait for the slowest of
dozens of parallel requests. Output is ~25% smaller than before for bus answers because stop IDs are now
left out of the text.

## Develop

```bash
python3 -m unittest discover -s tests -v                          # offline, HTTP mocked
HK_ETA_LIVE=1 python3 -m unittest discover -s tests -k TestLive   # hits the real APIs
python3 tests/bench.py 3                                          # latency benchmark, cold vs warm (live)
python3 skills/hk-transit-eta/scripts/hk_eta.py refresh --bundle  # update the shipped snapshot (~3,400
                                                                  # Citybus requests: not more than every few hours)
```

Notes on the API schemas, including quirks found in live data, are in
[`skills/hk-transit-eta/references/data-schema.md`](skills/hk-transit-eta/references/data-schema.md).

## License

The code is released under the [MIT License](LICENSE). The bundled index (`data/index.json.gz`) and all
real-time data come from DATA.GOV.HK and are subject to its
[terms and conditions](https://data.gov.hk/en/terms-and-conditions).
