# Data sources and schema

These notes come from the official specs and from live responses checked on 2026-12-11 (KMB, Citybus, MTR Bus, MTR Next Train, green minibus, NLB, Light Rail).
They are for maintaining the script: `scripts/hk_eta.py` is the launcher and `scripts/hk_eta_core.py` holds the code.
The agent does not need them to answer questions.

## 1. KMB / LWB — data.gov.hk `hk-td-tis_21-etakmb`

Base URL: `https://data.etabus.gov.hk/v1/transport/kmb`. All endpoints are GET, return JSON and need no key.
Every response is wrapped as `{type, version, generated_timestamp, data}`. Specs:
[API spec](https://data.etabus.gov.hk/datagovhk/kmb_eta_api_specification.pdf) and
[data dictionary](https://data.etabus.gov.hk/datagovhk/kmb_eta_data_dictionary.pdf).

| Endpoint | Returns | Size | Update |
|---|---|---|---|
| `route/` | every route variant `{route, bound O/I, service_type, orig_en/tc/sc, dest_en/tc/sc}` | 1,582 rows (345 KB, 38 KB gz) | daily ~05:00 |
| `stop/` | every stop `{stop (16-hex id), name_en/tc/sc, lat, long}` (lat/long are strings) | 6,755 rows (1 MB) | daily |
| `route-stop/` | `{route, bound, service_type, seq, stop}`; `seq` runs 1..n with no gaps (checked) | 35,922 rows (3 MB) | daily |
| `route/{route}/{bound: outbound/inbound}/{st}` | one variant | small | daily |
| `stop/{id}` | one stop | small | daily |
| `route-stop/{route}/{outbound/inbound}/{st}` | one variant's stops | small | daily |
| `eta/{stop}/{route}/{st}` | ETAs for one route at one stop | about 1 KB | every 1 min |
| `stop-eta/{stop}` | ETAs for **every** route at a stop | 1–30 KB | every 1 min |
| `route-eta/{route}/{st}` | ETAs for every stop of a route, both directions | about 57 KB | every 1 min |

ETA item fields: `co, route, dir (O/I), service_type (int), seq (int), dest_en/tc/sc, eta_seq (1..3), eta (ISO-8601 +08:00 or null), rmk_en/tc/sc, data_timestamp`.

Gotchas:
- The static list endpoints **need the trailing slash**. `/route-stop` and `/stop` without it return HTTP 403 (behind Azure Front Door).
- ETA items have **no stop ID**. A stop is identified by (`route`, `dir`, `service_type`, `seq`), which maps back to a stop ID through `route-stop`.
- `stop-eta` also returns buses **terminating** at the stop (seq == last). The script drops them because nobody can board there.
- `rmk_en == "Scheduled Bus"` (`原定班次`) means a timetable estimate, not GPS. Other remarks are passed through to the output.
- `eta: null` with an empty remark means the route is not running now (for example a night route by day). A null `eta` with a remark carries the reason, such as "final bus has departed".
- `service_type` greater than 1 is a special departure or short working. `stop-eta` includes all types, and the script merges them per (route, destination).
- For a route at a named stop the script calls `route-eta` once per service type, not `eta/{stop}/...` once per stop: `eta 1A 2 6 --stop "mong kok"` matches 7 stops and makes 3 requests instead of 14. It picks the stops' items by (`dir`, `seq`). `route-eta` lists not-running stops the same way (`eta: null`), and being shared by every stop of a route, it is more often a CDN hit.
- KMB and LWB share the API, and `co` is always `"KMB"`.

## 2. Citybus — data.gov.hk `ctb-eta-transport-realtime-eta`

Base URL: `https://rt.data.gov.hk/v2/transport/citybus` (v2, since the 2023 CTB/NWFB merger the company code is
always `CTB`). GET, JSON, no key, same `{type, version, generated_timestamp, data}` wrapper as KMB.

| Endpoint | Returns | Notes |
|---|---|---|
| `route/CTB` | every route `{co, route, orig_en/tc/sc, dest_en/tc/sc, data_timestamp}` | 409 routes; no service types or variants |
| `route-stop/CTB/{route}/{outbound\|inbound}` | `{route, dir O/I, seq, stop}` | **one request per route and direction**; `[]` for the inbound of circular routes |
| `stop/{stop}` | `{stop (6 digits), name_en/tc/sc, lat, long}` | **one request per stop**; unknown id gives `data: {}` |
| `eta/CTB/{stop}/{route}` | ETAs for one route at one stop, **both directions** | ~1 KB; there is no per-stop or per-route bulk ETA |

ETA item fields: `co, route, dir (O/I), seq, stop, dest_en/tc/sc, eta_seq, eta (ISO +08:00 or ""), rmk_en/tc/sc, data_timestamp`.

Gotchas:
- **No bulk static endpoints.** The full static set is ~820 route-stop requests plus ~2,600 stop requests. All rows of
  `route/CTB` share one `data_timestamp` (2026-12-05 05:00 when checked; Citybus republishes in batches), so a
  refresh fetches the route list (1 request) and re-crawls route-stop lists only when that timestamp changes, and
  fetches stop details only for stop IDs it has not seen. The bundled snapshot carries the rest.
- **Rate limit.** The API sits behind CloudFront. About 10,000 requests in 10 minutes from one IP got every
  `/v2/transport/citybus/*` URL answered with HTTP 403 for 10+ minutes (other rt.data.gov.hk APIs kept working).
  One full crawl (~3,400 requests in 45 s) did not trigger it. The crawl therefore runs 6 workers in batches of 48 and
  stops at the first batch that is mostly errors; `stop`/`nearby` spend at most 60 Citybus ETA requests per query
  (`CTB_STOP_BUDGET`).
- `dest_sc` comes **bracketed and in traditional characters** (`"[中環(港澳碼頭)]"`). The script uses the route list's
  simplified name when the feed's `dest_tc` is the route's terminus.
- A few routes (47P, H0) have **no `*_sc` fields**. The script falls back to traditional.
- `eta: ""` with `rmk_en: "KMB Cycle"` on a joint route means that departure is KMB's: dropped, since KMB's feed has it.
  `eta: ""` otherwise, or `data: []`, means nothing is coming.
- The first stop's times are scheduled departures on the minute; the script marks them `departs`.
- English stop names are "landmark, street" and rarely carry the district ("Grand Plaza, Nathan Road" is in Mong Kok;
  KMB says "MONG KOK ..."). When a `--stop` name matches no stop on a route in some direction, `Index.place()` locates
  the name from every operator's stop names (median of the matches, ~40 ms) and the script uses the route's nearest
  boardable stop within 600 m (`PLACE_RADIUS_M`), unless that direction ends there. A note reports the distance.
- Origin/destination names in `route/CTB` are for the outbound direction; inbound runs dest → orig.

### Joint KMB/Citybus routes

Most cross-harbour routes (94 route numbers in Dec 2026: 101-118, 170-182, 3xx, 6xx, 9xx, N-routes, ...) are run by
both companies, and **each company's feed reports only its own buses** (checked on 101: at one stop KMB's feed gave
12:54/12:58/13:08 and Citybus's 12:56/13:13/13:21). Another 52 numbers (1, 2, 6, 10, 11, ...) are unrelated routes
that happen to share a number. The script tells them apart offline:
- A route is joint when a KMB variant's first and last stops are each within 1 km of a Citybus direction's. The
  operators label directions independently (KMB `I` is Citybus `O` on 101), so the pairing is by position.
- Both list the same kerbs, with names in different styles (KMB "THE CHARTERHOUSE", Citybus "South Pacific Hotel,
  Morrison Hill Road") and coordinates 13 m apart at the median (p90 47 m, max 111 m). A kerb's partner is the other
  operator's nearest stop in the paired direction within 250 m (`JOINT_LINK_M`).
- `eta`: the operator whose stop names match the query better picks the kerb, its partner is queried alongside,
  and both lists are merged (`op: "KMB+CTB"`, each ETA tagged `co`). `stop`/`nearby`: every joint route at a picked
  stop also queries the partner kerb; a stop whose routes are all covered by an already-picked partner is skipped.

## 3. MTR Bus & Feeder Bus — data.gov.hk `mtr-mtr_bus-mtr-bus-eta-data`

`POST https://rt.data.gov.hk/v1/transport/mtr/bus/getSchedule` with body `{"language": "en"|"zh", "routeName": "K76"}`.
It updates every 10 s. The spec (v1.14) and data dictionary (v1.20) were revised on 28 Sep 2026.
[API spec](https://opendata.mtr.com.hk/doc/MTR_BUS_API_Spec_v1.14.pdf) and
[data dictionary](https://opendata.mtr.com.hk/doc/MTR_BUS_DataDictionary_v1.20.pdf).

One call returns **every stop and every variant** of that route number:

```
{ routeName, routeStatusTime "yyyy/MM/dd HH:mm", status, footerRemarks, appRefreshTimeInSecond,
  busStop: [ { busStopId "K76-U010", isSuspended "0|1",
               bus: [ { busId, lineRef "K76_TSWS", isScheduled "1|0",
                        arrivalTimeInSecond, arrivalTimeText, departureTimeInSecond, departureTimeText,
                        busLocation {latitude, longitude} } ] } ],
  (deprecated: caseNumber*, routeColour, routeStatus*, busIcon, busRemark, isDelayed, busStopStatus*) }
```

Gotchas:
- Every number is a **string**. Times are seconds from now.
- `arrivalTimeInSecond == "108000"` with an empty `arrivalTimeText` marks the first stop of a non-circular route. Use `departureTimeInSecond` there.
- Negative seconds or an `"Arriving / Departed"` text mean the bus is at the stop or has just left.
- `isScheduled "1"` means timetable-based. `"0"` means real-time, and then `busLocation` is non-zero.
- `status` is `"0"` even on good responses, despite the dictionary, so it is ignored. An unknown route returns `busStop: []` with `routeStatusRemarkTitle: "Arrival time temporarily not available"`.
- `lineRef` identifies the variant and direction. It equals `LINE_UP` (direction O, stop IDs `-Uxxx`, destination is the second half of "A to B") or `LINE_DOWN` (direction I, `-Dxxx`, destination is A) in the routes CSV.
- The real-time API has **no stop names**. They come from the static CSVs below.

Static CSVs (UTF-8 with BOM), linked from the data dictionary appendix:
- `https://opendata.mtr.com.hk/data/mtr_bus_routes.csv`: `ROUTE_ID, ROUTE_NAME_CHI, ROUTE_NAME_ENG, IS_CIRCULAR, LINE_UP, LINE_DOWN, REFERENCE_ID`. There are 41 variants, and `REFERENCE_ID` such as `K66-1` tells variants of the same route apart.
- `https://opendata.mtr.com.hk/data/mtr_bus_stops.csv`: `ROUTE_ID, DIRECTION (O/I), STATION_SEQNO, STATION_ID, STATION_LATITUDE, STATION_LONGITUDE, STATION_NAME_CHI, STATION_NAME_ENG, REFERENCE_ID`. There are 855 rows and 675 unique station IDs. One `STATION_ID` can appear in several variants, sometimes with slightly different names.

There is no route-number overlap between MTR Bus and KMB or Citybus at present. The script still queries both if one ever appears.

## 4. MTR trains (Next Train) — data.gov.hk `mtr-data2-nexttrain-data`

`GET https://rt.data.gov.hk/v1/transport/mtr/getSchedule.php?line=TWL&sta=MOK[&lang=EN|TC]` returns up to 4
upcoming trains per direction for one (line, station) pair. It updates every 10 s.
[API spec v1.7](https://opendata.mtr.com.hk/doc/Next_Train_API_Spec_v1.7.pdf) and
[data dictionary v1.7](https://opendata.mtr.com.hk/doc/Next_Train_DataDictionary_v1.7.pdf), both dated 13 Mar 2025.
The lines are AEL, TCL, TML, TKL, EAL, SIL, TWL, ISL, KTL and DRL. Light Rail has its own API (section 7).

```
{ status: 1|0, message, isdelay "Y"|"N", url (special arrangements only), curr_time, sys_time,
  data: { "TWL-MOK": { curr_time, sys_time,
                       UP:   [ { seq "1".."4", dest "TSW", plat "1", time "yyyy-MM-dd HH:mm:ss", ttnt, valid, source,
                                 timeType "A"|"D" (EAL only), route ""|"RAC" (EAL only) } ],
                       DOWN: [ ... ] } } }
```

Gotchas:
- One request covers one line at one station. An interchange such as Admiralty (4 lines) needs 4 requests, which run in parallel.
- `time` is local HKT with no zone. The script computes minutes as `time - now`. `ttnt` holds real minutes, even though the dictionary calls it a "dummy" field.
- Live data uses **`timeType`** (camelCase). The dictionary says `timetype`, so the script accepts both. `D` means the time is a departure.
- An invalid (line, station) pair returns HTTP 200 with `status: 0` and `error.errorCode: "NT-204"` ("The contents are empty!").
- Special arrangements come back as `status: 0` with `message` and `url`. The script shows them as a note.
- "Data absence" is `status: 1` with a block that has no `UP`/`DOWN` and `curr_time: "-"`. This was seen on the Disneyland Resort Line at midday on 2026-12-11.
- A terminus lists only departing trains, such as Wu Kai Sha UP to Tuen Mun.
- `dest` is a station code. Names come from the static CSV below.

Static CSV `https://opendata.mtr.com.hk/data/mtr_lines_and_stations.csv` (UTF-8 BOM, **trailing blank rows**):
`Line Code, Direction, Station Code, Station ID, Chinese Name, English Name, Sequence`. It has 97 stations on 10 lines and **no coordinates**.
- `Direction` is `UT`/`DT` for the main line. Branches add a prefix: `TKS-UT`/`TKS-DT` is the LOHAS Park branch and `LMC-UT`/`LMC-DT` is Lok Ma Chau.
  A direction ending in `UT` is the API's `UP`, and one ending in `DT` is `DOWN`. Rows are in travel order by `Sequence`.
- `train --to X` uses these sequences offline. It keeps (direction, terminus) pairs where X comes after the current station and
  at or before the terminus. This filters out short trips (Tiu Keng Leng-bound trains for Yau Tong) and the wrong branch (Lo Wu
  vs Lok Ma Chau). If no line qualifies, the script answers "no direct train" without making a request.
- Line names are not in any MTR file, so `LINE_NAMES` in the script hardcodes them in English, Traditional and Simplified Chinese.
- Without coordinates, trains are not part of `nearby`. A future version could add a station coordinate table.

## 5. Green minibus (GMB) — data.gov.hk `hk-td-sm_7-real-time-arrival-data-of-gmb`

Real-time base `https://data.etagmb.gov.hk` (JSON, no key, CloudFront; no `Cache-Control` seen):

| Endpoint | Returns |
|---|---|
| `eta/stop/{stop_id}` | **every route at the stop in one request**: `data: [{route_id, route_seq, stop_seq, enabled, eta: [{eta_seq, diff (min), timestamp ISO+08:00 with ms, remarks_tc/sc/en}]}]` |
| `eta/route-stop/{route_id}/{route_seq}/{stop_seq}` | one route at one stop (not used) |
| `route/{region}/{code}`, `route-stop/{route_id}/{route_seq}`, `stop/{id}` | static, one item per request (not used: see the bulk files) |

- `remarks_en: "Scheduled"` (未開出) means the minibus has not left its terminus: shown with `*`. Other remarks (e.g. `Delayed`) are shown in brackets.
- `enabled: false` comes with `description_tc/sc/en` (e.g. a suspension): shown as the line's note.
- `route_seq` 1 runs start → end, 2 runs end → start; circular routes have only 1. A route number exists per region (HKI / KLN / NT) and one (region, number) can have several `route_id`s (special departures). Variants that serve the same stop towards the same destination are merged into one line.

Static data comes from the Transport Department's bulk XML (`https://static.data.gov.hk/td/routes-fares-xml/{ROUTE,RSTOP,STOP}_GMB.xml`, ~7 MB together, uncompressed, regenerated about weekly). Their IDs match the real-time API:
- `ROUTE_GMB.xml`: `ROUTE_ID, DISTRICT (HKI/KLN/NT), ROUTE_NAMEE/C/S, LOC_START_NAME*, LOC_END_NAME*` (names may have trailing or double spaces: squeezed).
- `RSTOP_GMB.xml`: `ROUTE_ID, ROUTE_SEQ, STOP_SEQ (1..n, no gaps: checked), STOP_ID, STOP_PICK_DROP, STOP_NAMEE/C/S`. A stop's name differs slightly per route; the most common is kept.
- `STOP_GMB.xml`: `STOP_ID, X, Y` in the **HK1980 Grid** (EPSG:2326). `hk80_to_wgs84()` converts them (inverse transverse Mercator on the International 1924 ellipsoid, then the HK80 → WGS84 shift); it agrees with the API's own WGS84 to about 1 m.
- The server sends `ETag`s. `refresh` sends `If-None-Match`, so an unchanged week costs three 304 responses.

## 6. New Lantao Bus (NLB) — data.gov.hk `nlb-bus-nlb-bus-service-v2`

Base `https://rt.data.gov.hk/v2/transport/nlb/`:

| Request | Returns |
|---|---|
| `route.php?action=list` | `{routes: [{routeId, routeNo, routeName_c/s/e "Mui Wo Ferry Pier > Tai O", overnightRoute, specialRoute}]}`. **Each `routeId` is one direction** (66 in total) |
| `stop.php?action=list&routeId=X` | `{stops: [{stopId, stopName_c/s/e, stopLocation_*, latitude, longitude (strings), fare, ...}]}` in route order |
| `stop.php?action=estimatedArrivals&routeId=X&stopId=Y&language=en` | `{estimatedArrivals: [{estimatedArrivalTime "YYYY-MM-DD HH:MM:SS", routeVariantName, departed, noGPS, wheelChair, generateTime}], message}` |

- One request per (route direction, stop). `noGPS: 1` is a timetable estimate (`*`). A non-empty `routeVariantName` (e.g. "Via: North Lantau Hospital") is shown in brackets.
- An empty list comes with a `message` such as "This route has no departure via this stop in next 60 mins".
- `refresh` re-reads the route list (one request) and fetches stop lists only for route directions that are new or renamed.

## 7. MTR Light Rail (Next Train) — data.gov.hk `mtr-lrnt_data-light-rail-nexttrain-data`

`GET https://rt.data.gov.hk/v1/transport/mtr/lrt/getSchedule?station_id=N&with_special=1` returns every route and platform at one stop
([data dictionary v1.2](https://opendata.mtr.com.hk/doc/LR_Next_Train_DataDictionary_v1.2.pdf)); `Cache-Control: max-age=10`:

```
{ status: 1 (normal) | 0 (alert/error), system_time,
  platform_list: [ { platform_id, route_list: [ { route_no, dest_en, dest_ch, time_en "3 mins"/"1 min"/"Arriving"/"Departing"/"-",
                     time_ch, arrival_departure "A"|"D", train_length, stop 0|1, special 0|1, additionalInfo1,
                     routeRemarkEng2, routeRemarkChi2 } ] } ] }
```

- Only minutes are given; the clock time shown is now + minutes. `Arriving`, `Departing` and `-` all mean under a minute.
- `special: 1` takes its route label from `additionalInfo1` (e.g. `505*`, `SPR`). `stop: 1` means the service is stopped (shown as "suspended").
- Static CSV `https://opendata.mtr.com.hk/data/light_rail_routes_and_stops.csv` (UTF-8 BOM): `Line Code, Direction (1/2), Stop Code, Stop ID, Chinese Name, English Name, Sequence`. 68 stops on 11 routes, **no coordinates** (so Light Rail is not part of `nearby`). Stop 250 was renamed Hoi Wong Road (was Tuen Mun Swimming Pool) on 5 Jul 2026.
- `lrt --to X` keeps (route, destination) pairs whose stop list reaches X after this stop. The 705/706 Tin Shui Wai loops report destinations that are no terminus in the CSV; those pass on the route alone.

## Route numbers shared between operators

`eta` looks a number up in every operator. KMB and Citybus are always both queried (and joint routes merged). Minibus and NLB numbers often repeat bus numbers (minibus 1A vs KMB 1A, NLB 3M vs KMB 3M): they are queried only when no bus route matched the stop, or when `--op gmb`/`--op nlb` asks for them; otherwise a one-line note says the number is also a minibus/NLB route. Light Rail and MTR train line codes are always queried.

## 8. Local index (`data/index.json.gz`, about 880 KB)

```
{ v: 4, built: ISO time,
  kmb: { routes: [[route,bound,st,orig_en,orig_tc,orig_sc,dest_en,dest_tc,dest_sc]],
         stops:  {id: [name_en,name_tc,name_sc,lat,lon]},
         rs:     {"route|bound|st": [stop ids in seq order]} },
  ctb: { built: ISO time of the last full sync, source_ts: route list data_timestamp it reflects,
         routes: [[route,orig_en,orig_tc,orig_sc,dest_en,dest_tc,dest_sc]],
         stops:  {id: [name_en,name_tc,name_sc,lat,lon]},
         rs:     {"route|O" / "route|I": [stop ids in seq order]} },
  mtr: { routes: [[route_id,ref_id,name_en,name_tc,is_circular,line_up,line_down]],
         stops:  [[route_id,ref_id,dir,seq,station_id,lat,lon,name_tc,name_en]] },
  train: { stations: [[line,direction,station_code,station_id,name_tc,name_en,sequence]] },
  gmb: { etag: {ROUTE, RSTOP, STOP: ETag of the TD file},
         routes: {route_id: [district,code,start_en,start_tc,start_sc,end_en,end_tc,end_sc]},
         stops:  {id: [name_en,name_tc,name_sc,lat,lon]},
         rs:     {"route_id|route_seq": [stop ids in seq order]} },
  nlb: { routes: [[routeId,routeNo,name_en,name_tc,name_sc,overnight,special]],
         stops:  {id: [name_en,name_tc,name_sc,lat,lon]},
         rs:     {routeId: [stop ids in order]} },
  lrt: { stops: [[route,direction,stop_code,stop_id,name_tc,name_en,sequence]] } }
```

- The lookup order is `$HK_ETA_DATA_DIR/index-v4.json.gz` (default `~/.cache/hk-transit-eta/`), then the bundled `data/index.json.gz`. The refreshed file's name carries the index version, so an updated skill never reads an older format, and an older copy of the skill sharing the folder never reads a newer one.
- The index counts as stale after the first 05:15 HKT following `built` (or `ctb.built`). A stale index starts a detached `refresh` once the answer has been printed, so a query never waits for it. If a route is unknown **and** the index is stale, the script refreshes synchronously once, adding only the routes the index lacks.
- `refresh` takes about 1.5 s when nothing changed: 7 bulk files in parallel, the Citybus and NLB route lists, and 3 conditional requests for the minibus files (when those changed, ~7 MB more). When Citybus has republished, it also re-crawls the ~820 Citybus route-stop lists (about a minute, in the background). It refuses to overwrite the index if upstream returns suspiciously little data.
- Maintainers run `refresh --bundle` to update the snapshot shipped with the skill. It re-crawls all Citybus data (~3,400 requests), so run it at most once in a few hours.

Files the script keeps in `$HK_ETA_DATA_DIR` (each is a cache: deleting it is always safe):

| File | Contents | Why |
|---|---|---|
| `index-v4.json.gz` | the refreshed index | newer than the bundled one |
| `index.snapshot` | the parsed index without the minibus and NLB sections, plus every stop name already normalized for matching (marshal, ~3 MB) | loads in ~12 ms instead of ~70 ms (gzip + JSON + normalizing ~18k names). Rebuilt when the index file, the script or the Python version changes |
| `index.snapshot.x` | the minibus and NLB sections and their normalized names (~2 MB) | read (~8 ms) only by queries that need them: a minibus/NLB route, or `stop`/`nearby`/`find` across all operators. Route numbers alone are in `index.snapshot`, so `eta 1A` knows 1A is also a minibus route without it |
| `rt-cache.marshal` | real-time responses of the last ≤20 s | a follow-up call about the same route or stop needs no request |
| `pycache/` | compiled bytecode, only when the skill folder is read-only | skips compiling the script on every call |
| `run/` | the warm server's socket (`s<python>-<settings>.sock`) with its `.lock` and `.started` markers, and `failed` if servers keep dying here | see §10 |

## 9. Network

- Every host keeps HTTP/1.1 connections alive, and all four support TLS 1.3. From the test machine a new connection costs ~50 ms (TCP) + ~60 ms (TLS) before the request's own round trip.
- The launcher starts connecting before it loads the index (`PREWARM`: `eta` opens 1 KMB and 2 `rt.data.gov.hk` connections, `stop`/`nearby` open 3 KMB, 6 `rt.data.gov.hk` and 2 minibus, `train` opens 2, `lrt` 1). `eta` for a minibus route opens its minibus connection once the route is known. By the time the query is resolved (~60 ms) the connections are usually up.
- Each host has a pool. A request takes a free connection. If none is free, it waits for whichever comes first: a connection another request frees, or a new one it starts dialling. A busy stop query (`stop 金鐘`: 82 requests to `rt.data.gov.hk`, 64 at a time) opened 52 connections there, not 82.
- A connection that already served a request, or sat idle for over 1 s, may have been closed by the server. If it fails, the request is retried at once on another connection, with no back-off. Other failures get the normal single retry after 0.3 s.
- Server time dominates once connected: Citybus ETA takes 200–370 ms per request on a CDN miss and ~50 ms on a hit, and KMB takes 100–300 ms on a miss.
- CDN cache lifetimes, from `Cache-Control`: Citybus `max-age=45`, Next Train and Light Rail `max-age=10`, KMB `max-age=300` (the data still changes every minute, so the script caps reuse at 20 s), MTR Bus none (POST), minibus and NLB none sent (so not reused locally). The local response cache keeps an answer for `max-age` minus `Age`, at most 20 s, so it never serves data older than the CDN would.
- `https_proxy` / `HTTPS_PROXY` (with `no_proxy`) is honoured: an `http://` proxy is used with CONNECT (basic auth from the URL). Any other proxy scheme falls back to `urllib`, without connection reuse.

## 10. Warm server

An agent usually asks several questions within a few minutes. Each cold call pays for Python start-up
and the index load (~60 ms), plus a new TCP+TLS connection per host (~110 ms, often more). The warm server
keeps both:

- After a call answered in-process, the launcher starts `hk_eta.py --serve` detached. It exits after
  10 idle minutes (`HK_ETA_SERVER_IDLE`). Starting it adds ~7 ms to that call.
- The next call's launcher finds the socket in `run/`, sends `{"argv", "key"}` as one JSON line and prints
  the `{"code","out","err"}` it gets back. It needs only `json`, `socket` and `zlib`: no core import, no
  index load. If the socket is missing, refuses or times out (25 s), the call simply runs in-process.
- Each answer is computed exactly as in-process: the same `main()` runs in a thread of the server with
  its own output buffers, so concurrent calls do not mix. Calls in flight finish before the server exits.
- The socket's name holds the Python version and a hash of every `HK_ETA_*`, proxy and `SSL_CERT_*`
  variable, so other settings get their own server. The folder is mode 700 and the socket 600.
- `key` is the core script's mtime and size. When the skill is updated, the old server steps aside at
  the first call (that call runs in-process and starts a new server).
- A changed index file (a background refresh) is reloaded at the next call: the server keys its loaded
  index like the snapshot (§8).
- The server keeps 1 KMB, 2 `rt.data.gov.hk` and 1 minibus connection open from the start, whatever the
  first command was, and before each call tops up to that command's `PREWARM` counts. Every 2 s it drops
  idle connections close to the host's keep-alive limit (KMB closes at 90 s, `rt.data.gov.hk` and the
  minibus host at 240 s; measured) or already closed, and re-dials up to the counts of the commands it
  has served. A kept connection that times out (network change,
  laptop sleep) clears that host's idle ones, so the retry dials afresh.
- If a server dies before its idle time (a sandbox that kills background processes), `run/failed` stops
  new ones for an hour: calls then work as before, cold.
- POSIX only. Set `HK_ETA_NO_SERVER=1` to turn it off.

## Environment variables

| Var | Default | Purpose |
|---|---|---|
| `HK_ETA_DATA_DIR` | `~/.cache/hk-transit-eta` | where the refreshed index and the caches are kept |
| `HK_ETA_TIMEOUT` | `3.5` | seconds per HTTP attempt (one retry on 429/5xx/network) |
| `HK_ETA_NO_AUTO_REFRESH` | unset | set to disable background and on-demand refresh (sandboxes, tests) |
| `HK_ETA_NO_CACHE` | unset | set to always fetch real-time data (no reuse of responses from the last 20 s) |
| `HK_ETA_NO_PREWARM` | unset | set to connect only when a request needs it |
| `HK_ETA_NO_SERVER` | unset | set to run every call in-process (no warm server, §10) |
| `HK_ETA_SERVER_IDLE` | `600` | seconds the warm server stays up after its last call |
