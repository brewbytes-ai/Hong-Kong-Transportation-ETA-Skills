"""Latency benchmark against the live APIs: what the agent experiences per call.

Run:  python3 tests/bench.py [runs]   (keep runs small: Citybus rate-limits clients that send thousands of requests)
Reports wall time per command (process start to exit, as an agent's shell tool sees it) and the
output size the agent has to read (~tokens = chars / 4), for:
  cold  every call starts from scratch (HK_ETA_NO_SERVER=1): Python start-up, index load, new connections
  warm  the call is answered by the warm server an earlier call left running (index loaded,
        connections open): an agent's second and later questions within 10 minutes
Cold and warm runs alternate, so the operators' CDN caches (10-45 s) favour neither.

The script's own response cache is off (HK_ETA_NO_CACHE) except in the last case.
"""

import importlib.util
import json
import os
import socket
import statistics
import subprocess
import sys
import time
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "skills", "hk-transit-eta", "scripts", "hk_eta.py")

CASES = [
    ("offline: find stop", ["find", "chuk yuen"]),
    ("offline: route stops", ["route", "1A"]),
    ("KMB route @ stop", ["eta", "1", "--stop", "chuk yuen"]),
    ("KMB 3 routes @ stop", ["eta", "1A", "2", "6", "--stop", "mong kok"]),
    ("KMB route near GPS", ["eta", "1A", "--near", "22.3193,114.1694"]),
    ("MTR Bus route @ stop", ["eta", "K76", "--stop", "天恆"]),
    ("Citybus route @ stop", ["eta", "A11", "--stop", "north point"]),
    ("joint KMB+Citybus @ stop", ["eta", "101", "--stop", "morrison hill"]),
    ("all routes @ stop (KMB+MTR Bus)", ["stop", "Tin Shui Wai Station"]),
    ("all routes @ stop (KMB+Citybus)", ["stop", "金鐘"]),
    ("nearby GPS (Mong Kok)", ["nearby", "22.3193", "114.1694"]),
    ("nearby GPS (Admiralty)", ["nearby", "22.2794", "114.1651"]),
    ("whole-route overview", ["eta", "1A", "--to", "star ferry"]),
    ("minibus route @ stop", ["eta", "11M", "--stop", "hang hau", "--op", "gmb"]),
    ("NLB route @ stop", ["eta", "3M", "--stop", "tung chung", "--op", "nlb"]),
    ("Light Rail stop (all routes)", ["lrt", "siu hong"]),
    ("all routes @ stop (minibus)", ["stop", "坑口站"]),
    ("MTR train @ station", ["train", "mong kok"]),
    ("MTR train, 4-line interchange", ["train", "admiralty"]),
    ("MTR train --to (branch)", ["train", "tseung kwan o", "--to", "yau tong"]),
    ("bus + train in one call", ["eta", "1A", "TWL", "--stop", "mong kok"]),
    # Bus answers stay reusable for 20 s; Next Train and Light Rail answers usually reach the script with an
    # Age close to their max-age=10, so a train query mostly misses the local cache.
    ("repeat within 20 s (cache)", ["eta", "1A", "--stop", "mong kok"], {"HK_ETA_NO_CACHE": ""}),
]


def server_path(env):
    spec = importlib.util.spec_from_file_location("hk_eta_launcher", SCRIPT)
    launcher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(launcher)
    with mock.patch.dict(os.environ, env, clear=True):
        return launcher.server_path()


def stop_server(env):
    """Ask the bench's own servers to exit (a request with a wrong key does that)."""
    try:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect(server_path(env))
        s.sendall(json.dumps({"key": None}).encode() + b"\n")
        s.recv(100)
        s.close()
    except OSError:
        pass


def timed(args, env):
    t = time.perf_counter()
    p = subprocess.run([sys.executable, SCRIPT] + args, capture_output=True, text=True, env=env)
    return time.perf_counter() - t, p.stdout


def main():
    runs = int(sys.argv[1]) if len(sys.argv) > 1 else 3
    base = dict(os.environ, HK_ETA_NO_AUTO_REFRESH="1", HK_ETA_NO_CACHE="1")
    print("%-32s %8s %8s  %s" % ("case", "cold", "warm", "~tokens"))
    envs = []
    for case in CASES:
        name, args, extra = case if len(case) == 3 else case + ({},)
        warm_env = {k: v for k, v in dict(base, **extra).items() if v}
        cold_env = dict(warm_env, HK_ETA_NO_SERVER="1")
        if warm_env not in envs:
            envs.append(warm_env)
        timed(args, warm_env)  # leaves (or primes) the warm server
        time.sleep(0.3)        # let a newly started server come up
        cold, warm, out = [], [], ""
        for r in range(runs):
            for kind in (("cold", "warm") if r % 2 == 0 else ("warm", "cold")):
                t, out = timed(args, cold_env if kind == "cold" else warm_env)
                (cold if kind == "cold" else warm).append(t)
        print("%-32s %7.2fs %7.2fs  %d" % (name, statistics.median(cold), statistics.median(warm), len(out) // 4))
    for env in envs:
        stop_server(env)


if __name__ == "__main__":
    main()
