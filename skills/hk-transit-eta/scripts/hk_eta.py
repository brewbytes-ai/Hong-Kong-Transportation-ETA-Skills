#!/usr/bin/env python3
"""hk_eta.py - real-time Hong Kong transit ETA for AI agents: KMB/LWB and Citybus buses, green
minibus, NLB, MTR Bus, MTR trains, Light Rail. Zero dependencies (Python 3.8+ standard library).

  eta ROUTE [ROUTE ...] [--stop NAME|ID | --near LAT,LON] [--to DEST] [--op OPERATOR]
  train STATION [--line L] [--to STATION]   next MTR trains at a station
  lrt STOP [--route R] [--to STOP]          next Light Rail trains at a stop
  stop NAME|ID             every bus and minibus route arriving at a stop
  nearby LAT LON           stops near a location, with ETAs
  route ROUTE              directions and stop lists (no network)
  find NAME                search stops by name (no network)
  refresh                  re-download the static route/stop index

Run any command with --help for its options. The code is in hk_eta_core.py. This launcher first
asks the warm server a previous call left running (see "warm server" in hk_eta_core.py): it has the
index loaded and connections to the APIs open, so the answer comes back without either cost.
Otherwise it imports the code (Python caches the compiled bytecode, in the cache folder when the
skill folder is read-only), starts connecting while the index loads, answers, and then starts the
server for the next call.
"""
import os
import sys

SERVED = ("eta", "train", "lrt", "stop", "nearby", "route", "find")
ENV_KEYS = ("SSL_CERT_FILE", "SSL_CERT_DIR")


def data_dir():
    return os.environ.get("HK_ETA_DATA_DIR") or os.path.join(os.path.expanduser("~"), ".cache", "hk-transit-eta")


def server_path():
    """One server per Python version and environment (settings, proxy), so it answers as this process would."""
    import zlib
    env = sorted((k, v) for k, v in os.environ.items()
                 if k.startswith("HK_ETA_") or k.lower().endswith("_proxy") or k in ENV_KEYS)
    return os.path.join(data_dir(), "run", "s%d%d-%08x.sock" % (sys.version_info[0], sys.version_info[1],
                                                               zlib.crc32(repr(env).encode())))


def ask_server(path, core_file, argv):
    """The exit code after printing the warm server's answer, or None to run in-process."""
    if not os.path.exists(path):
        return None
    import json
    import socket
    st = os.stat(core_file)
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        s.settimeout(25)
        s.connect(path)
        s.sendall(json.dumps({"argv": argv, "key": [st.st_mtime_ns, st.st_size]}).encode() + b"\n")
        chunks = []
        while True:
            chunk = s.recv(1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
        reply = json.loads(b"".join(chunks).decode("utf-8"))
    except (OSError, ValueError):
        return None
    finally:
        s.close()
    if not isinstance(reply.get("code"), int):
        return None
    sys.stdout.write(reply.get("out", ""))
    sys.stderr.write(reply.get("err", ""))
    return reply["code"]


if __name__ == "__main__":
    here = os.path.dirname(os.path.abspath(__file__))
    argv = sys.argv[1:]
    path = None
    if argv[:1] and argv[0] in SERVED and os.name == "posix" and not os.environ.get("HK_ETA_NO_SERVER"):
        path = server_path()
        code = ask_server(path, os.path.join(here, "hk_eta_core.py"), argv)
        if code is not None:
            sys.exit(code)
    if getattr(sys, "pycache_prefix", "") is None and not os.access(here, os.W_OK):
        sys.pycache_prefix = os.path.join(data_dir(), "pycache")
    if here not in sys.path:
        sys.path.insert(0, here)
    import hk_eta_core as core
    if argv[:1] == ["--serve"] and len(argv) == 3:
        core.serve(argv[1], argv[2])
        sys.exit(0)
    core.prewarm(argv)
    code = core.main()
    if path:
        core.start_server(os.path.abspath(__file__), path, argv)  # the answer is already out
    sys.exit(code)
