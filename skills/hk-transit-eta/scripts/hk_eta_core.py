#!/usr/bin/env python3
"""hk_eta_core.py - the code behind hk_eta.py (run that: it starts the network connections first,
and importing this file lets Python cache its compiled bytecode).

Real-time Hong Kong transit ETA for AI agents.

Covers KMB/LWB and Citybus buses (joint KMB/Citybus routes merged), MTR Bus & Feeder Bus, and
MTR trains (Next Train: 10 heavy-rail lines).

Zero dependencies (Python 3.8+ standard library). One command answers one question;
output is compact text by default, or JSON with --json.

  eta ROUTE [ROUTE ...] [--stop NAME|ID | --near LAT,LON] [--to DEST]
  train STATION [--line L] [--to STATION]   next MTR trains at a station
  stop NAME|ID             every bus route arriving at a stop
  nearby LAT LON           stops near a location, with ETAs
  route ROUTE              directions and stop lists (no network)
  find NAME                search stops by name (no network)
  refresh                  re-download the static route/stop index

Static data (routes, stops, route-stop sequences) is kept in a local index so that
name resolution never costs a network round trip. Only real-time calls hit the
network, and they run in parallel.
"""

import argparse
import gzip
import json
import math
import os
import re
import socket
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

# Imported where used, to keep start-up short: csv/io (refresh), difflib (typo hints), ssl and
# http.client (by the connection threads, while the main thread loads the index).

HKT = timezone(timedelta(hours=8))
SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
SKILL_DIR = os.path.dirname(SCRIPTS_DIR)
BUNDLED_INDEX = os.path.join(SKILL_DIR, "data", "index.json.gz")
CACHE_DIR = os.environ.get("HK_ETA_DATA_DIR") or os.path.join(
    os.path.expanduser("~"), ".cache", "hk-transit-eta")
LOCK_FILE = os.path.join(CACHE_DIR, ".refresh.lock")
RT_CACHE = os.path.join(CACHE_DIR, "rt-cache.marshal")
SNAPSHOT = os.path.join(CACHE_DIR, "index.snapshot")  # parsed index + normalized names (marshal)
RT_CACHE_MAX_S = 20  # real-time responses are reused at most this long (and never past the API's max-age)

KMB_BASE = "https://data.etabus.gov.hk/v1/transport/kmb"
CTB_BASE = "https://rt.data.gov.hk/v2/transport/citybus"
MTR_BUS_API = "https://rt.data.gov.hk/v1/transport/mtr/bus/getSchedule"
MTR_ROUTES_CSV = "https://opendata.mtr.com.hk/data/mtr_bus_routes.csv"
MTR_STOPS_CSV = "https://opendata.mtr.com.hk/data/mtr_bus_stops.csv"
NEXT_TRAIN_API = "https://rt.data.gov.hk/v1/transport/mtr/getSchedule.php"
MTR_LINES_CSV = "https://opendata.mtr.com.hk/data/mtr_lines_and_stations.csv"
GMB_BASE = "https://data.etagmb.gov.hk"  # green minibus real-time
TD_GMB_XML = "https://static.data.gov.hk/td/routes-fares-xml/%s_GMB.xml"  # ROUTE / RSTOP / STOP (TD bulk files)
NLB_BASE = "https://rt.data.gov.hk/v2/transport/nlb"
LRT_API = "https://rt.data.gov.hk/v1/transport/mtr/lrt/getSchedule"
LRT_CSV = "https://opendata.mtr.com.hk/data/light_rail_routes_and_stops.csv"
GMB_REGIONS = {"HKI": ("HK Island", "港島", "港岛"), "KLN": ("Kowloon", "九龍", "九龙"),
               "NT": ("New Territories", "新界", "新界")}
# Line names are not in any MTR file; codes per Next Train data dictionary v1.7.
LINE_NAMES = {
    "AEL": ("Airport Express", "機場快綫", "机场快线"),
    "TCL": ("Tung Chung Line", "東涌綫", "东涌线"),
    "TML": ("Tuen Ma Line", "屯馬綫", "屯马线"),
    "TKL": ("Tseung Kwan O Line", "將軍澳綫", "将军澳线"),
    "EAL": ("East Rail Line", "東鐵綫", "东铁线"),
    "SIL": ("South Island Line", "南港島綫", "南港岛线"),
    "TWL": ("Tsuen Wan Line", "荃灣綫", "荃湾线"),
    "ISL": ("Island Line", "港島綫", "港岛线"),
    "KTL": ("Kwun Tong Line", "觀塘綫", "观塘线"),
    "DRL": ("Disneyland Resort Line", "迪士尼綫", "迪士尼线"),
}
USER_AGENT = "hk-transit-eta/1.0"
TIMEOUT = float(os.environ.get("HK_ETA_TIMEOUT", "3.5"))  # per attempt; one retry
INDEX_VERSION = 4
# Versioned name: a cache written by an older version is never parsed only to be rejected.
CACHE_INDEX = os.path.join(CACHE_DIR, "index-v%d.json.gz" % INDEX_VERSION)
# A refresh is rejected below these counts (protects the index from a partial upstream outage).
MIN_COUNTS = {"kmb_routes": 500, "kmb_stops": 3000, "kmb_rs": 500, "mtr_routes": 10, "mtr_stops": 200,
              "train_stations": 50, "ctb_routes": 300, "ctb_stops": 2000, "ctb_rs": 500,
              "gmb_routes": 400, "gmb_stops": 3000, "nlb_routes": 30, "nlb_stops": 100, "lrt_stops": 50}
FANOUT = 64           # parallel requests for stop/nearby; Citybus answers one (stop, route) per request (~250 ms)
CRAWL_WORKERS = 6     # the Citybus static crawl runs in the background: keep it gentle
CTB_STOP_BUDGET = 60  # max Citybus ETA requests per stop/nearby query (busy stops serve 60+ routes)
JOINT_LINK_M = 250    # KMB and Citybus list the same kerb up to ~110 m apart on joint routes
PLACE_RADIUS_M = 600  # a place name that matches no stop on the route: use its stops this close to the place

LANG_IDX = {"en": 0, "tc": 1, "sc": 2}
TEXT = {
    "en": {"min": "min", "arriving": "arriving", "departing": "departing", "none": "no ETA",
           "dep": "departs", "susp": "suspended", "not_running": "no ETA (not running now)",
           "idle": "no ETA now", "via_rac": "via Racecourse", "plat": "plat"},
    "tc": {"min": "分鐘", "arriving": "即將到達", "departing": "即將開出", "none": "暫無班次",
           "dep": "開出", "susp": "暫停服務", "not_running": "暫無班次（現時不在服務時間）",
           "idle": "暫無班次", "via_rac": "經馬場", "plat": "月台"},
    "sc": {"min": "分钟", "arriving": "即将到达", "departing": "即将开出", "none": "暂无班次",
           "dep": "开出", "susp": "暂停服务", "not_running": "暂无班次（现时不在服务时间）",
           "idle": "暂无班次", "via_rac": "经马场", "plat": "月台"},
}


# --------------------------------------------------------------------------- utils

def now_hkt():
    return datetime.now(HKT)


# --------------------------------------------------------------------------- HTTP
# Every API host keeps HTTP/1.1 connections alive. A new HTTPS connection costs three round trips
# (TCP, TLS, then the request); a kept-alive one costs one. So each host gets a pool of connections,
# the CLI starts dialling before it has loaded the index (prewarm), and a request that finds no free
# connection takes whichever comes first: a connection another request frees, or one it dials.

KMB_HOST = "data.etabus.gov.hk"
RT_HOST = "rt.data.gov.hk"  # Citybus, NLB, MTR Bus, MTR trains and Light Rail
GMB_HOST = "data.etagmb.gov.hk"
PREWARM = {"eta": {KMB_HOST: 1, RT_HOST: 2}, "train": {RT_HOST: 2}, "lrt": {RT_HOST: 1},
           "stop": {KMB_HOST: 3, RT_HOST: 6, GMB_HOST: 2}, "nearby": {KMB_HOST: 3, RT_HOST: 6, GMB_HOST: 2}}
RETRY_STATUS = (429, 500, 502, 503, 504)
_ctx = None
_ctx_lock = threading.Lock()
_pools = {}
_pools_lock = threading.Lock()


def ssl_context():
    global _ctx
    with _ctx_lock:
        if _ctx is None:
            import ssl
            ctx = ssl.create_default_context()
            ctx.set_alpn_protocols(["http/1.1"])
            _ctx = ctx
        return _ctx


def https_proxy(host):
    """The HTTPS proxy from the environment for host: (host, port, headers); None to connect directly;
    False for a proxy only urllib can use (not an http:// URL)."""
    if not (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")):
        return None
    import urllib.request
    from urllib.parse import unquote, urlsplit
    url = urllib.request.getproxies_environment().get("https")
    if not url or urllib.request.proxy_bypass_environment(host):
        return None
    u = urlsplit(url if "://" in url else "http://" + url)
    if u.scheme != "http" or not u.hostname:
        return False
    headers = {}
    if u.username:
        import base64
        cred = ("%s:%s" % (unquote(u.username), unquote(u.password or ""))).encode()
        headers["Proxy-Authorization"] = "Basic " + base64.b64encode(cred).decode()
    return u.hostname, u.port or 80, headers


class Pool:
    """Kept-alive HTTPS connections to one host."""

    def __init__(self, host):
        self.host = host
        self.proxy = https_proxy(host)
        self.idle = []
        self.cv = threading.Condition()
        self.dialing = self.waiting = self.failures = 0
        self.error, self.failed_at = None, 0.0

    def connect(self):
        import http.client
        ctx = ssl_context()
        if self.proxy:
            conn = http.client.HTTPSConnection(self.proxy[0], self.proxy[1], timeout=TIMEOUT, context=ctx)
            conn.set_tunnel(self.host, 443, self.proxy[2])
            conn.connect()
            return conn
        sock = socket.create_connection((self.host, 443), TIMEOUT)
        try:
            conn = http.client.HTTPSConnection(self.host, timeout=TIMEOUT, context=ctx)
            conn.sock = ctx.wrap_socket(sock, server_hostname=self.host)
            return conn
        except BaseException:
            sock.close()
            raise

    def _dial(self):
        conn = err = None
        try:
            conn = self.connect()
        except Exception as e:  # noqa: BLE001 - handed to the waiting requests
            err = e
        with self.cv:
            self.dialing -= 1
            if conn is not None:
                conn.idle_since = time.monotonic()
                self.idle.append(conn)
                self.cv.notify()
            else:
                self.error, self.failures, self.failed_at = err, self.failures + 1, time.monotonic()
                self.cv.notify_all()

    def dial(self):  # with self.cv held
        self.dialing += 1
        threading.Thread(target=self._dial, daemon=True).start()

    def warm(self, n):
        with self.cv:
            for _ in range(n - self.dialing - len(self.idle)):
                self.dial()

    def get(self, timeout):
        deadline = time.monotonic() + timeout
        with self.cv:
            self.waiting += 1
            failures = self.failures
            try:
                while not self.idle:
                    if self.failures != failures:  # a dial failed while we waited
                        raise ConnectionError(str(self.error) or self.error.__class__.__name__)
                    if self.dialing < self.waiting:
                        self.dial()
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise TimeoutError("no connection to %s in %.1fs" % (self.host, timeout))
                    self.cv.wait(left)
                return self.idle.pop()
            finally:
                self.waiting -= 1

    def request(self, method, path, body, headers, timeout):
        for attempt in (0, 1):
            conn = self.get(timeout)
            # A connection that already served a request, or sat idle, may have been closed by the server.
            maybe_closed = getattr(conn, "reused", False) or time.monotonic() - conn.idle_since > 1
            try:
                conn.timeout = timeout
                if conn.sock is not None:
                    conn.sock.settimeout(timeout)
                conn.request(method, path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read()
            except Exception as e:
                conn.close()
                if maybe_closed and isinstance(e, socket.timeout):
                    # A kept connection that went silent (network change, sleep): the other idle ones
                    # probably did too, so the caller's retry should dial afresh.
                    with self.cv:
                        for c in self.idle:
                            c.close()
                        self.idle.clear()
                elif attempt == 0 and maybe_closed:
                    continue  # closed by the server: at once, on another connection
                raise
            if resp.will_close:
                conn.close()
            else:
                conn.reused, conn.idle_since = True, time.monotonic()
                with self.cv:
                    self.idle.append(conn)
                    self.cv.notify()
            return resp.status, resp.getheader, raw


def pool(host):
    with _pools_lock:
        p = _pools.get(host)
        if p is None:
            p = _pools[host] = Pool(host)
        return p


def prewarm(argv):
    """CLI entry: start connecting to the hosts the command will need, so the connections are up by
    the time the index is loaded and the query resolved."""
    plan = PREWARM.get(next((a for a in argv if not a.startswith("-")), ""))
    if not plan or os.environ.get("HK_ETA_NO_PREWARM"):
        return
    threading.Thread(target=ssl_context, daemon=True).start()  # TLS setup alongside the TCP handshakes
    for host, n in plan.items():
        p = pool(host)
        if p.proxy is not False:
            p.warm(n)


def fetch_urllib(url, data, headers, timeout):
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(urllib.request.Request(url, data=data, headers=headers),
                                    timeout=timeout) as resp:
            return resp.status, resp.headers.get, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get, b""


def fetch(url, data, headers, timeout, hops=3):
    """(status, header getter, body) for one HTTP exchange; follows redirects."""
    host, _, path = url.partition("://")[2].partition("/")
    p = pool(host) if url.startswith("https://") and ":" not in host else None
    if p is None or p.proxy is False:
        return fetch_urllib(url, data, headers, timeout)
    status, header, raw = p.request("GET" if data is None else "POST", "/" + path, data, headers, timeout)
    if status in (301, 302, 303, 307, 308) and header("Location") and hops:
        from urllib.parse import urljoin
        return fetch(urljoin(url, header("Location")), None if status == 303 else data, headers, timeout,
                     hops - 1)
    return status, header, raw


class RtCache:
    """Real-time responses, reused for as long as the API's own CDN would serve them (Cache-Control
    max-age minus Age), at most RT_CACHE_MAX_S: a follow-up call about the same route or stop costs
    no round trip. Shared between runs through one small file in the cache folder."""

    def __init__(self, path):
        self.path, self.items, self.new = path, None, {}
        self.lock = threading.Lock()

    @staticmethod
    def read(path, now):
        import marshal
        try:
            with open(path, "rb") as f:
                d = marshal.loads(f.read())  # loads(read()): load(f) is ~8x slower
            return {k: v for k, v in d.items() if v[0] > now}
        except (OSError, ValueError, EOFError, TypeError, AttributeError):
            return {}

    def get(self, key):
        if os.environ.get("HK_ETA_NO_CACHE"):
            return None
        now = time.time()
        with self.lock:
            if self.items is None:
                self.items = self.read(self.path, now)
            hit = self.items.get(key)
        return hit[1] if hit and hit[0] > now else None

    def put(self, key, raw, header):
        m = re.search(r"max-age=(\d+)", header("Cache-Control") or "")
        try:
            ttl = min(int(m.group(1)) - int(header("Age") or 0), RT_CACHE_MAX_S) if m else 0
        except ValueError:
            ttl = 0
        if ttl >= 2:
            with self.lock:
                self.new[key] = (time.time() + ttl, raw)
                if self.items is not None:
                    self.items[key] = self.new[key]

    def flush(self):
        """Merge this run's responses into the file (after the answer is printed)."""
        if not self.new or os.environ.get("HK_ETA_NO_CACHE"):
            return
        import marshal
        now = time.time()
        d = self.read(self.path, now)
        d.update((k, v) for k, v in self.new.items() if v[0] > now)
        self.new = {}
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = "%s.%d.tmp" % (self.path, os.getpid())
            with open(tmp, "wb") as f:
                marshal.dump(d, f)
            os.replace(tmp, self.path)
        except OSError:
            pass


rt_cache = RtCache(RT_CACHE)


def http(url, body=None, timeout=TIMEOUT, retries=1, cache=False):
    """GET (or POST JSON when body is given); gzip-aware; retries once on 429/5xx/network.
    cache: serve and keep real-time responses in rt_cache."""
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip", "Accept": "application/json"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    key = url if data is None else url + " " + data.decode()
    if cache:
        hit = rt_cache.get(key)
        if hit is not None:
            return hit
    last = None
    for attempt in range(retries + 1):
        try:
            status, header, raw = fetch(url, data, headers, timeout)
            if 200 <= status < 300:
                raw = gzip.decompress(raw) if header("Content-Encoding") == "gzip" else raw
                if cache:
                    rt_cache.put(key, raw, header)
                return raw
            last = "HTTP %s" % status
            if status not in RETRY_STATUS:
                break
        except Exception as e:  # noqa: BLE001 - timeout, DNS, TLS
            last = str(e) or e.__class__.__name__
        if attempt < retries:
            time.sleep(0.3 * (attempt + 1))
    raise RuntimeError("%s -> %s" % (url.split("//", 1)[-1], last))


def pmap(fn, items, workers=16):
    """Parallel map on plain threads; exceptions are returned in place of results."""
    items = list(items)
    out = [None] * len(items)

    def safe(i):
        try:
            out[i] = fn(items[i])
        except Exception as e:  # noqa: BLE001
            out[i] = e

    if len(items) <= 1:
        for i in range(len(items)):
            safe(i)
        return out
    todo = iter(range(len(items)))
    lock = threading.Lock()

    def worker():
        while True:
            with lock:
                i = next(todo, None)
            if i is None:
                return
            safe(i)

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(workers, len(items)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return out


class Miss(str):
    """A 'nothing matched' note. Dropped when another operator with the same route number matched."""


def median(xs):
    xs = sorted(xs)
    n = len(xs)
    return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def dist_m(lat1, lon1, lat2, lon2):
    """Equirectangular distance in metres; accurate to <0.1% at city scale."""
    x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
    y = math.radians(lat2 - lat1)
    return 6371000.0 * math.hypot(x, y)


def hk80_to_wgs84(e, n):
    """HK1980 Grid easting/northing (metres) to WGS84 lat/lon: inverse transverse Mercator on the
    International 1924 ellipsoid, then the HK80 -> WGS84 datum shift. About 1 m off within Hong Kong."""
    a, e2 = 6378388.0, 6.722670022e-3
    n0, e0 = 819069.80, 836694.05
    lat0, lon0 = math.radians(22 + 18 / 60 + 43.68 / 3600), math.radians(114 + 10 / 60 + 42.80 / 3600)
    a0, a2, a4 = 1 - e2 / 4 - 3 * e2 * e2 / 64, 3 / 8 * (e2 + e2 * e2 / 4), 15 / 256 * e2 * e2

    def arc(p):
        return a * (a0 * p - a2 * math.sin(2 * p) + a4 * math.sin(4 * p))
    target, p = n - n0 + arc(lat0), lat0
    for _ in range(6):
        p += (target - arc(p)) / (a * (1 - e2) / (1 - e2 * math.sin(p) ** 2) ** 1.5)
    sp = math.sin(p)
    nu, rho = a / math.sqrt(1 - e2 * sp * sp), a * (1 - e2) / (1 - e2 * sp * sp) ** 1.5
    t, de = math.tan(p), e - e0
    lat = p - t / rho * de * de / (2 * nu)
    lon = lon0 + de / (nu * math.cos(p)) - de ** 3 / (6 * nu ** 3 * math.cos(p)) * (nu / rho + 2 * t * t)
    return round(math.degrees(lat) - 5.5 / 3600, 6), round(math.degrees(lon) + 8.8 / 3600, 6)


def route_sort_key(r):
    m = re.match(r"([A-Z]*)(\d*)(.*)", r)
    return (m.group(1), int(m.group(2) or 0), m.group(3))


# ------------------------------------------------------------------- name matching

CJK = re.compile(r"[㐀-鿿]")
ABBR = {
    "stn": "station", "sta": "station", "rd": "road", "st": "street", "est": "estate",
    "ctr": "centre", "center": "centre", "cntr": "centre", "bt": "bus terminus",
    "terminal": "terminus", "hosp": "hospital", "sch": "school", "bldg": "building",
    "ave": "avenue", "pk": "park", "sq": "square", "ind": "industrial", "intl": "international",
    "mkt": "market", "plz": "plaza", "gdn": "garden", "gdns": "gardens", "hse": "house",
    "ct": "court", "blvd": "boulevard", "pt": "point", "mtn": "mountain", "hq": "headquarters",
}


NON_ALNUM = re.compile(r"[^a-z0-9]+")
ZH_PUNCT = re.compile(r"[\s()\[\]\-/,.、，·]+")
_EN = {}  # name -> (normalized, without spaces, words); names repeat across queries and calls
_ZH = {}


def norm_en(s):
    s = NON_ALNUM.sub(" ", (s or "").lower().replace("'", ""))
    return " ".join(ABBR.get(t, t) for t in s.split())


def norm_zh(s):
    s = (s or "").replace("邨", "村").replace("綫", "線").replace("（", "(").replace("）", ")")
    return ZH_PUNCT.sub("", s)


def en_form(s):
    f = _EN.get(s)
    if f is None:
        n = norm_en(s)
        f = _EN[s] = (n, n.replace(" ", ""), n.split())
    return f


def zh_form(s):
    f = _ZH.get(s)
    if f is None:
        f = _ZH[s] = norm_zh(s)
    return f


def matcher(q):
    """A scorer for one query over (en, tc, sc) names: 100 exact, 85 prefix, 70 all words, 55 loose, 0."""
    if not q:
        return lambda names: 0
    if CJK.search(q):
        qn = norm_zh(q)

        def zh(names):
            best = 0
            for n in names[1:3]:
                nn = zh_form(n)
                if not nn or qn not in nn:
                    continue
                if nn == qn:
                    return 100
                best = max(best, 85 if nn.startswith(qn) else 70)
            return best
        return zh
    qn, qflat, qwords = en_form(q)
    if not qn:
        return lambda names: 0
    qprefix = qn + " "

    def en(names):
        nn, flat, words = en_form(names[0])
        if not nn:
            return 0
        loose = qflat in flat
        if not loose and not all(x in flat for x in qwords):
            return 0  # quick reject: every other test implies one of these two
        if nn == qn:
            return 100
        if nn.startswith(qprefix):
            return 85
        if all(any(t.startswith(x) for t in words) for x in qwords):
            return 70
        return 55 if loose else 0
    return en


def score(q, names):
    return matcher(q)(names)


ACRONYM_SKIP = {"of", "and", "the"}


def rank(q, items):
    """items: iterable of (key, names). Returns [(score, key)] best first. A one-word query with no
    word match is also tried as initials (score 60, above a loose 55 substring hit such as 'tst' in
    'PITT STREET'): 'hkust' finds 'Hong Kong University of Science and Technology', 'tst' 'Tsim Sha Tsui'."""
    m = matcher(q)
    items = items if isinstance(items, list) else list(items)
    out = []
    for key, names in items:
        s = m(names)
        if s:
            out.append((s, len(names[0] or ""), key))
    acr = q.strip().lower()
    if all(x[0] < 70 for x in out) and acr.isalpha() and acr.isascii() and 3 <= len(acr) <= 6:
        for key, names in items:
            words = en_form(names[0])[2]
            if "".join(w[0] for w in words if w not in ACRONYM_SKIP).startswith(acr):
                out.append((60, len(names[0] or ""), key))
    out.sort(key=lambda x: (-x[0], x[1]))
    return [(s, k) for s, _, k in out]


def top_tier(ranked, cap, floor=None):
    if not ranked:
        return []
    best = ranked[0][0] if floor is None else floor
    return [k for s, k in ranked if s >= best - 15][:cap]


# ------------------------------------------------------------------- static index

def crawl(fn, items, batch=48):
    """pmap in small batches at a polite pace; stops early if upstream starts refusing requests.
    (Citybus sits behind a CloudFront rate limit that blocks the client IP for minutes.)"""
    out = []
    for i in range(0, len(items), batch):
        chunk = pmap(fn, items[i:i + batch], workers=CRAWL_WORKERS)
        out += chunk
        bad = [x for x in chunk if isinstance(x, Exception)]
        if len(bad) > len(chunk) // 2:
            raise RuntimeError("crawl stopped, %d of %d requests failed (%s)" % (len(bad), len(chunk), bad[0]))
    return out


def build_ctb(prev=None, quick=False, force=False):
    """Citybus static data. There are no bulk endpoints: route-stop lists are one request per route and
    direction (~820) and stop details one per stop (~2,600). So the route-stop lists are re-crawled only
    when the route list's data_timestamp changes (Citybus republishes in batches, about weekly), and
    stop details are fetched only for stop IDs not seen before. A typical refresh costs one request.
    quick=True only adds routes `prev` lacks (a fast catch-up for a brand-new route); force=True
    re-crawls everything (maintainers, when rebuilding the bundled snapshot)."""
    prev = prev or {}
    prev_rs, prev_stops = prev.get("rs") or {}, prev.get("stops") or {}
    rows = json.loads(http(CTB_BASE + "/route/CTB", timeout=30)).get("data") or []

    def names(x, f):  # a few routes/stops have no *_sc fields (e.g. 47P, H0): fall back to traditional
        return [x.get(f + "_en") or "", x.get(f + "_tc") or "", x.get(f + "_sc") or x.get(f + "_tc") or ""]

    routes = [[r["route"]] + names(r, "orig") + names(r, "dest") for r in rows if r.get("route")]
    route_ids = {r[0] for r in routes}
    source_ts = max((r.get("data_timestamp") or "" for r in rows), default="")
    all_routes = force or not prev_rs or (not quick and prev.get("source_ts") != source_ts)
    known = {k.split("|", 1)[0] for k in prev_rs}
    jobs = [(r, d) for r in sorted(route_ids) for d in "OI" if all_routes or r not in known]

    def route_stops(job):
        url = "%s/route-stop/CTB/%s/%s" % (CTB_BASE, job[0], "outbound" if job[1] == "O" else "inbound")
        return json.loads(http(url, timeout=15, retries=2)).get("data") or []

    rs = {k: v for k, v in prev_rs.items() if k.split("|", 1)[0] in route_ids}
    failed = 0
    for (route, d), x in zip(jobs, crawl(route_stops, jobs)):
        key = "%s|%s" % (route, d)
        if isinstance(x, Exception):
            failed += 1  # keep the previous list, if any
            continue
        ids = [s["stop"] for s in sorted(x, key=lambda s: int(s["seq"]))]
        if ids:
            rs[key] = ids
        else:
            rs.pop(key, None)  # e.g. circular routes have no inbound list
    if failed > max(10, len(jobs) // 20):
        raise RuntimeError("Citybus route-stop crawl failed for %d of %d lists" % (failed, len(jobs)))

    need = sorted({s for ids in rs.values() for s in ids})
    stops = {} if force else {s: prev_stops[s] for s in need if s in prev_stops}
    todo = [s for s in need if s not in stops]
    for sid, x in zip(todo, crawl(lambda s: json.loads(http(CTB_BASE + "/stop/" + s, timeout=15, retries=2)), todo)):
        x = x.get("data") if isinstance(x, dict) else None
        if x and x.get("lat"):
            stops[sid] = names(x, "name") + [round(float(x["lat"]), 6), round(float(x["long"]), 6)]
    missing = sum(1 for s in need if s not in stops)
    if missing > max(10, len(need) // 20):
        raise RuntimeError("Citybus stop crawl failed for %d of %d stops" % (missing, len(need)))
    synced = all_routes and not failed  # else the next refresh tries the full crawl again
    return {"built": prev.get("built", "") if quick and prev_rs else now_hkt().isoformat(timespec="seconds"),
            "source_ts": source_ts if synced else prev.get("source_ts", ""),
            "routes": routes, "stops": stops, "rs": rs}


def http_static(url, etag=None, timeout=30):
    """(body, ETag) of a bulk file; body is None when the server says it has not changed (304)."""
    headers = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"}
    if etag:
        headers["If-None-Match"] = etag
    last = None
    for attempt in range(2):
        try:
            status, header, raw = fetch(url, None, headers, timeout)
            if status == 304:
                return None, etag
            if 200 <= status < 300:
                return (gzip.decompress(raw) if header("Content-Encoding") == "gzip" else raw), header("ETag")
            last = "HTTP %s" % status
        except Exception as e:  # noqa: BLE001
            last = str(e) or e.__class__.__name__
        time.sleep(0.3)
    raise RuntimeError("%s -> %s" % (url.split("//", 1)[-1], last))


def build_gmb(prev=None):
    """Green minibus routes and stops from the Transport Department's three bulk XML files (~7 MB),
    which use the same route and stop IDs as the GMB real-time API. They change about weekly, so
    a refresh downloads them only when their ETags change."""
    import xml.etree.ElementTree as ET
    from collections import Counter
    files = ("ROUTE", "RSTOP", "STOP")
    etags = (prev or {}).get("etag") or {}
    got = dict(zip(files, pmap(lambda f: http_static(TD_GMB_XML % f, etags.get(f) if prev else None), files)))
    errors = [v for v in got.values() if isinstance(v, Exception)]
    if errors:
        raise errors[0]
    if all(body is None for body, _ in got.values()):
        return prev
    for f in files:  # partly unchanged: the unchanged files are needed too
        if got[f][0] is None:
            got[f] = http_static(TD_GMB_XML % f)

    def rows(raw):
        return [{c.tag: " ".join((c.text or "").split()) for c in e} for e in ET.fromstring(raw)]

    routes = {r["ROUTE_ID"]: [r["DISTRICT"], r["ROUTE_NAMEE"], r["LOC_START_NAMEE"], r["LOC_START_NAMEC"],
                              r["LOC_START_NAMES"], r["LOC_END_NAMEE"], r["LOC_END_NAMEC"], r["LOC_END_NAMES"]]
              for r in rows(got["ROUTE"][0]) if r.get("ROUTE_ID")}
    seqs, names = {}, {}
    for r in rows(got["RSTOP"][0]):
        if r.get("ROUTE_ID") in routes:
            seqs.setdefault("%s|%s" % (r["ROUTE_ID"], r["ROUTE_SEQ"]), []).append((int(r["STOP_SEQ"]), r["STOP_ID"]))
            names.setdefault(r["STOP_ID"], Counter())[(r["STOP_NAMEE"], r["STOP_NAMEC"], r["STOP_NAMES"])] += 1
    xy = {r["STOP_ID"]: (float(r["X"]), float(r["Y"])) for r in rows(got["STOP"][0]) if r.get("X") and r.get("Y")}
    stops = {sid: list(c.most_common(1)[0][0]) + list(hk80_to_wgs84(*xy[sid])) for sid, c in names.items() if sid in xy}
    rs = {k: [sid for _, sid in sorted(v) if sid in stops] for k, v in seqs.items()}
    return {"etag": {f: got[f][1] for f in files}, "routes": routes, "stops": stops,
            "rs": {k: v for k, v in rs.items() if len(v) > 1}}


def build_nlb(prev=None, force=False):
    """New Lantao Bus: the route list, then one stop list per route direction (~70 requests). A refresh
    re-crawls only route directions that are new or renamed since `prev`."""
    got = json.loads(http(NLB_BASE + "/route.php?action=list", timeout=15)).get("routes") or []
    routes = [[str(r["routeId"]), r["routeNo"], r["routeName_e"], r["routeName_c"], r["routeName_s"],
               int(r.get("overnightRoute") or 0), int(r.get("specialRoute") or 0)] for r in got]
    prev = {} if force else (prev or {})
    old = {r[0]: r for r in prev.get("routes") or []}
    rs = {r[0]: prev["rs"][r[0]] for r in routes if old.get(r[0]) == r and r[0] in (prev.get("rs") or {})}
    stops = {sid: prev["stops"][sid] for ids in rs.values() for sid in ids if sid in prev["stops"]}
    todo = [r[0] for r in routes if r[0] not in rs]
    lists = crawl(lambda rid: json.loads(http("%s/stop.php?action=list&routeId=%s" % (NLB_BASE, rid),
                                              timeout=15, retries=2)).get("stops") or [], todo)
    for rid, got in zip(todo, lists):
        if isinstance(got, Exception):
            raise RuntimeError("NLB route %s stop list: %s" % (rid, got))
        rs[rid] = [str(x["stopId"]) for x in got]
        for x in got:
            stops[str(x["stopId"])] = [" ".join(x["stopName_" + k].split()) for k in "ecs"] + [
                round(float(x["latitude"]), 6), round(float(x["longitude"]), 6)]
    return {"routes": routes, "stops": stops, "rs": rs}


def build_index(prev=None, ctb_quick=False, ctb_force=False):
    """Download static data for every source and build the compact index. KMB and MTR publish bulk files
    (~1.5 s); the Citybus crawl runs alongside them (see build_ctb). `prev` is the previous index."""
    prev_ctb = (prev or {}).get("ctb")
    jobs = {
        "routes": lambda: json.loads(http(KMB_BASE + "/route/", timeout=30)),
        "stops": lambda: json.loads(http(KMB_BASE + "/stop/", timeout=30)),
        "rs": lambda: json.loads(http(KMB_BASE + "/route-stop/", timeout=30)),
        "mroutes": lambda: http(MTR_ROUTES_CSV, timeout=30).decode("utf-8-sig"),
        "mstops": lambda: http(MTR_STOPS_CSV, timeout=30).decode("utf-8-sig"),
        "tstations": lambda: http(MTR_LINES_CSV, timeout=30).decode("utf-8-sig"),
        "ctb": lambda: build_ctb(prev_ctb, ctb_quick, ctb_force),
        "gmb": lambda: build_gmb(None if ctb_force else (prev or {}).get("gmb")),
        "nlb": lambda: build_nlb((prev or {}).get("nlb"), ctb_force),
        "lrt": lambda: http(LRT_CSV, timeout=30).decode("utf-8-sig"),
    }
    keys = list(jobs)
    res = dict(zip(keys, pmap(lambda k: jobs[k](), keys)))
    errors = {k: v for k, v in res.items() if isinstance(v, Exception)}
    if errors:
        raise RuntimeError("refresh failed: " + "; ".join("%s: %s" % kv for kv in errors.items()))

    routes = [[r["route"], r["bound"], str(r["service_type"]), r["orig_en"], r["orig_tc"],
               r["orig_sc"], r["dest_en"], r["dest_tc"], r["dest_sc"]] for r in res["routes"]["data"]]
    stops = {s["stop"]: [s["name_en"], s["name_tc"], s["name_sc"],
                         round(float(s["lat"]), 6), round(float(s["long"]), 6)]
             for s in res["stops"]["data"]}
    rs = {}
    for r in sorted(res["rs"]["data"], key=lambda r: int(r["seq"])):
        rs.setdefault("%s|%s|%s" % (r["route"], r["bound"], r["service_type"]), []).append(r["stop"])

    import csv
    import io

    def rows(text):
        return [{k.strip(): (v or "").strip() for k, v in row.items() if k}
                for row in csv.DictReader(io.StringIO(text))]

    mroutes = [[r["ROUTE_ID"], r["REFERENCE_ID"], r["ROUTE_NAME_ENG"], r["ROUTE_NAME_CHI"],
                r["IS_CIRCULAR"] == "1", r["LINE_UP"], r["LINE_DOWN"]] for r in rows(res["mroutes"])
               if r.get("ROUTE_ID")]
    mstops = [[r["ROUTE_ID"], r["REFERENCE_ID"], r["DIRECTION"], int(float(r["STATION_SEQNO"])),
               r["STATION_ID"], float(r["STATION_LATITUDE"]), float(r["STATION_LONGITUDE"]),
               r["STATION_NAME_CHI"], r["STATION_NAME_ENG"]] for r in rows(res["mstops"]) if r.get("STATION_ID")]
    # Line Code, Direction (UT/DT, branches like TKS-UT, LMC-DT), Station Code, Station ID, names, Sequence.
    tstations = [[r["Line Code"], r["Direction"], r["Station Code"], r["Station ID"], r["Chinese Name"],
                  r["English Name"], float(r["Sequence"] or 0)]
                 for r in rows(res["tstations"]) if r.get("Line Code") and r.get("Station Code")]
    # Light Rail: Line Code (route), Direction (1/2), Stop Code, Stop ID, names, Sequence. No coordinates.
    lrt = [[r["Line Code"], r["Direction"], r["Stop Code"], r["Stop ID"], r["Chinese Name"], r["English Name"],
            float(r["Sequence"] or 0)] for r in rows(res["lrt"]) if r.get("Line Code") and r.get("Stop ID")]
    gmb, nlb = res["gmb"], res["nlb"]

    ctb = res["ctb"]
    counts = {"kmb_routes": len(routes), "kmb_stops": len(stops), "kmb_rs": len(rs),
              "mtr_routes": len(mroutes), "mtr_stops": len(mstops), "train_stations": len(tstations),
              "ctb_routes": len(ctb["routes"]), "ctb_stops": len(ctb["stops"]), "ctb_rs": len(ctb["rs"]),
              "gmb_routes": len(gmb["routes"]), "gmb_stops": len(gmb["stops"]), "nlb_routes": len(nlb["routes"]),
              "nlb_stops": len(nlb["stops"]), "lrt_stops": len({x[3] for x in lrt})}
    low = [k for k, n in counts.items() if n < MIN_COUNTS[k]]
    if low:
        raise RuntimeError("refresh aborted: upstream returned too little data (%s)" % ", ".join(low))
    return {"v": INDEX_VERSION, "built": now_hkt().isoformat(timespec="seconds"),
            "kmb": {"routes": routes, "stops": stops, "rs": rs},
            "ctb": ctb,
            "mtr": {"routes": mroutes, "stops": mstops},
            "train": {"stations": tstations},
            "gmb": gmb, "nlb": nlb, "lrt": {"stops": lrt}}


def write_index(d, path):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.%d.tmp" % (path, os.getpid())
    with gzip.open(tmp, "wt", encoding="utf-8", compresslevel=6) as f:
        json.dump(d, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def is_stale(built_iso, now=None):
    """Upstream static data changes once a day (published ~05:00 HKT)."""
    now = now or now_hkt()
    try:
        built = datetime.fromisoformat(built_iso)
    except (TypeError, ValueError):
        return True
    boundary = built.replace(hour=5, minute=15, second=0, microsecond=0)
    if built >= boundary:
        boundary += timedelta(days=1)
    return now >= boundary


def split_name(s):
    """'Mui Wo Ferry Pier > Tai O' -> (origin, destination)."""
    a, sep, b = (s or "").partition(">")
    return (a.strip(), b.strip()) if sep else ("", a.strip())


class VarOp:
    """An operator whose routes are direction variants, each with its own stop list: green minibus
    (variant = 'route_id|route_seq', the same route number exists in several regions) and NLB
    (variant = routeId, one per direction)."""

    def __init__(self, stops, variants):
        self.stops, self.vars = stops, variants
        self.routes = {}
        for vid in sorted(variants, key=lambda v: (variants[v].get("area", ""), v)):
            self.routes.setdefault(variants[vid]["route"], []).append(vid)
        self._at = self._term = None

    def at(self, sid):
        """Variants that can be boarded at a stop (not where they only terminate)."""
        if self._at is None:
            inv = {}
            for vid, v in self.vars.items():
                for s in set(v["stops"][:-1]):
                    inv.setdefault(s, []).append(vid)
            self._at = inv
        return self._at.get(sid, [])

    def terminal_only(self):
        if self._term is None:
            self.at("")
            self._term = {s for v in self.vars.values() for s in v["stops"][-1:]} - set(self._at)
        return self._term

    def routes_at(self, sid):
        return sorted({self.vars[v]["route"] for v in self.at(sid)}, key=route_sort_key)


def make_vops(d):
    g, gv = d.get("gmb") or {}, {}
    for key, ids in (g.get("rs") or {}).items():
        rid, seq = key.split("|")
        r = g["routes"].get(rid)
        if r:
            start, end = tuple(r[2:5]), tuple(r[5:8])
            gv[key] = {"route": r[1], "area": r[0], "orig": start if seq == "1" else end,
                       "dest": end if seq == "1" else start, "stops": ids}
    n, nv = d.get("nlb") or {}, {}
    for rid, no, en, tc, sc, overnight, special in n.get("routes") or []:
        if (n.get("rs") or {}).get(rid):
            names = [split_name(x) for x in (en, tc, sc)]
            nv[rid] = {"route": no, "orig": tuple(x[0] for x in names), "dest": tuple(x[1] for x in names),
                       "stops": n["rs"][rid]}
    return {"GMB": VarOp(g.get("stops") or {}, gv), "NLB": VarOp(n.get("stops") or {}, nv)}


class Index:
    raw = snapshot_due = None

    @property
    def vops(self):
        if self._vops is None:
            self._vops = make_vops(self._extra() if callable(self._extra) else self._extra)
        return self._vops

    def minis(self, op):
        """{route number: [GMB regions]} of the minibus or NLB routes."""
        if self._minis is None:
            self._minis = {o: {r: sorted({vo.vars[v].get("area", "") for v in vids}) for r, vids in vo.routes.items()}
                           for o, vo in self.vops.items()}
        return self._minis[op]

    def __init__(self, d, path, extra=None, minis=None):
        self.path = path
        self.built = d.get("built", "")
        k, m = d["kmb"], d["mtr"]
        self.kstops = k["stops"]
        self.krs = k["rs"]
        self.kroutes = {}
        for r in k["routes"]:
            self.kroutes.setdefault(r[0], []).append(
                {"route": r[0], "bound": r[1], "st": r[2], "orig": r[3:6], "dest": r[6:9]})
        for vs in self.kroutes.values():
            vs.sort(key=lambda v: (int(v["st"]), v["bound"]))
        self._kstop_routes = None
        self._kterm = None
        self._mterm = None

        c = d.get("ctb") or {}
        self.ctb_built = c.get("built", "")
        self.cstops = c.get("stops") or {}
        self.crs = c.get("rs") or {}  # "route|O" / "route|I" -> stop ids
        self.croutes = {}
        for r in c.get("routes") or []:
            dirs = [x for x in "OI" if "%s|%s" % (r[0], x) in self.crs]
            if dirs:  # inbound = back to the origin
                self.croutes[r[0]] = {"route": r[0], "dirs": dirs, "O": tuple(r[4:7]), "I": tuple(r[1:4])}
        self._cstop_routes = None
        self._cterm = None
        self._joint = {}

        self.mroutes = {}   # route id -> [variant]
        self.mlines = {}    # lineRef -> variant direction info
        for rid, ref, nen, ntc, circ, up, down in m["routes"]:
            a_en, _, b_en = nen.partition(" to ")
            a_tc, _, b_tc = ntc.partition("至")
            self.mroutes.setdefault(rid, []).append(
                {"route": rid, "ref": ref, "name": (nen, ntc, ntc), "circular": circ, "up": up, "down": down})
            for line, direction, dest in ((up, "O", (b_en or nen, b_tc or ntc)), (down, "I", (a_en, a_tc))):
                if line:
                    self.mlines[line] = {"route": rid, "ref": ref, "dir": direction, "circular": circ,
                                         "dest": (dest[0].strip(), dest[1].strip(), dest[1].strip())}
        self.mstations = {}  # station id -> {names, lat, lon, routes}
        mseq = {}
        for rid, ref, direction, seq, sid, lat, lon, ntc, nen in m["stops"]:
            st = self.mstations.get(sid)
            if st is None or ref == rid:  # prefer the main variant's naming
                self.mstations[sid] = {"names": (nen, ntc, ntc), "lat": lat, "lon": lon,
                                       "routes": st["routes"] if st else set()}
            self.mstations[sid]["routes"].add(rid)
            mseq.setdefault((ref, direction), []).append((seq, sid))
        self.mseq = {k2: [sid for _, sid in sorted(v)] for k2, v in mseq.items()}
        self.mlast = set()  # (lineRef, station) pairs where the bus only terminates
        for line, info in self.mlines.items():
            seq = self.mseq.get((info["ref"], info["dir"]))
            if seq and not info["circular"]:
                self.mlast.add((line, seq[-1]))

        self.tstations = {}  # station code -> {names, lines}
        tseq = {}
        for line, direction, code, _sid, ntc, nen, seq in d.get("train", {}).get("stations", []):
            st = self.tstations.setdefault(code, {"names": (nen, ntc, ntc), "lines": set()})
            st["lines"].add(line)
            tseq.setdefault((line, direction), []).append((seq, code))
        self.tseq = {k2: [c for _, c in sorted(v)] for k2, v in tseq.items()}  # (line, UT/DT/...) -> codes
        self.tlines = {line: LINE_NAMES.get(line, (line, line, line)) for line, _ in self.tseq}

        # Minibus and NLB data (~40% of the index) is loaded on first use: `extra` is a dict holding
        # "gmb"/"nlb" or a function returning one. `minis` (route number -> GMB regions) answers
        # "is this also a minibus/NLB route?" without loading it.
        self._extra = extra if extra is not None else d
        self._vops = None
        self._minis = minis

        self.lstops = {}  # Light Rail stop id -> {names, code, routes}
        lseq = {}
        for route, direction, code, sid, ntc, nen, seq in (d.get("lrt") or {}).get("stops", []):
            st = self.lstops.setdefault(sid, {"names": (nen, ntc, ntc), "code": code, "routes": set()})
            st["routes"].add(route)
            lseq.setdefault((route, direction), []).append((seq, sid))
        self.lseq = {k2: [x for _, x in sorted(v)] for k2, v in lseq.items()}  # (route, 1/2) -> stop ids
        self.lroutes = {r for r, _ in self.lseq}

    @property
    def stale(self):
        return is_stale(self.built) or is_stale(self.ctb_built)

    def kterminal_only(self):
        """KMB stops where every route serving them terminates (nobody boards there)."""
        if self._kterm is None:
            boardable, final = set(), set()
            for ids in self.krs.values():
                boardable.update(ids[:-1])
                final.update(ids[-1:])
            self._kterm = final - boardable
        return self._kterm

    def cterminal_only(self):
        if self._cterm is None:
            boardable, final = set(), set()
            for ids in self.crs.values():
                boardable.update(ids[:-1])
                final.update(ids[-1:])
            self._cterm = final - boardable
        return self._cterm

    def terminal_only(self, op):
        if op in ("GMB", "NLB"):
            return self.vops[op].terminal_only()
        return {"KMB": self.kterminal_only, "CTB": self.cterminal_only, "MTR_BUS": self.mterminal_only}[op]()

    def stop_table(self, op):
        """{stop id: [name_en, name_tc, name_sc, lat, lon]} of a bus or minibus operator."""
        return self.kstops if op == "KMB" else self.cstops if op == "CTB" else self.vops[op].stops

    def routes_at(self, op, sid):
        if op == "KMB":
            return self.kstop_routes(sid)
        if op == "CTB":
            return self.cstop_routes(sid)
        if op in ("GMB", "NLB"):
            return self.vops[op].routes_at(sid)
        return sorted(self.mstations[sid]["routes"], key=route_sort_key)

    def cstop_routes(self, sid):
        if self._cstop_routes is None:
            inv = {}
            for key, ids in self.crs.items():
                for s in ids:
                    inv.setdefault(s, set()).add(key.split("|", 1)[0])
            self._cstop_routes = inv
        return sorted(self._cstop_routes.get(sid, ()), key=route_sort_key)

    def stop_dirs(self, op, sid):
        """(route, direction) pairs that can be boarded at a KMB or Citybus stop."""
        out = set()
        if op == "KMB":
            for route in self.kstop_routes(sid):
                for v in self.kroutes.get(route, []):
                    if sid in self.krs.get("%s|%s|%s" % (route, v["bound"], v["st"]), [])[:-1]:
                        out.add((route, v["bound"]))
        elif op == "CTB":
            for route in self.cstop_routes(sid):
                for d in self.croutes.get(route, {}).get("dirs", []):
                    if sid in self.crs["%s|%s" % (route, d)][:-1]:
                        out.add((route, d))
        elif op in ("GMB", "NLB"):
            out.update((self.vops[op].vars[v]["route"], v) for v in self.vops[op].at(sid))
        return sorted(out)

    def stop_names(self, op, sid):
        if op == "MTR_BUS":
            return self.mstations[sid]["names"]
        if op == "LRT":
            return self.lstops[sid]["names"]
        return tuple(self.stop_table(op)[sid][:3])

    def stop_ll(self, op, sid):
        if op == "MTR_BUS":
            st = self.mstations[sid]
            return st["lat"], st["lon"]
        return tuple(self.stop_table(op)[sid][3:5])

    def stop_name(self, op, sid, lang):
        try:
            return self.stop_names(op, sid)[LANG_IDX[lang]]
        except KeyError:
            return sid

    def place(self, q):
        """Where a place name is, from every operator's stop names: Citybus names stops by street
        ('Grand Plaza, Nathan Road') where KMB says 'MONG KOK', so 'mong kok' can still find A21."""
        pts = []
        for op, table in (("KMB", self.kstops), ("CTB", self.cstops)):
            pts += [self.stop_ll(op, k) for k in top_tier(rank(q, ((k, v[:3]) for k, v in table.items())), 40)]
        pts += [self.stop_ll("MTR_BUS", k) for k in top_tier(rank(q, ((k, v["names"]) for k, v in
                                                                      self.mstations.items())), 20)]
        if not pts:
            return None
        return median([p[0] for p in pts]), median([p[1] for p in pts])

    def cname(self, sid, lang):
        s = self.cstops.get(sid)
        return s[LANG_IDX[lang]] if s else sid

    def cdest(self, route, d):
        return self.croutes[route][d]

    def joint(self, route):
        """KMB bound <-> Citybus direction for a jointly operated route, else None. The two operators
        share route numbers that are different routes (KMB 1 vs Citybus 1), and label the directions of
        joint routes independently (KMB 'I' can be Citybus 'O'): match on terminus positions."""
        if route in self._joint:
            return self._joint[route]
        k2c = {}
        if route in self.kroutes and route in self.croutes:
            for v in self.kroutes[route]:  # main service type first
                kids = [s for s in self.krs.get("%s|%s|%s" % (route, v["bound"], v["st"]), []) if s in self.kstops]
                if v["bound"] in k2c or len(kids) < 2:
                    continue
                for cd in self.croutes[route]["dirs"]:
                    cids = [s for s in self.crs["%s|%s" % (route, cd)] if s in self.cstops]
                    if len(cids) >= 2 and all(dist_m(*(self.kstops[a][3:5] + self.cstops[b][3:5])) < 1000
                                              for a, b in ((kids[0], cids[0]), (kids[-1], cids[-1]))):
                        k2c[v["bound"]] = cd
                        break
        self._joint[route] = {"KMB": k2c, "CTB": {c: k for k, c in k2c.items()}} if k2c else None
        return self._joint[route]

    def partner(self, route, op, d, sid):
        """The other operator's (direction, stop) at the same kerb on a joint route, or None."""
        j = self.joint(route)
        od = j[op].get(d) if j else None
        if od is None:
            return None
        lat, lon = self.stop_ll(op, sid)
        if op == "KMB":
            pool, other = [s for s in self.crs.get("%s|%s" % (route, od), []) if s in self.cstops], "CTB"
        else:
            pool, other = [s for v in self.kroutes[route] if v["bound"] == od
                           for s in self.krs.get("%s|%s|%s" % (route, od, v["st"]), []) if s in self.kstops], "KMB"
        best = min(((dist_m(lat, lon, *self.stop_ll(other, s)), s) for s in pool), default=None)
        return (od, best[1]) if best and best[0] <= JOINT_LINK_M else None

    def mterminal_only(self):
        if self._mterm is None:
            boardable = set()
            for line, info in self.mlines.items():
                seq = self.mseq.get((info["ref"], info["dir"]), [])
                boardable.update(seq if info["circular"] else seq[:-1])
            self._mterm = set(self.mstations) - boardable
        return self._mterm

    def kstop_routes(self, sid):
        if self._kstop_routes is None:
            inv = {}
            for key, ids in self.krs.items():
                route = key.split("|", 1)[0]
                for s in ids:
                    inv.setdefault(s, set()).add(route)
            self._kstop_routes = inv
        return sorted(self._kstop_routes.get(sid, ()), key=route_sort_key)

    def kname(self, sid, lang):
        s = self.kstops.get(sid)
        return s[LANG_IDX[lang]] if s else sid

    def mname(self, sid, lang):
        s = self.mstations.get(sid)
        return s["names"][LANG_IDX[lang]] if s else sid

    def tname(self, code, lang):
        s = self.tstations.get(code)
        return s["names"][LANG_IDX[lang]] if s else code

    def tline_name(self, line, lang):
        return self.tlines.get(line, LINE_NAMES.get(line, (line,) * 3))[LANG_IDX[lang]]

    def mline_dest(self, line, lang):
        info = self.mlines.get(line)
        return info["dest"][LANG_IDX[lang]] if info else line


def read_index(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        return json.load(f)


def snapshot_key(path):
    st, me = os.stat(path), os.stat(__file__)
    return [INDEX_VERSION, list(sys.version_info[:2]), os.path.abspath(path), st.st_mtime_ns, st.st_size,
            me.st_mtime_ns, me.st_size]


EXTRA = ("gmb", "nlb")  # index sections kept in a second snapshot file, read only when a query needs them


def read_snapshot(key, path=None):
    import marshal
    try:
        with open(path or SNAPSHOT, "rb") as f:
            snap = marshal.loads(f.read())
        if snap.get("key") == key:
            return snap
    except (OSError, ValueError, EOFError, TypeError, AttributeError):
        pass
    return None


def read_extra(key, index_path):
    """The minibus and NLB sections: from the snapshot's second file, else from the index itself."""
    snap = read_snapshot(key, SNAPSHOT + ".x")
    if snap is not None:
        _EN.update(snap["en"])
        _ZH.update(snap["zh"])
        return snap["d"]
    return read_index(index_path)


def write_snapshot(idx):
    """Save the parsed index with every stop and place name already normalized: the next run loads in
    ~12 ms instead of ~70 ms (gzip + JSON, then normalizing ~18k names for matching). The minibus and
    NLB sections go to a second file, which only queries that need them read (~8 ms)."""
    import marshal
    for table in (idx.kstops, idx.cstops, idx.vops["GMB"].stops, idx.vops["NLB"].stops):
        for v in table.values():
            en_form(v[0]), zh_form(v[1]), zh_form(v[2])
    for names in ([x["names"] for x in idx.mstations.values()] + [x["names"] for x in idx.tstations.values()]
                  + [x["names"] for x in idx.lstops.values()]):
        en_form(names[0]), zh_form(names[1])
    extra_names = {n for o in idx.vops.values() for v in o.stops.values() for n in v[:3]}
    extra_names.update(n for o in idx.vops.values() for v in o.vars.values() for n in v["orig"] + v["dest"])
    extra_names -= {n for table in (idx.kstops, idx.cstops) for v in table.values() for n in v[:3]}
    extra_names -= {n for t in (idx.mstations, idx.tstations, idx.lstops) for x in t.values() for n in x["names"]}
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        for path, snap in (
                (SNAPSHOT + ".x", {"key": idx.snapshot_due, "d": {k: idx.raw.get(k) for k in EXTRA},
                                   "en": {n: _EN[n] for n in extra_names if n in _EN},
                                   "zh": {n: _ZH[n] for n in extra_names if n in _ZH}}),
                (SNAPSHOT, {"key": idx.snapshot_due, "d": {k: v for k, v in idx.raw.items() if k not in EXTRA},
                            "en": {n: v for n, v in _EN.items() if n not in extra_names},
                            "zh": {n: v for n, v in _ZH.items() if n not in extra_names},
                            "minis": {"GMB": idx.minis("GMB"), "NLB": idx.minis("NLB")}})):
            tmp = "%s.%d.tmp" % (path, os.getpid())
            with open(tmp, "wb") as f:
                marshal.dump(snap, f)
            os.replace(tmp, path)
    except (OSError, ValueError):
        pass


_loaded = {}  # the warm server keeps the index between calls: {"key": snapshot key, "idx": Index}


def load_index(allow_refresh=True):
    for path in (CACHE_INDEX, BUNDLED_INDEX):
        if os.path.exists(path):
            try:
                key = snapshot_key(path)
                if _loaded.get("key") == key:
                    return _loaded["idx"]
                snap = read_snapshot(key)
                if snap is not None:
                    _EN.update(snap["en"])
                    _ZH.update(snap["zh"])
                    idx = Index(snap["d"], path, extra=lambda k=key, p=path: read_extra(k, p),
                                minis=snap.get("minis"))
                else:
                    d = read_index(path)
                    if d.get("v") != INDEX_VERSION:
                        continue
                    idx = Index(d, path)
                    idx.raw, idx.snapshot_due = d, key  # written once the answer is out
                if SERVING:
                    _loaded.update(key=key, idx=idx)
                return idx
            except (OSError, ValueError, KeyError):
                continue
    if not allow_refresh:
        raise RuntimeError("no static index found; run: hk_eta.py refresh")
    d = do_refresh()
    return Index(d, CACHE_INDEX)


def previous_index():
    """The newest index on disk that has Citybus data (seeds the incremental Citybus crawl), with any
    source it predates (an older index version) taken from the bundled one: minibus ETags, NLB lists."""
    found = []
    for path in (CACHE_INDEX, BUNDLED_INDEX):
        try:
            d = read_index(path)
            if d.get("ctb"):
                found.append(d)
        except (OSError, ValueError):
            continue
    if not found:
        return {}
    d = found[0]
    for other in found[1:]:
        d.update({k: v for k, v in other.items() if k in ("gmb", "nlb") and not d.get(k)})
    return d


def background_refresh():
    """Stale-while-revalidate: refresh the index in a detached process, never block a query."""
    if os.environ.get("HK_ETA_NO_AUTO_REFRESH"):
        return
    try:
        if os.path.exists(LOCK_FILE) and time.time() - os.path.getmtime(LOCK_FILE) < 300:
            return
        import subprocess
        subprocess.Popen([sys.executable, os.path.join(SCRIPTS_DIR, "hk_eta.py"), "refresh", "--quiet"],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True, close_fds=True)
    except Exception:  # noqa: BLE001 - best effort only
        pass


def do_refresh(ctb_quick=False, ctb_force=False):
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(LOCK_FILE, "w") as f:
        f.write(str(os.getpid()))
    try:
        d = build_index(previous_index(), ctb_quick, ctb_force)
        write_index(d, CACHE_INDEX)
        return d
    finally:
        try:
            os.remove(LOCK_FILE)
        except OSError:
            pass


# ------------------------------------------------------------------ real-time APIs

def kmb_get(path):
    d = json.loads(http("%s/%s" % (KMB_BASE, path), cache=True))
    return d.get("data") or []


def mtr_get(route):
    return json.loads(http(MTR_BUS_API, body={"language": "en", "routeName": route}, cache=True))


def kmb_eta_item(it, now, lang):
    rmk_en = (it.get("rmk_en") or "").strip()
    rmk = (it.get("rmk_" + lang) or rmk_en).strip()
    sched = rmk_en.lower() == "scheduled bus"
    note = "" if sched else rmk
    eta = it.get("eta")
    if not eta:
        return {"min": None, "time": None, "sched": False, "note": note or TEXT[lang]["not_running"]}
    sec = (datetime.fromisoformat(eta) - now).total_seconds()
    if sec < -60:
        return None  # already gone
    return {"min": max(0, int(sec // 60)), "time": eta[11:16], "sched": sched, "note": note}


def mtr_eta_item(b, now):
    def num(x):
        try:
            return int(float(x))
        except (TypeError, ValueError):
            return None
    arr, dep = num(b.get("arrivalTimeInSecond")), num(b.get("departureTimeInSecond"))
    # First stop of a non-circular route has no arrival (108000 sentinel, empty text): use departure.
    use_dep = arr is None or arr >= 86400 or not (b.get("arrivalTimeText") or "").strip()
    sec = dep if use_dep else arr
    if sec is None or sec >= 86400 or sec < -60:
        return None
    return {"min": max(0, sec // 60), "time": (now + timedelta(seconds=max(sec, 0))).strftime("%H:%M"),
            "sched": str(b.get("isScheduled")) == "1", "dep": use_dep, "note": ""}


def finish_etas(etas, limit):
    """Sort, de-duplicate, and keep a single 'no ETA' note if nothing is coming."""
    real = sorted((e for e in etas if e and e["min"] is not None), key=lambda e: (e["min"], e["time"]))
    seen, out = set(), []
    for e in real:
        key = (e["time"], e.get("plat"), e.get("co"))
        if key not in seen:
            seen.add(key)
            out.append(e)
    if out:
        return out[:limit]
    notes = [e for e in etas if e and e["min"] is None]
    return notes[:1]


# -------------------------------------------------------------------------- KMB

def kmb_variants(idx, route, args, lang):
    vs = idx.kroutes[route]
    if args.to:
        hit = [v for v in vs if score(args.to, v["dest"])]
        if not hit:
            dests = sorted({v["dest"][LANG_IDX[lang]] for v in vs})
            return [], Miss("KMB %s: no direction goes to %r; destinations: %s" % (route, args.to, " / ".join(dests)))
        vs = hit
    return vs, None


def kmb_cands(idx, route, vs):
    """(bound, stop) -> {"sts": {service_type: seq}, "final": bool} for every stop of the variants."""
    cands = {}
    for v in vs:
        ids = idx.krs.get("%s|%s|%s" % (route, v["bound"], v["st"]), [])
        for i, sid in enumerate(ids):
            c = cands.setdefault((v["bound"], sid), {"sts": {}, "final": True})
            c["sts"][v["st"]] = i + 1
            if i < len(ids) - 1:
                c["final"] = False
    return cands


def choose_stops(idx, op, cands, final, args):
    """Stops to query on a bus route: ([(direction, stop)], best name score (100 for a stop ID), note).
    Stops where the bus only terminates are used only if nothing else matches. A name that matches no
    stop on the route is treated as a place: the route's nearest stop to it, per direction."""
    def pick(pool):
        dirs = sorted({d for d, _ in pool})
        if args.near:
            lat, lon = args.near
            chosen = []
            for d in dirs:
                best = min(((dist_m(lat, lon, *idx.stop_ll(op, s)), (dd, s)) for dd, s in pool if dd == d),
                           default=None)
                if best and best[0] <= args.radius_route:
                    chosen.append(best[1])
            return chosen, 1 if chosen else 0
        q = args.stop.strip()
        ids = [k for k in pool if k[1] == q.upper()]
        if ids:
            return ids, 100
        per = {d: rank(q, ((k, idx.stop_names(op, k[1])) for k in pool if k[0] == d)) for d in dirs}
        best = max((r[0][0] for r in per.values() if r), default=0)
        return [k for d in dirs for k in top_tier(per[d], 3, floor=best)], best

    stops = idx.stop_table(op)
    pool = [k for k in cands if k[1] in stops]
    boardable = [k for k in pool if k not in final]
    chosen, sc = pick(boardable)
    if not chosen:
        chosen, sc = pick(pool)
    missing = sorted({d for d, _ in boardable} - {d for d, _ in chosen})
    if args.near or sc == 100 or not missing:
        return chosen, sc, None
    pt = idx.place(args.stop)
    if pt is None:
        return chosen, sc, None
    far = []
    for d in missing:
        if any(dd == d and dist_m(pt[0], pt[1], *idx.stop_ll(op, s)) <= PLACE_RADIUS_M for dd, s in final):
            continue  # this direction ends at the place: nobody there boards it
        best = min(((dist_m(pt[0], pt[1], *idx.stop_ll(op, s)), (dd, s)) for dd, s in boardable if dd == d),
                   default=None)
        if best and best[0] <= PLACE_RADIUS_M:
            chosen.append(best[1])
            far.append(round(best[0]))
    note = ("%s stop named %r; showing the stop nearest that place (%s m)"
            % ("in one direction no" if sc else "no", args.stop, "/".join(map(str, far)))) if far else None
    return chosen, sc, note


def kmb_miss(idx, route, vs, args, lang):
    if args.near:
        return Miss("KMB %s: no stop within %dm of %s" % (route, args.radius_route, fmt_ll(args.near)))
    return Miss(no_stop_hint("KMB", route, args.stop, [
        (v["dest"][LANG_IDX[lang]], [idx.kname(s, lang) for s in idx.krs.get(
            "%s|%s|%s" % (route, v["bound"], v["st"]), [])])
        for v in vs if v["st"] == vs[0]["st"]]))


def kmb_route_eta(idx, route, args, now, lang):
    vs, miss = kmb_variants(idx, route, args, lang)
    if miss:
        return [], [miss]
    if not args.stop and not args.near:
        return kmb_route_overview(idx, route, vs, args, now, lang)
    cands = kmb_cands(idx, route, vs)
    chosen, _, note = choose_stops(idx, "KMB", cands, {k for k, c in cands.items() if c["final"]}, args)
    if not chosen:
        return [], [kmb_miss(idx, route, vs, args, lang)]
    recs, notes = kmb_fetch(idx, route, chosen, cands, args, now, lang)
    return recs, notes + (["KMB %s: %s" % (route, note)] if note else [])


def kmb_fetch(idx, route, chosen, cands, args, now, lang):
    # One route-eta call per service type covers every stop in both directions: fewer, cacheable
    # requests than one per stop (KMB's CDN serves repeats from cache).
    sts = sorted({st for b, sid in chosen for st in cands[(b, sid)]["sts"]}, key=int)
    res, notes = {}, []
    for st, items in zip(sts, pmap(lambda st: kmb_get("route-eta/%s/%s" % (route, st)), sts)):
        if isinstance(items, Exception):
            notes.append("KMB %s: %s" % (route, items))
            continue
        by = res[st] = {}
        for it in items:
            by.setdefault((it.get("dir"), int(it.get("seq", 0))), []).append(it)
    recs = []
    for b, sid in chosen:
        groups = {}
        for st, seq in cands[(b, sid)]["sts"].items():
            for it in res.get(st, {}).get((b, seq), []):
                dest = it.get("dest_" + lang) or it.get("dest_en")
                groups.setdefault(dest, {"seq": seq, "etas": []})["etas"].append(kmb_eta_item(it, now, lang))
        for dest, g in groups.items():
            rec = {"op": "KMB", "route": route, "dir": b, "dest": dest, "stop_id": sid,
                   "stop": idx.kname(sid, lang), "seq": g["seq"], "etas": finish_etas(g["etas"], args.limit)}
            if args.near:
                rec["dist_m"] = round(dist_m(args.near[0], args.near[1], *idx.kstops[sid][3:5]))
            recs.append(rec)
    recs.sort(key=lambda r: (r["dest"], r["seq"]))
    return recs, notes


def kmb_main_type(vs):
    return sorted({v["st"] for v in vs}, key=int)[0]


def kmb_route_overview(idx, route, vs, args, now, lang):
    sts = sorted({v["st"] for v in vs}, key=int)
    st = sts[0]
    notes = []
    if len(sts) > 1:
        notes.append("KMB %s: showing main service (type %s); special services %s exist - pass --stop to include them"
                     % (route, st, ",".join(sts[1:])))
    items = kmb_get("route-eta/%s/%s" % (route, st))
    by = {}
    for it in items:
        by.setdefault((it.get("dir"), int(it.get("seq", 0))), []).append(it)
    recs = []
    for v in vs:
        if v["st"] != st:
            continue
        ids = idx.krs.get("%s|%s|%s" % (route, v["bound"], st), [])
        for seq, sid in enumerate(ids[:-1], 1):
            its = by.get((v["bound"], seq), [])
            recs.append({"op": "KMB", "route": route, "dir": v["bound"], "dest": v["dest"][LANG_IDX[lang]],
                         "stop_id": sid, "stop": idx.kname(sid, lang), "seq": seq,
                         "etas": finish_etas([kmb_eta_item(i, now, lang) for i in its], min(args.limit, 2))})
    return recs, notes


def kmb_stop_records(idx, sid, items, now, lang, limit, only=None):
    """only: {(route, bound)} to keep (when the stop was queried just for a joint route's partner)."""
    groups = {}
    for it in items:
        route, b, st, seq = it.get("route"), it.get("dir"), str(it.get("service_type")), int(it.get("seq", 0))
        if only is not None and (route, b) not in only:
            continue
        ids = idx.krs.get("%s|%s|%s" % (route, b, st))
        if ids and seq == len(ids):
            continue  # terminating here - nobody can board
        dest = it.get("dest_" + lang) or it.get("dest_en")
        groups.setdefault((route, dest, b), []).append(kmb_eta_item(it, now, lang))
    return [{"op": "KMB", "route": r, "dir": b, "dest": d, "stop_id": sid, "stop": idx.kname(sid, lang),
             "etas": finish_etas(e, limit)}
            for (r, d, b), e in sorted(groups.items(), key=lambda x: (route_sort_key(x[0][0]), x[0][1]))]


# ---------------------------------------------------------------------- Citybus

def ctb_get(sid, route):
    """One stop, one route, both directions. Citybus has no per-stop or per-route bulk ETA call."""
    return json.loads(http("%s/eta/CTB/%s/%s" % (CTB_BASE, sid, route), cache=True)).get("data") or []


def ctb_text(it, field, lang):
    s = (it.get("%s_%s" % (field, lang)) or "").strip()
    if lang == "sc" and s.startswith("[") and s.endswith("]"):
        s = s[1:-1]  # the feed's *_sc fields come bracketed, e.g. "[中環(港澳碼頭)]"
    return s or (it.get(field + "_en") or "").strip()


def ctb_eta_item(it, now, lang):
    rmk_en = (it.get("rmk_en") or "").strip()
    rmk = ctb_text(it, "rmk", lang)
    eta = it.get("eta")
    if not eta:
        if rmk_en.lower().endswith("cycle"):
            return None  # joint route: this departure is the partner's ("KMB Cycle"); its own feed has it
        return {"min": None, "time": None, "sched": False, "note": rmk or TEXT[lang]["not_running"]}
    sec = (datetime.fromisoformat(eta) - now).total_seconds()
    if sec < -60:
        return None  # already gone
    return {"min": max(0, int(sec // 60)), "time": eta[11:16], "sched": False, "note": rmk}


def ctb_dest(idx, route, d, it, lang):
    """The feed's dest_sc is traditional Chinese in brackets: use the route list's simplified name
    when the bus runs to the route's terminus."""
    names = idx.cdest(route, d) if route in idx.croutes and d in ("O", "I") else ("", "", "")
    if lang == "sc":
        tc = (it.get("dest_tc") or "").strip()
        return names[2] if names[2] and (not tc or norm_zh(tc) == norm_zh(names[1])) else (tc or names[2])
    return ctb_text(it, "dest", lang) or names[LANG_IDX[lang]]


def ctb_records_at(idx, route, sid, items, now, lang, limit, dirs=None):
    """Records for one route at one Citybus stop; dirs limits the directions reported."""
    groups = {}
    for it in items:
        d, seq = it.get("dir"), int(it.get("seq") or 0)
        if (dirs is not None and d not in dirs) or (it.get("stop") and it["stop"] != sid):
            continue
        ids = idx.crs.get("%s|%s" % (route, d), [])
        if len(ids) > 1 and seq == len(ids):
            continue  # terminating here - nobody can board
        e = ctb_eta_item(it, now, lang)
        if e and seq == 1 and e["min"] is not None:
            e["dep"] = True  # origin: scheduled departure
        groups.setdefault((d, seq, ctb_dest(idx, route, d, it, lang)), []).append(e)
    for d in (dirs if dirs is not None else idx.croutes.get(route, {}).get("dirs", [])):
        ids = idx.crs.get("%s|%s" % (route, d), [])
        if sid in ids[:-1] and not any(k[0] == d for k in groups):  # boardable here, nothing reported
            groups[(d, ids.index(sid) + 1, idx.cdest(route, d)[LANG_IDX[lang]])] = []
    return [{"op": "CTB", "route": route, "dir": d, "dest": dest, "stop_id": sid, "stop": idx.cname(sid, lang),
             "seq": seq, "etas": finish_etas(etas, limit)}
            for (d, seq, dest), etas in sorted(groups.items(), key=lambda x: (x[0][2], x[0][1]))]


def ctb_dirs(idx, route, args, lang):
    dirs = idx.croutes[route]["dirs"]
    if args.to:
        hit = [d for d in dirs if score(args.to, idx.cdest(route, d))]
        if not hit:
            dests = sorted({idx.cdest(route, d)[LANG_IDX[lang]] for d in dirs})
            return [], Miss("Citybus %s: no direction goes to %r; destinations: %s"
                            % (route, args.to, " / ".join(dests)))
        dirs = hit
    return dirs, None


def ctb_cands(idx, route, dirs):
    """[(dir, stop)] along the route, and the pairs where the bus only terminates."""
    cands, final = [], set()
    for d in dirs:
        ids = idx.crs["%s|%s" % (route, d)]
        cands += [(d, s) for s in ids]
        if len(ids) > 1 and ids[-1] not in ids[:-1]:
            final.add((d, ids[-1]))
    return cands, final


def ctb_miss(idx, route, dirs, args, lang):
    if args.near:
        return Miss("Citybus %s: no stop within %dm of %s" % (route, args.radius_route, fmt_ll(args.near)))
    return Miss(no_stop_hint("Citybus", route, args.stop, [
        (idx.cdest(route, d)[LANG_IDX[lang]], [idx.cname(s, lang) for s in idx.crs["%s|%s" % (route, d)]])
        for d in dirs]))


def ctb_fetch(idx, route, chosen, args, now, lang, limit):
    want = {}
    for d, sid in chosen:
        want.setdefault(sid, set()).add(d)
    sids = sorted(want)
    recs, errors = [], []
    for sid, items in zip(sids, pmap(lambda s: ctb_get(s, route), sids, workers=FANOUT)):
        if isinstance(items, Exception):
            errors.append((sid, items))
            continue
        for r in ctb_records_at(idx, route, sid, items, now, lang, limit, want[sid]):
            if args.near:
                r["dist_m"] = round(dist_m(args.near[0], args.near[1], *idx.cstops[sid][3:5]))
            recs.append(r)
    notes = []
    if errors:
        notes.append("Citybus %s: %d of %d stop requests failed (%s)" % (route, len(errors), len(sids), errors[0][1]))
    recs.sort(key=lambda r: (r["dest"], r["seq"]))
    return recs, notes


def ctb_route_eta(idx, route, args, now, lang):
    dirs, miss = ctb_dirs(idx, route, args, lang)
    if miss:
        return [], [miss]
    cands, final = ctb_cands(idx, route, dirs)
    if not args.stop and not args.near:  # overview: one request per boardable stop, in parallel
        return ctb_fetch(idx, route, [k for k in cands if k not in final], args, now, lang, min(args.limit, 2))
    chosen, _, note = choose_stops(idx, "CTB", cands, final, args)
    if not chosen:
        return [], [ctb_miss(idx, route, dirs, args, lang)]
    recs, notes = ctb_fetch(idx, route, chosen, args, now, lang, args.limit)
    return recs, notes + (["Citybus %s: %s" % (route, note)] if note else [])


# ------------------------------------------------- green minibus (GMB) and NLB
# Both are "variant" operators (see VarOp). GMB answers per stop (every route there, one request);
# NLB answers per (route direction, stop).

def gmb_get(sid):
    return json.loads(http("%s/eta/stop/%s" % (GMB_BASE, sid), cache=True)).get("data") or []


def nlb_get(rid, sid):
    d = json.loads(http("%s/stop.php?action=estimatedArrivals&routeId=%s&stopId=%s&language=en"
                        % (NLB_BASE, rid, sid), cache=True))
    return d.get("estimatedArrivals") or [], (d.get("message") or "").strip()


def gmb_eta_item(e, now, lang):
    ts = e.get("timestamp")
    if not ts:
        return None
    sec = (datetime.fromisoformat(ts) - now).total_seconds()
    if sec < -60:
        return None
    sched = (e.get("remarks_en") or "").strip().lower() == "scheduled"  # 未開出: not yet left the terminus
    note = "" if sched else (e.get("remarks_" + lang) or e.get("remarks_tc") or "").strip()
    return {"min": max(0, int(sec // 60)), "time": ts[11:16], "sched": sched, "note": note}


def nlb_eta_item(e, now, lang):
    try:
        when = datetime.strptime(e.get("estimatedArrivalTime", ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=HKT)
    except ValueError:
        return None
    sec = (when - now).total_seconds()
    if sec < -60:
        return None
    return {"min": max(0, int(sec // 60)), "time": e["estimatedArrivalTime"][11:16],
            "sched": bool(e.get("noGPS")), "note": (e.get("routeVariantName") or "").strip()}


def var_record(idx, op, vid, sid, data, now, lang, limit):
    """One route direction at one stop, from a GMB stop response or an NLB (route, stop) response."""
    v = idx.vops[op].vars[vid]
    pos = [i for i, s in enumerate(v["stops"][:-1], 1) if s == sid]
    etas, note = [], ""
    if op == "GMB":
        rid, seq = vid.split("|")
        for it in data:
            if str(it.get("route_id")) == rid and str(it.get("route_seq")) == seq and it.get("stop_seq") in pos:
                etas += [gmb_eta_item(e, now, lang) for e in it.get("eta") or []]
                if it.get("enabled") is False:  # e.g. suspended: the operator's own notice
                    note = (it.get("description_" + lang) or it.get("description_en") or TEXT[lang]["susp"]).strip()
    else:
        etas = [nlb_eta_item(e, now, lang) for e in data[0]]
    rec = {"op": op, "route": v["route"], "dir": vid, "dest": v["dest"][LANG_IDX[lang]], "stop_id": sid,
           "stop": idx.stop_name(op, sid, lang), "seq": pos[0] if pos else 0,
           "etas": finish_etas(etas, limit) or [{"min": None, "time": None, "sched": False,
                                                  "note": TEXT[lang]["not_running"]}]}
    if v.get("area"):
        rec["area"] = area_name(v["area"], lang)
    if note:
        rec["note"] = note
    return rec


def mini_serves(idx, op, route, args):
    """Districts (or {""} for NLB) where a minibus/NLB route of this number stops at the --stop name or
    near --near; empty if none, or without either (an overview is about the bus)."""
    if not (args.stop or args.near):
        return set()
    o, m = idx.vops[op], matcher(args.stop) if args.stop else None
    found = set()
    for vid in o.routes.get(route, []):
        v = o.vars[vid]
        for sid in v["stops"]:
            if (dist_m(args.near[0], args.near[1], *idx.stop_ll(op, sid)) <= 300 if args.near
                    else m(idx.stop_names(op, sid)) >= 70):
                found.add(area_name(v["area"], "en") if v.get("area") else "")
                break
    return found


def area_name(area, lang):
    return GMB_REGIONS.get(area, (area,) * 3)[LANG_IDX[lang]]


def merge_variants(recs, limit):
    """Minibus and NLB variants of one route that run to the same place (a special departure, a second
    route ID) are one line at a shared stop: their arrivals are merged."""
    out, seen = [], {}
    for r in recs:
        k = (r["op"], r["route"], r.get("area"), r["dest"], r["stop_id"])
        if r["op"] not in ("GMB", "NLB"):
            out.append(r)
        elif k not in seen:
            seen[k] = r
            out.append(r)
        else:
            m = seen[k]
            m["etas"] = finish_etas(m["etas"] + r["etas"], limit)
            m["seq"] = min(m["seq"], r["seq"])
            if r.get("note") and not m.get("note"):
                m["note"] = r["note"]
    return out


def var_jobs(op, pairs):
    """Requests for [(variant, stop)]: GMB one per stop, NLB one per (variant, stop)."""
    return sorted({sid for _, sid in pairs}) if op == "GMB" else sorted(set(pairs))


def var_run(op, job):
    return gmb_get(job) if op == "GMB" else nlb_get(*job)


def var_fetch(idx, op, chosen, args, now, lang, limit):
    jobs = var_jobs(op, chosen)
    res = dict(zip(jobs, pmap(lambda j: var_run(op, j), jobs, workers=FANOUT)))
    recs, errors = [], []
    for vid, sid in chosen:
        data = res[sid if op == "GMB" else (vid, sid)]
        if isinstance(data, Exception):
            errors.append(data)
            continue
        r = var_record(idx, op, vid, sid, data, now, lang, limit)
        if args.near:
            r["dist_m"] = round(dist_m(args.near[0], args.near[1], *idx.stop_ll(op, sid)))
        recs.append(r)
    notes = ["%s: %d of %d requests failed (%s)" % (OP_NAMES[op], len(errors), len(jobs), errors[0])] if errors else []
    recs = merge_variants(recs, limit)
    recs.sort(key=lambda r: (r.get("area", ""), r["dest"], r["seq"]))
    return recs, notes


def var_route_eta(idx, op, route, args, now, lang, brief=False):
    """brief: another operator runs a route of this number too, so a miss is one line, not stop lists."""
    o, name = idx.vops[op], OP_NAMES[op]
    vids = o.routes[route]
    if args.to:
        hit = [v for v in vids if score(args.to, o.vars[v]["dest"])]
        if not hit:
            dests = sorted({o.vars[v]["dest"][LANG_IDX[lang]] for v in vids})
            return [], [Miss("%s %s: no direction goes to %r; destinations: %s"
                             % (name, route, args.to, " / ".join(dests)))]
        vids = hit
    cands, final = [], set()
    for vid in vids:
        ids = o.vars[vid]["stops"]
        cands += [(vid, s) for s in ids]
        if ids[-1] not in ids[:-1]:
            final.add((vid, ids[-1]))
    if not args.stop and not args.near:  # overview: every boardable stop, if that is not too many requests
        chosen = [k for k in cands if k not in final]
        areas = sorted({o.vars[v].get("area", "") for v in vids})
        if len(var_jobs(op, chosen)) > CTB_STOP_BUDGET or len(areas) > 1:
            return [], [Miss("%s %s: pass --stop (or --to) to choose%s" % (
                name, route, "; it runs in " + ", ".join(area_name(a, lang) for a in areas) if len(areas) > 1 else ""))]
        return var_fetch(idx, op, chosen, args, now, lang, min(args.limit, 2))
    chosen, _, note = choose_stops(idx, op, cands, final, args)
    if not chosen:
        if args.near:
            return [], [Miss("%s %s: no stop within %dm of %s" % (name, route, args.radius_route, fmt_ll(args.near)))]
        if brief:
            return [], [Miss("%s %s: no stop matching %r" % (name, route, args.stop))]
        return [], [Miss(no_stop_hint(name, route, args.stop, [
            ("%s%s" % (o.vars[v]["dest"][LANG_IDX[lang]], " (%s)" % area_name(o.vars[v]["area"], lang)
                       if o.vars[v].get("area") else ""),
             [idx.stop_name(op, x, lang) for x in o.vars[v]["stops"]]) for v in vids[:6]]))]
    recs, notes = var_fetch(idx, op, chosen, args, now, lang, args.limit)
    return recs, notes + (["%s %s: %s" % (name, route, note)] if note else [])


# ------------------------------------------------------------------- Light Rail

def lrt_get(sid):
    return json.loads(http("%s?station_id=%s&with_special=1" % (LRT_API, sid), cache=True))


def lrt_eta_item(t, now, lang):
    m = re.match(r"\s*(\d+)", t.get("time_en") or "")
    n = int(m.group(1)) if m else 0  # "Arriving" / "Departing" / "-" (arriving or departing now)
    return {"min": n, "time": (now + timedelta(minutes=n)).strftime("%H:%M"), "sched": False,
            "dep": t.get("arrival_departure") == "D", "note": ""}


def strip_lrt_words(q):
    q = re.sub(r"(?i)^\s*(mtr\s+)?light\s*rail\s+|\s+(light\s*rail\s+)?(stop|station|stn)\s*$", "", q.strip())
    return re.sub(r"^(港鐵|港铁)?(輕鐵|轻铁)|(輕鐵|轻铁)?站$", "", q).strip()


def resolve_lrt(idx, q, pool=None):
    """Light Rail stop ids for a name, code or id; an exact name wins outright."""
    q = (q or "").strip()
    cands = [s for s in idx.lstops if pool is None or s in pool]
    by_code = [s for s in cands if q.upper() in (s, idx.lstops[s]["code"])]
    if by_code:
        return by_code
    ranked = rank(strip_lrt_words(q) or q, ((s, idx.lstops[s]["names"]) for s in cands))
    if ranked and ranked[0][0] == 100:
        return [s for sc, s in ranked if sc == 100]
    return top_tier(ranked, 2)


def lrt_reach(idx, sid, to_ids):
    """A test (route, destination) -> bool: does a train from sid reach one of to_ids? A destination
    that is no terminus of the route in MTR's stop list (the 705/706 loops) passes on the route alone."""
    ok, ends = {}, {}
    for (route, _), seq in idx.lseq.items():
        end = idx.lstops[seq[-1]]["names"][0].lower()
        ends.setdefault(route, set()).add(end)
        if sid in seq and any(t in seq[seq.index(sid) + 1:] for t in to_ids):
            ok.setdefault(route, set()).add(end)
    return lambda route, dest: route in ok and (dest in ok[route] or dest not in ends[route])


def lrt_records(idx, sids, args, now, lang, routes=None):
    """Next Light Rail trains at stops, by route, destination and platform."""
    to_ids = resolve_lrt(idx, args.to) if getattr(args, "to", None) else None
    if to_ids == []:
        return [], ["no Light Rail stop matching %r" % args.to]
    recs, notes = [], []
    for sid, d in zip(sids, pmap(lrt_get, sids)):
        name = idx.stop_name("LRT", sid, lang)
        if isinstance(d, Exception):
            notes.append("Light Rail @ %s: %s" % (name, d))
            continue
        if str(d.get("status")) != "1":
            notes.append("Light Rail @ %s: MTR reports an alert or no data%s" % (
                name, (": " + (d.get("message") or d.get("red_alert_message_en") or "")).rstrip(": ")))
            continue
        reach = lrt_reach(idx, sid, to_ids) if to_ids else None
        groups = {}
        for p in d.get("platform_list") or []:
            for t in p.get("route_list") or []:
                route = ((t.get("additionalInfo1") if t.get("special") else t.get("route_no")) or "").strip()
                if routes and route not in routes:
                    continue
                if reach and not reach(route.rstrip("*"), (t.get("dest_en") or "").strip().lower()):
                    continue
                dest = (t.get("dest_ch") if lang != "en" else t.get("dest_en")) or t.get("dest_en") or ""
                g = groups.setdefault((route, dest.strip(), str(p.get("platform_id", ""))), {"etas": [], "note": ""})
                g["etas"].append(lrt_eta_item(t, now, lang))
                if t.get("stop"):
                    g["note"] = TEXT[lang]["susp"]
                remark = (t.get("routeRemarkEng2") if lang == "en" else t.get("routeRemarkChi2")) or ""
                if remark.strip():
                    g["note"] = remark.strip()
        if not groups:
            notes.append("Light Rail @ %s: no trains reported%s" % (name, " for route " + "/".join(sorted(routes))
                                                                      if routes else ""))
        for (route, dest, plat), g in sorted(groups.items(), key=lambda x: (route_sort_key(x[0][0]), x[0][2])):
            rec = {"op": "LRT", "route": route, "dest": dest, "stop_id": sid, "stop": name, "plat": plat,
                   "etas": finish_etas(g["etas"], args.limit)}
            if g["note"]:
                rec["note"] = g["note"]
            recs.append(rec)
    return recs, notes


def lrt_route_eta(idx, route, args, now, lang):
    pool = {s for (r, _), seq in idx.lseq.items() if r == route for s in seq}
    stops = " > ".join(idx.stop_name("LRT", s, lang) for s in idx.lseq.get((route, "1"), []))
    if not args.stop:
        return [], [Miss("Light Rail %s: pass --stop <stop> (stops: %s)" % (route, stops))]
    sids = resolve_lrt(idx, args.stop, pool)
    if not sids:
        return [], [Miss("Light Rail %s: no stop matching %r. Stops: %s" % (route, args.stop, stops))]
    return lrt_records(idx, sids, args, now, lang, {route, route + "*"})


# ------------------------------------------------------------- joint KMB/Citybus

def tag_co(r):
    if r["op"] in ("KMB", "CTB"):
        r["etas"] = [dict(e, co=r["op"]) for e in r["etas"]]


def merge_joint(idx, recs, links, limit, lang):
    """Fold the partner operator's buses into the host kerb's record on joint routes.
    links: [((host_op, route, dir, stop), (partner_op, dir, stop))]. A host with nothing to report
    takes over the partner's record."""
    by = {}
    for r in recs:
        if r["op"] in ("KMB", "CTB"):
            by.setdefault((r["op"], r["route"], r["dir"], r["stop_id"]), []).append(r)
    drop, done = set(), set()
    for (hop, route, hd, hsid), (pop, pd, psid) in links:
        hosts = by.setdefault((hop, route, hd, hsid), [])
        for p in by.get((pop, route, pd, psid), []):
            if id(p) in done:
                continue
            done.add(id(p))
            tag_co(p)
            if hosts:
                h = max(hosts, key=lambda h: score(p["dest"], (h["dest"],) * 3))  # same destination
                tag_co(h)
                h.update(op="KMB+CTB", etas=finish_etas(h["etas"] + p["etas"], limit), also_stop_id=psid)
                h.setdefault("stop_op", hop)
                drop.add(id(p))
            else:
                p.update(op="KMB+CTB", stop_op=hop, dir=hd, stop_id=hsid, stop=idx.stop_name(hop, hsid, lang),
                         also_stop_id=psid)
                p.pop("seq", None)
                hosts.append(p)
    return [r for r in recs if id(r) not in drop]


def joint_route_eta(idx, route, args, now, lang):
    """A route run by KMB and Citybus together. Each feed reports only its own buses, so both are
    queried at the same kerb and merged. The kerb comes from whichever operator's stop names match
    the query better; the other operator's stop is the nearest one in the matching direction."""
    j = idx.joint(route)
    vs, kmiss = kmb_variants(idx, route, args, lang)
    cdirs, _ = ctb_dirs(idx, route, args, lang)
    if not vs and not cdirs:
        return [], [kmiss]
    if not vs:  # --to matched only Citybus's wording of the destination: follow the direction pairing
        vs = [v for v in idx.kroutes[route] if j["KMB"].get(v["bound"]) in cdirs]
    if not cdirs:
        cdirs = sorted({j["KMB"][v["bound"]] for v in vs if v["bound"] in j["KMB"]})
    if not vs:
        return ctb_route_eta(idx, route, args, now, lang)
    if not cdirs:
        return kmb_route_eta(idx, route, args, now, lang)
    overview = not args.stop and not args.near
    limit = min(args.limit, 2) if overview else args.limit
    kc = kmb_cands(idx, route, vs)
    cc, cfinal = ctb_cands(idx, route, cdirs)
    knote = cnote = None
    if overview:
        st = kmb_main_type(vs)
        kch, ks, cch, cs = [(v["bound"], s) for v in vs if v["st"] == st
                            for s in idx.krs.get("%s|%s|%s" % (route, v["bound"], st), [])[:-1]], 1, [], 0
    else:
        kch, ks, knote = choose_stops(idx, "KMB", kc, {k for k, c in kc.items() if c["final"]}, args)
        cch, cs, cnote = choose_stops(idx, "CTB", cc, cfinal, args)
    if not kch and not cch:
        return [], [kmb_miss(idx, route, vs, args, lang)]
    anchor, chosen, other, pool = ("KMB", kch, "CTB", set(cc)) if kch and ks >= cs else ("CTB", cch, "KMB", set(kc))
    note = knote if anchor == "KMB" else cnote
    links, partners = [], []
    for d, sid in chosen:
        p = idx.partner(route, anchor, d, sid)
        if p and p in pool:
            links.append(((anchor, route, d, sid), (other,) + p))
            if p not in partners:
                partners.append(p)
    kch, cch = (chosen, partners) if anchor == "KMB" else (partners, chosen)

    def kmb_part():
        if overview:
            return kmb_route_overview(idx, route, vs, args, now, lang)
        return kmb_fetch(idx, route, kch, kc, args, now, lang) if kch else ([], [])

    def ctb_part():
        return ctb_fetch(idx, route, cch, args, now, lang, limit) if cch else ([], [])

    recs, notes = [], []
    for name, res in zip(("KMB", "Citybus"), pmap(lambda f: f(), [kmb_part, ctb_part], workers=2)):
        if isinstance(res, Exception):
            notes.append("%s %s: %s" % (name, route, res))
            continue
        recs += res[0]
        notes += res[1]
    recs = merge_joint(idx, recs, links, limit, lang)
    recs.sort(key=lambda r: (r["dest"], r.get("seq", 0)))
    return recs, notes + (["%s: %s" % (route, note)] if note else [])


def within_budget(idx, keys):
    """Drop Citybus stops once their ETA requests (one per route) would pass CTB_STOP_BUDGET."""
    out, used = [], 0
    for op, sid in keys:
        if op == "CTB":
            n = len(idx.cstop_routes(sid))
            if used and used + n > CTB_STOP_BUDGET:
                continue
            used += n
        out.append((op, sid))
    return out


def covered(idx, op, sid, picked):
    """True if every route boardable at this stop is a joint route whose partner kerb is in `picked`
    (so querying this stop as well would only repeat those buses)."""
    other = "CTB" if op == "KMB" else "KMB"
    pairs = idx.stop_dirs(op, sid)
    for route, d in pairs:
        p = idx.partner(route, op, d, sid)
        if not p or (other, p[1]) not in picked:
            return False
    return bool(pairs)


# ---------------------------------------------------------------------- MTR Bus

def mtr_records_at(idx, route, data, sid, now, lang, limit, lines=None):
    stop = next((s for s in data.get("busStop") or [] if s.get("busStopId") == sid), None)
    if stop is None:
        return []
    groups = {}
    for b in stop.get("bus") or []:
        line = b.get("lineRef") or route
        if (line, sid) in idx.mlast or (lines is not None and line not in lines):
            continue
        groups.setdefault(line, []).append(mtr_eta_item(b, now))
    recs = []
    for line, etas in groups.items():
        info = idx.mlines.get(line, {})
        etas = finish_etas(etas, limit)
        rec = {"op": "MTR_BUS", "route": info.get("route", route), "dest": idx.mline_dest(line, lang),
               "stop_id": sid, "stop": idx.mname(sid, lang), "line": line, "etas": etas}
        seq = idx.mseq.get((info.get("ref"), info.get("dir")), [])
        if sid in seq:
            rec["seq"] = seq.index(sid) + 1
        if str(stop.get("isSuspended")) == "1":
            rec["note"] = TEXT[lang]["susp"]
        recs.append(rec)
    return sorted(recs, key=lambda r: r["dest"])


def mtr_route_eta(idx, route, args, now, lang):
    variants = idx.mroutes.get(route)
    if not variants:
        return None
    lines = {l for v in variants for l in (v["up"], v["down"]) if l}
    if args.to:
        lines = {l for l in lines if score(args.to, idx.mlines[l]["dest"])}
        if not lines:
            dests = sorted({idx.mline_dest(l, lang) for v in variants for l in (v["up"], v["down"]) if l})
            return [], ["MTR Bus %s: no direction goes to %r; destinations: %s" % (route, args.to, " / ".join(dests))]

    data = mtr_get(route)
    if not data.get("busStop"):
        why = data.get("routeStatusRemarkTitle") or "no buses reported"
        return [], ["MTR Bus %s: no ETA available now (%s)" % (route, why)]

    def boardable(line):
        seq = idx.mseq.get((idx.mlines[line]["ref"], idx.mlines[line]["dir"]), [])
        return seq if idx.mlines[line]["circular"] else seq[:-1]

    notes, recs = [], []
    if args.stop or args.near:
        pool = {s for l in lines for s in boardable(l)} or {s["busStopId"] for s in data["busStop"]}
        chosen = {}  # station -> lineRefs to report there
        if args.near:
            lat, lon = args.near
            for l in sorted(lines):  # closest boardable stop for each direction/variant
                best = min(((dist_m(lat, lon, idx.mstations[s]["lat"], idx.mstations[s]["lon"]), s)
                            for s in boardable(l) if s in idx.mstations), default=None)
                if best and best[0] <= args.radius_route:
                    chosen.setdefault(best[1], set()).add(l)
        elif args.stop.strip().upper() in idx.mstations:
            chosen = {args.stop.strip().upper(): lines}
        else:
            chosen = {s: lines for s in top_tier(rank(args.stop, ((s, idx.mstations[s]["names"]) for s in pool
                                                                  if s in idx.mstations)), 6)}
        if not chosen:
            if args.near:
                return [], ["MTR Bus %s: no stop within %dm of %s" % (route, args.radius_route, fmt_ll(args.near))]
            return [], [no_stop_hint("MTR Bus", route, args.stop, [
                (idx.mline_dest(l, lang), [idx.mname(s, lang) for s in boardable(l)]) for l in sorted(lines)])]
        for sid, want in chosen.items():
            for r in mtr_records_at(idx, route, data, sid, now, lang, args.limit, want):
                if args.near:
                    st = idx.mstations[sid]
                    r["dist_m"] = round(dist_m(args.near[0], args.near[1], st["lat"], st["lon"]))
                recs.append(r)
        if not recs:
            notes.append("MTR Bus %s: no upcoming buses at %s" % (route, ", ".join(idx.mname(s, lang) for s in chosen)))
        recs.sort(key=lambda r: (r["dest"], r.get("seq", 0)))
        return recs, notes

    for line in sorted(lines):  # whole-route overview
        for sid in boardable(line):
            recs.extend(mtr_records_at(idx, route, data, sid, now, lang, min(args.limit, 2), {line}))
    return recs, notes


# -------------------------------------------------------------------- MTR train

def train_get(line, sta):
    return json.loads(http("%s?line=%s&sta=%s" % (NEXT_TRAIN_API, line, sta), cache=True))


def train_eta_item(t, now, lang):
    try:
        when = datetime.strptime(t.get("time", ""), "%Y-%m-%d %H:%M:%S").replace(tzinfo=HKT)
    except ValueError:
        return None
    sec = (when - now).total_seconds()
    if sec < -60:
        return None
    tt = (t.get("timeType") or t.get("timetype") or "").upper()  # EAL only: A = arrival, D = departure
    return {"min": max(0, int(sec // 60)), "time": t["time"][11:16], "sched": False, "dep": tt == "D",
            "plat": str(t.get("plat") or ""), "note": TEXT[lang]["via_rac"] if t.get("route") == "RAC" else ""}


def strip_station_words(q):
    q = re.sub(r"(?i)^\s*mtr\s+|\s+(mtr\s+)?(station|stn)\s*$", "", q.strip())
    return re.sub(r"^港鐵|^港铁|站$", "", q).strip()


def resolve_stations(idx, q):
    """Station code(s) for a name. Exact name wins outright: 'Mong Kok' must not pull in 'Mong Kok East'."""
    if not q:
        return []
    if q.strip().upper() in idx.tstations:
        return [q.strip().upper()]
    ranked = rank(strip_station_words(q) or q, ((c, v["names"]) for c, v in idx.tstations.items()))
    if not ranked:
        return []
    if ranked[0][0] == 100:
        return [c for s, c in ranked if s == 100]
    return top_tier(ranked, 3)


def resolve_lines(idx, q):
    if not q:
        return None
    if q.strip().upper() in idx.tlines:
        return {q.strip().upper()}
    return set(top_tier(rank(q, idx.tlines.items()), 2))


def train_dests_via(idx, line, sta, to):
    """(UP/DOWN, terminus) pairs of trains that leave `sta` and later stop at `to`."""
    valid = set()
    for (l, d), seq in idx.tseq.items():
        if l == line and sta in seq and to in seq and seq.index(to) > seq.index(sta):
            api_dir = "UP" if d.endswith("UT") else "DOWN"
            valid.update((api_dir, dest) for dest in seq[seq.index(to):])
    return valid


def train_records(idx, codes, args, now, lang, lines=None):
    to_codes = resolve_stations(idx, args.to) if args.to else None
    notes = []
    if args.to and not to_codes:
        return [], ["no MTR station matching %r" % args.to]
    jobs = [(line, code) for code in codes for line in sorted(idx.tstations[code]["lines"])
            if lines is None or line in lines]
    if not jobs:
        return [], ["%s is not on the %s" % (" / ".join(idx.tname(c, lang) for c in codes),
                                            " / ".join(idx.tline_name(l, lang) for l in sorted(lines or ())))]
    valid = {}  # (line, station) -> (UP/DOWN, terminus) pairs that reach --to; decided offline, before fetching
    if to_codes is not None:
        for j in jobs:
            valid[j] = set().union(*[train_dests_via(idx, j[0], j[1], t) for t in to_codes])
        jobs = [j for j in jobs if valid[j]]
        if not jobs:
            return [], ["no direct train from %s to %s (change trains)" % (
                " / ".join(idx.tname(c, lang) for c in codes), " / ".join(idx.tname(c, lang) for c in to_codes))]
    recs = []
    for (line, code), d in zip(jobs, pmap(lambda j: train_get(*j), jobs)):
        lname = idx.tline_name(line, lang)
        if isinstance(d, Exception):
            notes.append("MTR %s: %s" % (lname, d))
            continue
        if str(d.get("status")) == "0":  # special arrangements, or no data for this station
            notes.append("MTR %s @ %s: %s%s" % (lname, idx.tname(code, lang), d.get("message") or "no data",
                                               " (%s)" % d["url"] if d.get("url") else ""))
            continue
        if d.get("isdelay") == "Y":
            notes.append("MTR %s: MTR reports a delay on this line" % lname)
        block = (d.get("data") or {}).get("%s-%s" % (line, code)) or {}
        reach = valid.get((line, code))
        groups = {}
        for direction in ("UP", "DOWN"):
            for t in block.get(direction) or []:
                dest = t.get("dest")
                if reach is not None and (direction, dest) not in reach:
                    continue
                groups.setdefault((direction, dest), []).append(train_eta_item(t, now, lang))
        if not block.get("UP") and not block.get("DOWN"):
            notes.append("MTR %s @ %s: MTR is not publishing train times here right now "
                         "(outside service hours, or feed down)" % (lname, idx.tname(code, lang)))
        for (direction, dest), etas in groups.items():
            etas = finish_etas(etas, args.limit)
            if not etas:
                continue
            rec = {"op": "MTR_TRAIN", "route": line, "line": lname, "dir": direction, "dest": idx.tname(dest, lang),
                   "stop_id": code, "stop": idx.tname(code, lang), "etas": etas}
            plats = {e.get("plat") for e in etas}
            if len(plats) == 1 and "" not in plats:
                rec["plat"] = plats.pop()
            recs.append(rec)
    recs.sort(key=lambda r: (r["route"], r["stop_id"], r["dir"] != "UP", r["etas"][0]["min"] or 0))
    return recs, notes


# ------------------------------------------------------------------- formatting

def fmt_ll(ll):
    return "%.5f,%.5f" % ll


def no_stop_hint(op, route, q, dirs):
    parts = ["%s %s: no stop matching %r. Stops by direction:" % (op, route, q)]
    for dest, names in dirs:
        parts.append("  to %s: %s" % (dest, " > ".join(names)))
    return "\n".join(parts)


def fmt_etas(rec, lang):
    t = TEXT[lang]
    out = []
    for e in rec["etas"]:
        if e["min"] is None:
            out.append(e.get("note") or t["none"])
            continue
        if e["min"] <= 0:
            s = t["departing"] if e.get("dep") else t["arriving"]
        else:
            s = "%d %s" % (e["min"], t["min"])
        plat = ", %s %s" % (t["plat"], e["plat"]) if e.get("plat") and "plat" not in rec else ""
        s += " (%s%s%s)" % (t["dep"] + " " if e.get("dep") and e["min"] > 0 else "", e["time"], plat)
        if e["sched"]:
            s += "*"
        if e.get("note"):
            s += " [%s]" % e["note"]
        out.append(s)
    if rec.get("note"):
        out.append("[%s]" % rec["note"])
    return ", ".join(out) or t["none"]


def header(now, recs):
    h = "HKT %s." % now.strftime("%H:%M:%S")
    if any(e.get("sched") for r in recs for e in r["etas"]):
        h += " * = timetable estimate (bus not yet tracked live)."
    return h


OP_NAMES = {"KMB": "KMB", "CTB": "Citybus", "KMB+CTB": "KMB/Citybus", "MTR_BUS": "MTR Bus", "GMB": "Minibus",
            "NLB": "NLB", "LRT": "Light Rail"}


def op_label(r):
    if r["op"] == "MTR_TRAIN":
        return "MTR %s" % r["line"]
    if r.get("area"):
        return "%s %s (%s)" % (OP_NAMES[r["op"]], r["route"], r["area"])
    return "%s %s" % (OP_NAMES.get(r["op"], r["op"]), r["route"])


def stop_ids(r):
    return "%s/%s" % (r["stop_id"], r["also_stop_id"]) if r.get("also_stop_id") else r["stop_id"]


def print_by_route(recs, notes, now, lang, ids=False):
    """ids: show bus stop IDs (up to 16 hex digits: tokens an agent rarely needs). Station codes stay."""
    print(header(now, recs))
    last = None
    for r in recs:
        key = (r["op"], r["route"], r.get("area"), r["dest"])
        if key != last:
            print("%s -> %s" % (op_label(r), r["dest"]))
            last = key
        loc = r["stop"]
        if "seq" in r:
            loc = "#%d %s" % (r["seq"], loc)
        if "dist_m" in r:
            loc += " (%dm away)" % r["dist_m"]
        if r.get("plat"):
            loc += " %s %s" % (TEXT[lang]["plat"], r["plat"])
        sid = stop_ids(r) if ids or r["op"] in ("MTR_TRAIN", "LRT") else ""
        print("  %s%s: %s" % (loc, " [%s]" % sid if sid else "", fmt_etas(r, lang)))
    for n in notes:
        print("note: " + n)


def print_lrt(recs, notes, now, lang):
    print(header(now, recs))
    last = None
    for r in recs:
        if r["stop_id"] != last:
            print("Light Rail @ %s [%s]" % (r["stop"], r["stop_id"]))
            last = r["stop_id"]
        print("  %s -> %s (%s %s): %s" % (r["route"], r["dest"], TEXT[lang]["plat"], r["plat"], fmt_etas(r, lang)))
    for n in notes:
        print("note: " + n)


def print_trains(recs, notes, now, lang):
    print(header(now, recs))
    last = None
    for r in recs:
        key = (r["route"], r["stop_id"])
        if key != last:
            print("MTR %s @ %s [%s]" % (r["line"], r["stop"], r["stop_id"]))
            last = key
        plat = " (%s %s)" % (TEXT[lang]["plat"], r["plat"]) if r.get("plat") else ""
        print("  -> %s%s: %s" % (r["dest"], plat, fmt_etas(r, lang)))
    for n in notes:
        print("note: " + n)


def print_by_stop(recs, notes, now, lang, dists=None, ids=False):
    print(header(now, recs))
    t = TEXT[lang]
    stops = {}
    for r in recs:
        stops.setdefault((r.get("stop_op", r["op"]), r["stop_id"]), []).append(r)
    for (op, sid), rs in stops.items():
        d = " (%dm away)" % dists[(op, sid)] if dists and (op, sid) in dists else ""
        print("%s stop %s%s%s" % (OP_NAMES.get(op, op), rs[0]["stop"], " [%s]" % sid if ids else "", d))
        idle, live = [], set()
        for r in sorted(rs, key=lambda r: (route_sort_key(r["route"]), r["dest"])):
            e = r["etas"]
            if not r.get("note") and (not e or (len(e) == 1 and e[0]["min"] is None
                                                 and e[0].get("note") == t["not_running"])):
                idle.append(r["route"])  # collapse routes not in service right now: saves tokens
                continue
            joint = " (KMB+Citybus)" if r["op"] == "KMB+CTB" else ""
            print("  %s%s -> %s: %s" % (r["route"], joint, r["dest"], fmt_etas(r, lang)))
            live.add(r["route"])
        idle = sorted(set(idle) - live, key=route_sort_key)  # e.g. the other direction, one stop from its end
        if idle:
            print("  %s: %s" % (t["idle"], " ".join(idle)))
    for n in notes:
        print("note: " + n)


def emit(args, payload, printer):
    if args.json:
        json.dump(payload, sys.stdout, ensure_ascii=False, separators=(",", ":"))
        sys.stdout.write("\n")
    else:
        printer()


# --------------------------------------------------------------------- commands

def resolve_lang(args, *texts):
    if args.lang != "auto":
        return args.lang
    return "tc" if any(t and CJK.search(t) for t in texts) else "en"


def cmd_eta(idx, args):
    now = now_hkt()
    lang = resolve_lang(args, args.stop, args.to)
    routes = [r.strip().upper() for r in args.routes if r.strip()]
    ops = {"all": None, "kmb": {"KMB"}, "ctb": {"CTB"}, "gmb": {"GMB"}, "nlb": {"NLB"}, "mtr": {"MTR_BUS"},
           "lrt": {"LRT"}, "train": {"MTR_TRAIN"}}[args.op]

    def has(op, route):
        table = {"KMB": idx.kroutes, "CTB": idx.croutes, "MTR_BUS": idx.mroutes, "MTR_TRAIN": idx.tlines,
                 "GMB": idx.minis("GMB"), "NLB": idx.minis("NLB"), "LRT": idx.lroutes}[op]
        return (ops is None or op in ops) and route in table
    every = ("KMB", "CTB", "GMB", "NLB", "MTR_BUS", "LRT", "MTR_TRAIN")
    unknown = [r for r in routes if not any(has(op, r) for op in every)]
    if unknown and idx.stale and not os.environ.get("HK_ETA_NO_AUTO_REFRESH"):
        try:  # a brand-new route may be missing from an old snapshot (quick catch-up, no full Citybus crawl)
            idx = Index(do_refresh(ctb_quick=True), CACHE_INDEX)
        except Exception:  # noqa: BLE001
            pass

    def others(route):  # operators that take precedence over a minibus or NLB route of the same number
        return any(has(op, route) for op in ("KMB", "CTB", "MTR_BUS", "LRT", "MTR_TRAIN"))
    if any(has("GMB", r) and not others(r) for r in routes):
        pool(GMB_HOST).warm(1)  # its own host: start connecting while the stops are chosen

    def one(route):
        out = []
        if has("KMB", route) and has("CTB", route) and idx.joint(route):
            out.append(joint_route_eta(idx, route, args, now, lang))
        else:
            if has("KMB", route):
                out.append(kmb_route_eta(idx, route, args, now, lang))
            if has("CTB", route):
                out.append(ctb_route_eta(idx, route, args, now, lang))
        if has("LRT", route):
            out.append(lrt_route_eta(idx, route, args, now, lang))
        if has("MTR_BUS", route):
            out.append(mtr_route_eta(idx, route, args, now, lang))
        if has("MTR_TRAIN", route):  # an MTR line code, e.g. `eta TWL --stop "mong kok"`
            codes = resolve_stations(idx, args.stop)
            if not codes:
                out.append(([], ["MTR %s: pass --stop <station>, e.g. train \"mong kok\" --line %s"
                                 % (idx.tline_name(route, lang), route)]))
            else:
                out.append(train_records(idx, codes, args, now, lang, {route}))
        # Minibus and NLB numbers repeat bus numbers (minibus 1A, KMB 1A): they are queried when no bus
        # route matched the stop, or when asked for with --op. The bus answer is otherwise what people mean.
        minis = [op for op in ("GMB", "NLB") if has(op, route)]
        hit = any(r or any(not isinstance(n, Miss) for n in ns) for r, ns in out)
        if minis and hit:
            also = [(op, areas) for op in minis for areas in [mini_serves(idx, op, route, args)] if areas]
            if also:  # the user may have meant the minibus: say so, in one line
                out.append(([], ["%s is also a %s route stopping there: add --op %s for it" % (
                    route, " and ".join("minibus (%s)" % ", ".join(sorted(a)) if op == "GMB" else "NLB"
                                        for op, a in also), " / --op ".join(op.lower() for op, _ in also))]))
        else:
            out += [var_route_eta(idx, op, route, args, now, lang, brief=bool(out)) for op in minis]
        if not out:
            import difflib
            near = difflib.get_close_matches(route, sorted(set(idx.kroutes) | set(idx.croutes) | set(idx.mroutes)
                                                           | set(idx.vops["GMB"].routes) | set(idx.vops["NLB"].routes)
                                                           | idx.lroutes), n=6, cutoff=0.5)
            out.append(([], ["unknown route %r%s" % (route, "; similar: " + ", ".join(near) if near else "")]))
        elif len(out) > 1 and any(r for r, _ in out):
            # One number, different operators' routes (KMB 1 vs Citybus 1): drop the ones that did not match.
            out = [(r, [n for n in ns if not isinstance(n, Miss)]) for r, ns in out]
            names = sorted({OP_NAMES.get(x["op"], x["op"]) for r, _ in out for x in r})
            if len(names) > 1 and not args.stop and not args.near and not args.to:
                out.append(([], ["%s is a different route for each of %s; pass --stop or --to to narrow"
                                 % (route, " and ".join(names))]))
        return out

    recs, notes = [], []
    for route, res in zip(routes, pmap(one, routes, workers=4)):
        if isinstance(res, Exception):
            notes.append("%s: %s" % (route, res))
            continue
        for r, n in res:
            recs.extend(r)
            notes.extend(n)
    recs = prune_idle(recs, lang)
    emit(args, {"now": now.isoformat(timespec="seconds"), "results": recs, "notes": notes},
         lambda: print_by_route(recs, notes, now, lang, args.ids))
    return 0 if recs else 1


def prune_idle(recs, lang):
    """Drop 'not running now' lines (special service types, mostly) where the same route, direction
    and stop already has buses coming."""
    def idle(r):
        e = r["etas"]
        return len(e) == 1 and e[0]["min"] is None and e[0].get("note") == TEXT[lang]["not_running"]

    def key(r):  # minibus and NLB: variants of one route to the same place count as one direction
        return r["route"], r["dest"] if r["op"] in ("GMB", "NLB") else r.get("dir"), r["stop_id"]

    busy = {key(r) for r in recs if any(e["min"] is not None for e in r["etas"])}
    return [r for r in recs if not (idle(r) and key(r) in busy)]


def stop_candidates(idx, args, q):
    ranked = []
    qu = q.strip().upper()
    if args.op in ("all", "kmb"):
        if qu in idx.kstops:
            ranked.append((100, ("KMB", qu)))
        else:
            ranked += [(s, ("KMB", k)) for s, k in rank(q, ((k, v[:3]) for k, v in idx.kstops.items()))]
    if args.op in ("all", "ctb"):
        if qu in idx.cstops:
            ranked.append((100, ("CTB", qu)))
        else:
            ranked += [(s, ("CTB", k)) for s, k in rank(q, ((k, v[:3]) for k, v in idx.cstops.items()))]
    if args.op in ("all", "mtr"):
        if qu in idx.mstations:
            ranked.append((100, ("MTR_BUS", qu)))
        else:
            ranked += [(s, ("MTR_BUS", k)) for s, k in rank(q, ((k, v["names"]) for k, v in idx.mstations.items()))]
    for op in ("GMB", "NLB"):
        if args.op in ("all", op.lower()):
            table = idx.vops[op].stops
            if qu in table:
                ranked.append((100, (op, qu)))
            else:
                ranked += [(s, (op, k)) for s, k in rank(q, ((k, v[:3]) for k, v in table.items()))]

    def order(item):
        s, (op, k) = item
        terminal = k in idx.terminal_only(op)
        return (-s, terminal, len(idx.stop_names(op, k)[0]))  # boardable stops before arrival-only termini

    ranked.sort(key=order)
    return ranked


def pick_stops(idx, ranked, cap):
    """Best-scoring tier, capped per operator."""
    tier, seen = [], set()
    for k in top_tier(ranked, len(ranked)):
        if k[0] == "MTR_BUS":  # same-named platforms of the same route (e.g. U010/U011) add nothing
            st = idx.mstations[k[1]]
            sig = (tuple(sorted(st["routes"])), st["names"][0])
            if sig in seen:
                continue
            seen.add(sig)
        tier.append(k)
    kmb = [k for k in tier if k[0] == "KMB"][:cap]
    # A joint route's KMB and Citybus kerbs are queried as a pair anyway: skip stops that would repeat.
    ctb = within_budget(idx, [k for k in tier if k[0] == "CTB" and not covered(idx, "CTB", k[1], set(kmb))][:cap])
    kmb = [k for k in kmb if not covered(idx, "KMB", k[1], set(ctb))]
    rest = []
    for op in ("GMB", "NLB", "MTR_BUS"):
        mine = [k for k in tier if k[0] == op]
        if op != "MTR_BUS" and any(k[1] not in idx.terminal_only(op) for k in mine):
            mine = [k for k in mine if k[1] not in idx.terminal_only(op)]  # nobody boards there
        rest += mine[:cap]
    return kmb + ctb + rest


def joint_links(idx, keys):
    """Pair each picked KMB/Citybus stop with the other operator's kerb for every joint route there.
    Returns (links, extra KMB stops {stop: {(route, bound)}}, extra Citybus jobs {(stop, route): {dir}})."""
    picked = set(keys)
    links, hosts, parts = [], set(), set()
    extra_k, extra_c = {}, {}

    def link(host, part):
        pk = (part[0], host[1], part[1], part[2])
        if host in hosts or pk in parts or host in parts or pk in hosts:
            return False
        hosts.add(host)
        parts.add(pk)
        links.append((host, part))
        return True

    pairs = {(op, sid): [(r, d, idx.partner(r, op, d, sid)) for r, d in idx.stop_dirs(op, sid) if idx.joint(r)]
             for op, sid in keys if op in ("KMB", "CTB")}
    # 1. both kerbs were picked (Citybus stop matched next to a picked KMB stop): the KMB stop hosts
    for (op, sid), prs in pairs.items():
        for route, d, p in prs:
            if op == "CTB" and p and ("KMB", p[1]) in picked:
                link(("KMB", route, p[0], p[1]), ("CTB", d, sid))
    # 2. a picked stop hosts its partner kerb, fetched just for that route
    for (op, sid), prs in pairs.items():
        for route, d, p in prs:
            if p and link((op, route, d, sid), ("CTB" if op == "KMB" else "KMB",) + p):
                if op == "KMB" and ("CTB", p[1]) not in picked:
                    extra_c.setdefault((p[1], route), set()).add(p[0])
                elif op == "CTB" and ("KMB", p[1]) not in picked:
                    extra_k.setdefault(p[1], set()).add((route, p[0]))
    return links, extra_k, extra_c


def fetch_stop_records(idx, keys, now, lang, limit):
    """ETAs for every route at the given stops [(op, stop)], all requests in one parallel wave. On joint
    KMB/Citybus routes the other operator's kerb is queried as well and its buses merged in."""
    links, extra_k, extra_c = joint_links(idx, keys)
    jobs = [("KMB", sid) for op, sid in keys if op == "KMB"] + [("KMB", sid) for sid in sorted(extra_k)]
    ctb = [(sid, r) for op, sid in keys if op == "CTB" for r in idx.cstop_routes(sid)]
    jobs += [("CTB", j) for j in ctb] + [("CTB", j) for j in sorted(extra_c) if j not in set(ctb)]
    jobs += [("MTR_BUS", r) for r in sorted({r for op, sid in keys if op == "MTR_BUS"
                                             for r in idx.mstations[sid]["routes"]})]
    for vop in ("GMB", "NLB"):
        jobs += [(vop, j) for j in var_jobs(vop, [(v, sid) for op, sid in keys if op == vop
                                                  for v in idx.vops[vop].at(sid)])]

    def run(job):
        if job[0] == "KMB":
            return kmb_get("stop-eta/" + job[1])
        if job[0] == "CTB":
            return ctb_get(*job[1])
        if job[0] in ("GMB", "NLB"):
            return var_run(job[0], job[1])
        return mtr_get(job[1])

    res = dict(zip(jobs, pmap(run, jobs, workers=FANOUT)))
    recs, notes, empty, failed = [], [], [], []
    for op, sid in keys:
        before, nfail = len(recs), len(failed)
        if op == "KMB":
            items = res[("KMB", sid)]
            if isinstance(items, Exception):
                notes.append("KMB stop %s: %s" % (sid, items))
                continue
            recs += kmb_stop_records(idx, sid, items, now, lang, limit)
        elif op == "CTB":
            for route in idx.cstop_routes(sid):
                items = res[("CTB", (sid, route))]
                if isinstance(items, Exception):
                    failed.append((route, items))
                    continue
                recs += ctb_records_at(idx, route, sid, items, now, lang, limit)
        elif op in ("GMB", "NLB"):
            for vid in idx.vops[op].at(sid):
                data = res[(op, sid if op == "GMB" else (vid, sid))]
                if isinstance(data, Exception):
                    failed.append((idx.vops[op].vars[vid]["route"], data))
                    continue
                recs.append(var_record(idx, op, vid, sid, data, now, lang, limit))
            recs[before:] = merge_variants(recs[before:], limit)
        else:
            for route in sorted(idx.mstations[sid]["routes"], key=route_sort_key):
                data = res[("MTR_BUS", route)]
                if isinstance(data, Exception):
                    notes.append("MTR Bus %s: %s" % (route, data))
                    continue
                recs += mtr_records_at(idx, route, data, sid, now, lang, limit)
        if len(recs) == before and len(failed) == nfail:
            empty.append("%s [%s]" % (idx.stop_name(op, sid, lang), sid))
    for sid, only in extra_k.items():
        items = res[("KMB", sid)]
        if not isinstance(items, Exception):
            recs += kmb_stop_records(idx, sid, items, now, lang, limit, only)
    for (sid, route), dirs in extra_c.items():
        items = res[("CTB", (sid, route))]
        if isinstance(items, Exception):
            failed.append((route, items))
        else:
            recs += ctb_records_at(idx, route, sid, items, now, lang, limit, dirs)
    if failed:
        notes.append("%d route requests failed (%s: %s)" % (len(failed), failed[0][0], failed[0][1]))
    recs = merge_joint(idx, recs, links, limit, lang)
    if empty:
        notes.append("no departures reported now (not running, or buses terminate there): " + "; ".join(empty))
    return recs, notes


def cmd_stop(idx, args):
    now = now_hkt()
    lang = resolve_lang(args, args.query)
    ranked = stop_candidates(idx, args, args.query)
    keys = pick_stops(idx, ranked, args.max)
    if not keys:
        print("no stop matching %r (try fewer words, or Chinese name)" % args.query)
        return 1
    recs, notes = fetch_stop_records(idx, keys, now, lang, args.limit)
    shown = {idx.stop_name(op, k, lang) for op, k in keys}
    others = []
    for _, (op, k) in ranked:
        n = idx.stop_name(op, k, lang)
        if n not in shown and n not in others:
            others.append(n)
        if len(others) >= 8:
            break
    if others:
        notes.append("other stops matching %r: %s" % (args.query, " | ".join(others)))
    emit(args, {"now": now.isoformat(timespec="seconds"), "results": recs, "notes": notes},
         lambda: print_by_stop(recs, notes, now, lang, ids=args.ids))
    return 0 if recs else 1


def cmd_nearby(idx, args):
    now = now_hkt()
    lang = args.lang if args.lang != "auto" else "en"
    lat, lon = args.lat, args.lon
    cands = []
    if args.op in ("all", "kmb"):
        cands += [(dist_m(lat, lon, v[3], v[4]), ("KMB", k)) for k, v in idx.kstops.items()]
    if args.op in ("all", "ctb"):
        cands += [(dist_m(lat, lon, v[3], v[4]), ("CTB", k)) for k, v in idx.cstops.items()]
    if args.op in ("all", "mtr"):
        cands += [(dist_m(lat, lon, v["lat"], v["lon"]), ("MTR_BUS", k)) for k, v in idx.mstations.items()]
    for op in ("GMB", "NLB"):
        if args.op in ("all", op.lower()):
            cands += [(dist_m(lat, lon, v[3], v[4]), (op, k)) for k, v in idx.vops[op].stops.items()
                      if idx.vops[op].at(k)]
    keys, dists = [], {}
    for d, k in sorted(c for c in cands if c[0] <= args.radius):
        if k[0] in ("KMB", "CTB") and covered(idx, k[0], k[1], set(keys)):
            continue  # the same kerb as a closer stop of the other operator, on joint routes only
        if k[0] == "CTB" and len(within_budget(idx, keys + [k])) <= len(keys):
            continue  # Citybus request budget spent
        keys.append(k)
        dists[k] = round(d)
        if len(keys) >= args.max:
            break
    if not keys:
        print("no stops within %dm of %.5f,%.5f (raise --radius)" % (args.radius, lat, lon))
        return 1
    recs, notes = fetch_stop_records(idx, keys, now, lang, args.limit)
    for r in recs:
        r["dist_m"] = dists[(r.get("stop_op", r["op"]), r["stop_id"])]
    recs.sort(key=lambda r: r["dist_m"])
    emit(args, {"now": now.isoformat(timespec="seconds"), "results": recs, "notes": notes},
         lambda: print_by_stop(recs, notes, now, lang, dists, args.ids))
    return 0 if recs else 1


def cmd_route(idx, args):
    lang = resolve_lang(args, args.to)
    li = LANG_IDX[lang]
    found = False
    out = []
    for raw in args.routes:
        route = raw.strip().upper()
        for v in idx.kroutes.get(route, []):
            if args.to and not score(args.to, v["dest"]):
                continue
            found = True
            ids = idx.krs.get("%s|%s|%s" % (route, v["bound"], v["st"]), [])
            item = {"op": "KMB", "route": route, "bound": v["bound"], "service_type": v["st"],
                    "orig": v["orig"][li], "dest": v["dest"][li],
                    "stops": [{"seq": i, "id": s, "name": idx.kname(s, lang)} for i, s in enumerate(ids, 1)]}
            if idx.joint(route) and v["bound"] in idx.joint(route)["KMB"]:
                item["joint"] = "CTB"
            out.append(item)
        for d in idx.croutes.get(route, {}).get("dirs", []):
            j = idx.joint(route)
            if (j and d in j["CTB"]) or (args.to and not score(args.to, idx.cdest(route, d))):
                continue  # a joint route's Citybus stop list repeats KMB's
            found = True
            ids = idx.crs["%s|%s" % (route, d)]
            out.append({"op": "CTB", "route": route, "dir": d, "orig": idx.cdest(route, "I" if d == "O" else "O")[li],
                        "dest": idx.cdest(route, d)[li],
                        "stops": [{"seq": i, "id": s, "name": idx.cname(s, lang)} for i, s in enumerate(ids, 1)]})
        for var in idx.mroutes.get(route, []):
            for line, direction in ((var["up"], "O"), (var["down"], "I")):
                if not line or (args.to and not score(args.to, idx.mlines[line]["dest"])):
                    continue
                found = True
                ids = idx.mseq.get((var["ref"], direction), [])
                out.append({"op": "MTR_BUS", "route": route, "line": line, "name": var["name"][li],
                            "dest": idx.mline_dest(line, lang), "circular": var["circular"],
                            "stops": [{"seq": i, "id": s, "name": idx.mname(s, lang)} for i, s in enumerate(ids, 1)]})
        for op in ("GMB", "NLB"):
            if route not in idx.minis(op):
                continue
            o = idx.vops[op]
            for vid in o.routes.get(route, []):
                v = o.vars[vid]
                if args.to and not score(args.to, v["dest"]):
                    continue
                found = True
                item = {"op": op, "route": route, "id": vid, "orig": v["orig"][li], "dest": v["dest"][li],
                        "stops": [{"seq": i, "id": s, "name": idx.stop_name(op, s, lang)}
                                  for i, s in enumerate(v["stops"], 1)]}
                if v.get("area"):
                    item["area"] = area_name(v["area"], lang)
                out.append(item)
        if route in idx.lroutes:
            for (line, direction), ids in sorted(idx.lseq.items()):
                dest = idx.lstops[ids[-1]]["names"]
                if line != route or (args.to and not score(args.to, dest)):
                    continue
                found = True
                out.append({"op": "LRT", "route": line, "dir": direction, "orig": idx.stop_name("LRT", ids[0], lang),
                            "dest": dest[LANG_IDX[lang]],
                            "stops": [{"seq": i, "id": s, "name": idx.stop_name("LRT", s, lang)}
                                      for i, s in enumerate(ids, 1)]})
        if route in idx.tlines:
            for (line, direction), codes in sorted(idx.tseq.items()):
                if line != route or (args.to and not score(args.to, idx.tstations[codes[-1]]["names"])):
                    continue
                found = True
                out.append({"op": "MTR_TRAIN", "route": line, "line": idx.tline_name(line, lang),
                            "dir": direction, "dest": idx.tname(codes[-1], lang),
                            "stops": [{"seq": i, "id": c, "name": idx.tname(c, lang)} for i, c in enumerate(codes, 1)]})
    if not found:
        print("unknown route(s): %s" % ", ".join(args.routes))
        return 1

    def printer():
        for it in out:
            if it["op"] == "MTR_TRAIN":
                print("MTR %s -> %s (%s, %d stations)" % (it["line"], it["dest"], it["dir"], len(it["stops"])))
            elif it["op"] == "KMB":
                special = "" if it["service_type"] == "1" else " [special service type %s]" % it["service_type"]
                joint = " [joint KMB/Citybus route: ETAs include both]" if it.get("joint") else ""
                print("KMB %s %s -> %s (bound %s%s, %d stops)%s" % (it["route"], it["orig"], it["dest"], it["bound"],
                                                                  special, len(it["stops"]), joint))
                if it["service_type"] != "1" and not args.all:
                    continue
            elif it["op"] == "CTB":
                print("Citybus %s %s -> %s (dir %s, %d stops)" % (it["route"], it["orig"], it["dest"], it["dir"],
                                                                 len(it["stops"])))
            elif it["op"] in ("GMB", "NLB"):
                print("%s %s%s %s -> %s (id %s, %d stops)" % (OP_NAMES[it["op"]], it["route"], " (%s)" % it["area"]
                                                              if it.get("area") else "", it["orig"], it["dest"],
                                                              it["id"], len(it["stops"])))
            elif it["op"] == "LRT":
                print("Light Rail %s %s -> %s (dir %s, %d stops)" % (it["route"], it["orig"], it["dest"], it["dir"],
                                                                    len(it["stops"])))
            else:
                print("MTR Bus %s %s -> %s (lineRef %s, %d stops)" % (it["route"], it["name"], it["dest"],
                                                                     it["line"], len(it["stops"])))
            print("  " + " > ".join("%d %s" % (s["seq"], s["name"]) for s in it["stops"]))
        if not args.all and any(i["op"] == "KMB" and i["service_type"] != "1" for i in out):
            print("note: special service stop lists hidden; pass --all to show")

    emit(args, {"results": out}, printer)
    return 0


def cmd_train(idx, args):
    now = now_hkt()
    lang = resolve_lang(args, args.station, args.to)
    codes = resolve_stations(idx, args.station)
    if not codes:
        names = [v["names"][0] for v in idx.tstations.values()]
        import difflib
        near = difflib.get_close_matches(strip_station_words(args.station).title(), names, n=5, cutoff=0.5)
        print("no MTR station matching %r%s" % (args.station, "; similar: " + ", ".join(near) if near else ""))
        return 1
    lines = resolve_lines(idx, args.line)
    if args.line and not lines:
        print("unknown MTR line %r; lines: %s" % (args.line, ", ".join(
            "%s %s" % (c, idx.tline_name(c, lang)) for c in sorted(idx.tlines))))
        return 1
    recs, notes = train_records(idx, codes, args, now, lang, lines)
    emit(args, {"now": now.isoformat(timespec="seconds"), "results": recs, "notes": notes},
         lambda: print_trains(recs, notes, now, lang))
    return 0 if recs else 1


def cmd_lrt(idx, args):
    now = now_hkt()
    lang = resolve_lang(args, args.station, args.to)
    sids = resolve_lrt(idx, args.station)
    if not sids:
        import difflib
        near = difflib.get_close_matches(strip_lrt_words(args.station).title(),
                                         [v["names"][0] for v in idx.lstops.values()], n=5, cutoff=0.5)
        print("no Light Rail stop matching %r%s" % (args.station, "; similar: " + ", ".join(near) if near else ""))
        return 1
    routes = None
    if args.route:
        r = args.route.strip().upper()
        if r not in idx.lroutes:
            print("unknown Light Rail route %r; routes: %s" % (args.route, " ".join(sorted(idx.lroutes,
                                                                                         key=route_sort_key))))
            return 1
        routes = {r, r + "*"}
    recs, notes = lrt_records(idx, sids, args, now, lang, routes)
    emit(args, {"now": now.isoformat(timespec="seconds"), "results": recs, "notes": notes},
         lambda: print_lrt(recs, notes, now, lang))
    return 0 if recs else 1


def cmd_find(idx, args):
    lang = resolve_lang(args, args.query)
    ranked = stop_candidates(idx, args, args.query) if args.op not in ("train", "lrt") else []
    if args.op in ("all", "train"):
        q = strip_station_words(args.query) or args.query
        ranked += [(sc, ("MTR_TRAIN", c)) for sc, c in rank(q, ((c, v["names"]) for c, v in idx.tstations.items()))]
    if args.op in ("all", "lrt"):
        q = strip_lrt_words(args.query) or args.query
        ranked += [(sc, ("LRT", k)) for sc, k in rank(q, ((k, v["names"]) for k, v in idx.lstops.items()))]
    rail = {"MTR_TRAIN": 0, "LRT": 1}
    ranked.sort(key=lambda x: (-x[0], rail.get(x[1][0], 2)))  # stable: keeps bus ordering within ties
    ranked = ranked[:args.max]
    out = []
    for s, (op, k) in ranked:
        if op == "MTR_TRAIN":
            out.append({"op": op, "id": k, "name": idx.tname(k, lang), "score": s,
                        "routes": [idx.tline_name(l, lang) for l in sorted(idx.tstations[k]["lines"])]})
            continue
        if op == "LRT":
            out.append({"op": op, "id": k, "name": idx.stop_name(op, k, lang), "score": s,
                        "routes": sorted(idx.lstops[k]["routes"], key=route_sort_key)})
            continue
        if op in ("KMB", "CTB", "GMB", "NLB"):
            v = idx.stop_table(op)[k]
            out.append({"op": op, "id": k, "name": v[LANG_IDX[lang]], "lat": v[3], "lon": v[4],
                        "routes": idx.routes_at(op, k), "score": s})
        else:
            v = idx.mstations[k]
            out.append({"op": "MTR_BUS", "id": k, "name": v["names"][LANG_IDX[lang]], "lat": v["lat"], "lon": v["lon"],
                        "routes": sorted(v["routes"], key=route_sort_key), "score": s})
    if not out:
        print("no stop matching %r" % args.query)
        return 1

    def printer():
        for it in out:
            if it["op"] == "MTR_TRAIN":
                print("MTR station %s [%s] lines: %s" % (it["name"], it["id"], ", ".join(it["routes"])))
                continue
            kind = "stop" if it["op"] in ("LRT", "GMB") else ""
            print("%s%s %s [%s] routes: %s" % (OP_NAMES[it["op"]], " " + kind if kind else "", it["name"], it["id"],
                                              " ".join(it["routes"]) or "-"))

    emit(args, {"results": out}, printer)
    return 0


# ------------------------------------------------------------------ warm server
# A call spends ~45 ms starting Python and loading the index, and ~120 ms opening each HTTPS
# connection (DNS + TCP + TLS) before its first request. An agent usually asks several things within
# minutes, so after answering, the launcher leaves a server running in the background (start_server).
# It keeps the index loaded and connections open - the APIs close idle ones after 90 s (KMB) or 240 s,
# so it re-opens them shortly before - and later calls hand it their arguments over a Unix socket in
# the cache folder (hk_eta.py: ask_server). It exits after SERVER_IDLE_S without a call, or at once
# when the script changes. If it is not running, or anything about it fails, a call simply runs
# in-process as before. HK_ETA_NO_SERVER=1 turns it off.

SERVED_CMDS = ("eta", "train", "lrt", "stop", "nearby", "route", "find")
SERVER_IDLE_S = float(os.environ.get("HK_ETA_SERVER_IDLE", "600"))
KEEPALIVE_S = {KMB_HOST: 80, RT_HOST: 225, GMB_HOST: 225}  # re-open idle connections before servers drop them
SERVER_BASE = {KMB_HOST: 1, RT_HOST: 2, GMB_HOST: 1}  # kept open from the start: the next question may be any
MAX_IDLE_CONNS = 32  # per host: idle connections a busy stop query opened are kept (none re-opened) until they age out
SERVING = False
_snapshot_lock = threading.Lock()


def code_key():
    st = os.stat(os.path.abspath(__file__))
    return [st.st_mtime_ns, st.st_size]


def start_server(launcher, path, argv):
    """After an in-process answer: start the warm server for the next call, detached. Backs off for an
    hour if servers die young here (a sandbox that kills background processes)."""
    if os.name != "posix" or os.environ.get("HK_ETA_NO_SERVER") or not argv or argv[0] not in SERVED_CMDS:
        return
    try:
        run = os.path.dirname(path)
        os.makedirs(run, mode=0o700, exist_ok=True)
        failed, started = os.path.join(run, "failed"), path + ".started"
        if os.path.exists(failed) and time.time() - os.path.getmtime(failed) < 3600:
            return
        if os.path.exists(started):  # a server was started; it removes this file when it exits normally
            age = time.time() - os.path.getmtime(started)
            if age < 30:
                return  # still starting up
            os.remove(started)
            if age < SERVER_IDLE_S:  # it died before its idle time: do not keep starting new ones
                open(failed, "w").close()
                return
        open(started, "w").close()
        import subprocess
        subprocess.Popen([sys.executable, launcher, "--serve", path, argv[0]], cwd=run,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
    except Exception:  # noqa: BLE001 - best effort only
        pass


class _PerThreadOut:
    """sys.stdout / sys.stderr inside the server: each call's thread writes to its own buffer."""

    def __init__(self, base):
        self.base, self.local = base, threading.local()

    def write(self, s):
        buf = getattr(self.local, "buf", None)
        return (buf if buf is not None else self.base).write(s)

    def flush(self):
        pass

    def __getattr__(self, name):
        return getattr(self.base, name)


def _plan_targets(cmd, targets):
    for host, n in PREWARM.get(cmd, {}).items():
        targets[host] = max(targets.get(host, 0), n)


def _keep_warm(state):
    """Every 2 s: drop idle connections the server has closed or is about to, trim extras, and re-open
    up to the number recent commands needed."""
    import select
    while True:
        time.sleep(2)
        for host, p in list(_pools.items()):
            if p.proxy is False:
                continue
            with p.cv:
                now, keep = time.monotonic(), []
                for c in p.idle:
                    try:
                        dead = (now - c.idle_since > KEEPALIVE_S.get(host, 50) or c.sock is None
                                or select.select([c.sock], [], [], 0)[0])  # readable while idle = closed
                    except (OSError, ValueError):
                        dead = True
                    (c.close() if dead else keep.append(c))
                keep.sort(key=lambda c: c.idle_since)
                while len(keep) > MAX_IDLE_CONNS:
                    keep.pop(0).close()
                p.idle[:] = keep
            if time.monotonic() - p.failed_at > 30:  # not while the host is unreachable
                p.warm(state["targets"].get(host, 1))


def _handle(conn, state):
    import io
    reply = {}
    try:
        conn.settimeout(5)
        data = b""
        while not data.endswith(b"\n"):
            chunk = conn.recv(65536)
            if not chunk or len(data) > 1 << 20:
                return
            data += chunk
        req = json.loads(data)
        if req.get("ping"):
            reply = {"pid": os.getpid(), "served": state["served"]}
        elif req.get("key") != state["key"] or code_key() != state["key"]:
            # The script changed: step aside before replying, so the caller (which then answers
            # in-process) can start a server of the new code and does not take this one for a crash.
            state["stop"] = True
            _release(state)
            reply = {"restart": True}
        else:
            argv = [str(a) for a in req.get("argv") or []]
            out, err = io.StringIO(), io.StringIO()
            sys.stdout.local.buf, sys.stderr.local.buf = out, err
            try:
                prewarm(argv)  # tops up to what this command needs (a no-op when enough are open)
                code = main(argv)
            except SystemExit as e:  # argparse: --help, bad arguments
                code = e.code if isinstance(e.code, int) else (0 if e.code is None else 2)
            except Exception as e:  # noqa: BLE001
                err.write("error: %s\n" % e)
                code = 2
            finally:
                sys.stdout.local.buf = sys.stderr.local.buf = None
            state["served"] += 1
            _plan_targets(argv[0] if argv else "", state["targets"])
            reply = {"code": code, "out": out.getvalue(), "err": err.getvalue()}
        conn.sendall(json.dumps(reply, ensure_ascii=False).encode("utf-8"))
    except Exception:  # noqa: BLE001 - the caller falls back to running in-process
        pass
    finally:
        conn.close()
        state["last"] = time.monotonic()
    idx = _loaded.get("idx")
    if idx is not None and idx.snapshot_due:  # a refreshed index: snapshot it for later cold starts
        with _snapshot_lock:
            if idx.snapshot_due:
                idx.snapshot_due = write_snapshot(idx)


def _release(state):
    """Give up the server's address: once, at exit or as soon as the script changed."""
    with state["release_lock"]:
        if state["released"]:
            return
        state["released"] = True
        for f in (state["started"], state["path"]):  # the socket goes last: its absence means the server is gone
            try:
                os.remove(f)
            except OSError:
                pass
        state["lock"].close()  # lets a new server take the address


def serve(path, cmd):
    """The warm server (hk_eta.py --serve PATH CMD): one per Python version and environment."""
    global SERVING
    import fcntl
    SERVING = True
    run, started = os.path.dirname(path), path + ".started"
    lock = open(path + ".lock", "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # another server already answers at this address
    srv = None
    try:
        if os.path.exists(path):
            os.unlink(path)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        old = os.umask(0o077)
        try:
            srv.bind(path)
        finally:
            os.umask(old)
        srv.listen(16)
    except OSError:  # e.g. the path is too long for a Unix socket: stop trying for a while
        open(os.path.join(run, "failed"), "w").close()
        if srv is not None:
            srv.close()
        return
    state = {"key": code_key(), "last": time.monotonic(), "served": 0, "stop": False,
             "targets": dict(SERVER_BASE),
             "path": path, "started": started, "lock": lock, "released": False,
             "release_lock": threading.Lock()}
    sys.stdout, sys.stderr = _PerThreadOut(sys.stdout), _PerThreadOut(sys.stderr)
    _plan_targets(cmd, state["targets"])
    if not os.environ.get("HK_ETA_NO_PREWARM"):
        threading.Thread(target=ssl_context, daemon=True).start()
        for host, n in state["targets"].items():
            if pool(host).proxy is not False:
                pool(host).warm(n)
    try:
        idx = load_index(allow_refresh=False)
        if idx.snapshot_due:
            idx.snapshot_due = write_snapshot(idx)
    except Exception:  # noqa: BLE001 - a call will report it
        pass
    threading.Thread(target=_keep_warm, args=(state,), daemon=True).start()
    srv.settimeout(1.0)
    try:
        while not state["stop"] and time.monotonic() - state["last"] < SERVER_IDLE_S:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            state["last"] = time.monotonic()
            # Not a daemon: the process waits for calls in flight (and their replies) before it exits.
            threading.Thread(target=_handle, args=(conn, state)).start()
    finally:
        srv.close()
        _release(state)


def parse_latlon(s):
    try:
        lat, lon = (float(x) for x in s.replace(" ", "").split(","))
        return lat, lon
    except ValueError:
        raise argparse.ArgumentTypeError("expected LAT,LON e.g. 22.3193,114.1694")


def main(argv=None):
    p = argparse.ArgumentParser(prog="hk_eta.py",
                                description="Hong Kong real-time ETA: KMB/LWB, Citybus, green minibus, NLB, "
                                            "MTR Bus, MTR trains, Light Rail")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--lang", choices=["auto", "en", "tc", "sc"], default="auto",
                        help="output language; auto = tc if the query has Chinese, else en")
    common.add_argument("--json", action="store_true", help="machine-readable output")
    common.add_argument("--limit", type=int, default=3, help="ETAs per route/stop (default 3)")
    common.add_argument("--ids", action="store_true", help="show bus stop IDs in text output")
    sub = p.add_subparsers(dest="cmd", required=True)

    e = sub.add_parser("eta", parents=[common], help="next buses for route(s), at a stop or near a point")
    e.add_argument("routes", nargs="+", help="route number(s) or MTR line code(s), e.g. 1A 270 A21 K76 3M 505 TWL")
    g = e.add_mutually_exclusive_group()
    g.add_argument("--stop", help="stop name (en/繁/简, partial ok) or stop ID")
    g.add_argument("--near", type=parse_latlon, metavar="LAT,LON", help="closest stop on the route per direction")
    e.add_argument("--to", help="only the direction heading to this destination (partial name ok)")
    e.add_argument("--radius-route", type=int, default=1500, help=argparse.SUPPRESS)
    e.add_argument("--op", choices=["all", "kmb", "ctb", "gmb", "nlb", "mtr", "lrt", "train"], default="all",
                   help="only this operator: gmb = green minibus, mtr = MTR Bus, lrt = Light Rail")

    t = sub.add_parser("train", parents=[common], help="next MTR trains at a station")
    t.add_argument("station", help="station name (en/繁, partial ok) or code, e.g. 'mong kok', 旺角, MOK")
    t.add_argument("--line", help="only this line: code (TWL) or name (Tsuen Wan Line, 荃灣綫)")
    t.add_argument("--to", help="only trains that stop at this station (handles branches and short workings)")

    lr = sub.add_parser("lrt", parents=[common], help="next Light Rail trains at a stop")
    lr.add_argument("station", help="stop name (en/繁, partial ok), stop ID or code, e.g. 'siu hong', 兆康, 430")
    lr.add_argument("--route", help="only this route, e.g. 505 or 614P")
    lr.add_argument("--to", help="only trains that later stop here")

    s = sub.add_parser("stop", parents=[common], help="all bus routes arriving at a stop")
    s.add_argument("query", help="stop name or ID")
    s.add_argument("--op", choices=["all", "kmb", "ctb", "gmb", "nlb", "mtr"], default="all",
                   help="gmb = green minibus, mtr = MTR Bus")
    s.add_argument("--max", type=int, default=6, help="max stops to query (default 6)")

    n = sub.add_parser("nearby", parents=[common], help="ETAs at stops near a location")
    n.add_argument("lat", type=float)
    n.add_argument("lon", type=float)
    n.add_argument("--radius", type=int, default=250, help="metres (default 250)")
    n.add_argument("--op", choices=["all", "kmb", "ctb", "gmb", "nlb", "mtr"], default="all",
                   help="gmb = green minibus, mtr = MTR Bus")
    n.add_argument("--max", type=int, default=6, help="max stops (default 6)")

    r = sub.add_parser("route", parents=[common], help="route directions and stops (offline)")
    r.add_argument("routes", nargs="+")
    r.add_argument("--to")
    r.add_argument("--all", action="store_true", help="also list stops of special service types")

    f = sub.add_parser("find", parents=[common], help="search stops and stations by name (offline)")
    f.add_argument("query")
    f.add_argument("--op", choices=["all", "kmb", "ctb", "gmb", "nlb", "mtr", "train", "lrt"], default="all")
    f.add_argument("--max", type=int, default=10)

    rf = sub.add_parser("refresh", help="re-download static route/stop data")
    rf.add_argument("--quiet", action="store_true")
    rf.add_argument("--bundle", action="store_true",
                    help="(maintainers) re-crawl all Citybus data (~3,400 requests) and write the bundled snapshot")

    args = p.parse_args(argv)
    if hasattr(args, "limit"):
        args.limit = max(1, args.limit)

    if args.cmd == "refresh":
        try:
            d = do_refresh(ctb_force=args.bundle)
            if args.bundle:
                write_index(d, BUNDLED_INDEX)
        except Exception as ex:  # noqa: BLE001
            if not args.quiet:
                print("refresh failed: %s" % ex, file=sys.stderr)
            return 2
        if not args.quiet:
            print("index refreshed %s: KMB %d route variants, %d stops; Citybus %d routes, %d stops; "
                  "minibus %d routes, %d stops; NLB %d route directions, %d stops; MTR Bus %d variants, %d stops; "
                  "MTR %d lines, %d stations; Light Rail %d routes, %d stops -> %s" % (
                      d["built"], len(d["kmb"]["routes"]), len(d["kmb"]["stops"]), len(d["ctb"]["routes"]),
                      len(d["ctb"]["stops"]), len(d["gmb"]["routes"]), len(d["gmb"]["stops"]),
                      len(d["nlb"]["routes"]), len(d["nlb"]["stops"]), len(d["mtr"]["routes"]),
                      len({x[4] for x in d["mtr"]["stops"]}), len({x[0] for x in d["train"]["stations"]}),
                      len({x[2] for x in d["train"]["stations"]}), len({x[0] for x in d["lrt"]["stops"]}),
                      len({x[3] for x in d["lrt"]["stops"]}), CACHE_INDEX))
        return 0

    try:
        idx = load_index()
    except Exception as ex:  # noqa: BLE001
        print("error: %s" % ex, file=sys.stderr)
        return 2
    handler = {"eta": cmd_eta, "train": cmd_train, "lrt": cmd_lrt, "stop": cmd_stop, "nearby": cmd_nearby,
               "route": cmd_route, "find": cmd_find}
    try:
        return handler[args.cmd](idx, args)
    except RuntimeError as ex:
        print("error: %s" % ex, file=sys.stderr)
        return 2
    finally:
        sys.stdout.flush()  # the answer is out: housekeeping below never delays it
        if not SERVING:  # the warm server keeps responses in memory, and writes snapshots between calls
            rt_cache.flush()
            if idx.snapshot_due:
                write_snapshot(idx)
        if idx.stale:
            background_refresh()


if __name__ == "__main__":
    prewarm(sys.argv[1:])
    sys.exit(main())
