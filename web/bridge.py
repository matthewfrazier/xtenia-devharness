#!/usr/bin/env python3
"""Drive the device attached to an open web-harness browser tab, from a shell.

    bridge.py status
    bridge.py send ping --expect PONG
    bridge.py press down
    bridge.py frame out.png [--rotate 90]
    bridge.py flash papyrix [--full]
    bridge.py scenario host-harness/scenarios/page_turn.yaml
    bridge.py log [--follow]

The browser tab must be open (and connected to the device) on the machine the
device is plugged into, pointed at the same serve.py as --url.
"""
import argparse
import base64
import json
import sys
import time
import urllib.request
from pathlib import Path


def call(url, path, payload=None, timeout=60):
    req = urllib.request.Request(url.rstrip("/") + path, method="POST" if payload is not None else "GET")
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, data, timeout=timeout) as r:
        return json.loads(r.read() or b"{}")


def run(url, cmd, timeout_ms):
    res = call(url, "/api/bridge/cmd", {**cmd, "timeoutMs": timeout_ms}, timeout=timeout_ms / 1000 + 15)
    if not res.get("ok"):
        sys.exit(f"FAILED: {res.get('error')}")
    return res.get("result", {})


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default="http://127.0.0.1:8790")
    sub = ap.add_subparsers(dest="op", required=True)
    sub.add_parser("status")
    s = sub.add_parser("send"); s.add_argument("line"); s.add_argument("--expect"); s.add_argument("--timeout", type=int, default=3000)
    p = sub.add_parser("press"); p.add_argument("btn")
    f = sub.add_parser("frame"); f.add_argument("out", type=Path); f.add_argument("--rotate", type=int, default=0)
    fl = sub.add_parser("flash"); fl.add_argument("build"); fl.add_argument("--full", action="store_true")
    sc = sub.add_parser("scenario"); sc.add_argument("file", type=Path)
    lg = sub.add_parser("log"); lg.add_argument("--follow", action="store_true"); lg.add_argument("--since", type=int, default=0)
    sub.add_parser("reconnect")
    a = ap.parse_args(argv)

    if a.op == "status":
        print(json.dumps(call(a.url, "/api/bridge/status"), indent=1))
    elif a.op == "send":
        r = run(a.url, {"op": "send", "line": a.line, "expect": a.expect, "waitMs": a.timeout}, a.timeout + 5000)
        print("\n".join(r.get("lines", [])))
        if a.expect and not r.get("matched"):
            sys.exit(f"no line matched {a.expect!r}")
    elif a.op == "press":
        r = run(a.url, {"op": "send", "line": f"press {a.btn}", "expect": r"^R: ", "waitMs": 3000}, 8000)
        print("\n".join(r.get("lines", [])) or "(no refresh within 3 s)")
    elif a.op == "frame":
        r = run(a.url, {"op": "frame", "rotate": a.rotate}, 15000)
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_bytes(base64.b64decode(r["png"]))
        print(f"{a.out}  {r['header']}")
    elif a.op == "flash":
        r = run(a.url, {"op": "flash", "build": a.build, "full": a.full}, 300000)
        print("\n".join(r.get("log", [])))
    elif a.op == "scenario":
        r = run(a.url, {"op": "scenario", "text": a.file.read_text()}, 600000)
        print("\n".join(r.get("log", [])))
    elif a.op == "reconnect":
        print(json.dumps(run(a.url, {"op": "reconnect"}, 15000)))
    elif a.op == "log":
        since = a.since
        while True:
            r = call(a.url, f"/api/log?since={since}")
            for line in r["lines"]:
                print(line, flush=True)
            since = r["next"]
            if not a.follow:
                break
            time.sleep(1)


if __name__ == "__main__":
    main()
