#!/usr/bin/env python3
"""Serve the browser dev harness, firmware builds and a remote-control bridge.

Stdlib only, so it runs the same on raserver, a Mac or any Linux box offline:

    python3 web/serve.py --build papyrix=../papyrix-reader/.pio/build/dev_harness

Open http://localhost:8790 in Chrome (Web Serial needs localhost or https).
The bridge lets a script on this machine drive whichever browser tab holds the
USB device: see bridge.py.
"""
import argparse
import hashlib
import json
import re
import subprocess
import threading
import time
import uuid
from collections import deque
from http import HTTPStatus
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

STATIC = Path(__file__).resolve().parent / "static"

# ESP32-C3 image layout as PlatformIO flashes it (the X4 is C3-only).
# boot_app0 resets otadata so the bootloader starts app0 after an app-only update.
PARTS = [
    ("bootloader.bin", 0x0, "full"),
    ("partitions.bin", 0x8000, "full"),
    ("boot_app0.bin", 0xE000, "app"),
    ("firmware.bin", 0x10000, "app"),
]
NO_DEVICE_OPS = {"reconnect"}
DEFAULT_BOOT_APP0 = Path.home() / ".platformio/packages/framework-arduinoespressif32/tools/partitions/boot_app0.bin"


def git_describe(path: Path) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(path), "describe", "--tags", "--always", "--dirty"],
            capture_output=True, text=True, timeout=5,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


class State:
    def __init__(self, builds: dict, boot_app0: Path, captures: Path):
        self.builds = builds
        self.boot_app0 = boot_app0
        self.captures = captures
        self.lock = threading.Condition()
        self.queue = deque()
        self.results = {}
        self.log = deque(maxlen=5000)
        self.log_seq = 0
        self.page = {"seen": 0.0}

    def part_path(self, build: str, name: str):
        if build not in self.builds or name not in {p[0] for p in PARTS}:
            return None
        if name == "boot_app0.bin":
            return self.boot_app0 if self.boot_app0.is_file() else None
        p = self.builds[build] / name
        return p if p.is_file() else None

    def manifest(self) -> list:
        out = []
        for name, d in self.builds.items():
            parts = []
            for fname, offset, scope in PARTS:
                p = self.part_path(name, fname)
                if p:
                    st = p.stat()
                    parts.append({"file": fname, "offset": offset, "scope": scope, "size": st.st_size,
                                  "mtime": int(st.st_mtime)})
            fw = d / "firmware.bin"
            out.append({
                "name": name,
                "dir": str(d),
                "describe": git_describe(d),
                "sha256": hashlib.sha256(fw.read_bytes()).hexdigest()[:16] if fw.is_file() else "",
                "parts": parts,
            })
        return out

    # bridge: a CLI enqueues a command and blocks; the browser tab polls, runs it, posts the result.
    def submit(self, cmd: dict, timeout: float) -> dict:
        cid = uuid.uuid4().hex[:12]
        cmd = {**cmd, "id": cid}
        with self.lock:
            self.queue.append(cmd)
            self.lock.notify_all()
            deadline = time.time() + timeout
            while cid not in self.results:
                left = deadline - time.time()
                if left <= 0:
                    try:
                        self.queue.remove(cmd)
                    except ValueError:
                        pass
                    return {"id": cid, "ok": False, "error": "timeout: no browser tab with a connected device answered"}
                self.lock.wait(left)
            return self.results.pop(cid)

    def poll(self, wait: float, info: dict):
        # Several tabs may be open; only a tab holding the device takes device work.
        connected = info.get("connected") == "1"
        with self.lock:
            if connected or not self.page.get("seen") or time.time() - self.page["seen"] > wait + 5 \
                    or self.page.get("connected") != "1":
                self.page = {**info, "seen": time.time()}
            deadline = time.time() + wait
            while True:
                for cmd in self.queue:
                    if connected or cmd.get("op") in NO_DEVICE_OPS:
                        self.queue.remove(cmd)
                        return cmd
                left = deadline - time.time()
                if left <= 0:
                    return None
                self.lock.wait(left)

    def result(self, res: dict):
        with self.lock:
            self.results[res["id"]] = res
            self.lock.notify_all()

    def add_log(self, lines: list):
        with self.lock:
            for line in lines:
                self.log_seq += 1
                self.log.append((self.log_seq, line))

    def read_log(self, since: int) -> dict:
        with self.lock:
            return {"next": self.log_seq, "lines": [l for s, l in self.log if s > since]}


SAFE_NAME = re.compile(r"^[\w.\-/]+$")


def make_handler(state: State):
    class Handler(SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(STATIC), **kw)

        def log_message(self, fmt, *args):  # poll traffic would drown the console
            if "/api/bridge/poll" not in (self.path or ""):
                super().log_message(fmt, *args)

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def _json(self, obj, code=HTTPStatus.OK):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self) -> bytes:
            return self.rfile.read(int(self.headers.get("Content-Length") or 0))

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/api/builds":
                return self._json(state.manifest())
            m = re.fullmatch(r"/api/builds/([\w.\-]+)/([\w.\-]+)", u.path)
            if m:
                p = state.part_path(m[1], m[2])
                if not p:
                    return self._json({"error": "no such part"}, HTTPStatus.NOT_FOUND)
                data = p.read_bytes()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if u.path == "/api/bridge/poll":
                info = {k: v[0] for k, v in q.items()}
                cmd = state.poll(float(info.pop("wait", 20)), info)
                return self._json(cmd) if cmd else self._json({}, HTTPStatus.OK)
            if u.path == "/api/bridge/status":
                page = dict(state.page)
                page["age_s"] = round(time.time() - page["seen"], 1) if page["seen"] else None
                return self._json(page)
            if u.path == "/api/log":
                return self._json(state.read_log(int(q.get("since", ["0"])[0])))
            if u.path.startswith("/api/"):
                return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)
            return super().do_GET()

        def do_POST(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/api/bridge/cmd":
                cmd = json.loads(self._body())
                return self._json(state.submit(cmd, float(cmd.get("timeoutMs", 30000)) / 1000 + 5))
            if u.path == "/api/bridge/result":
                state.result(json.loads(self._body()))
                return self._json({"ok": True})
            if u.path == "/api/log":
                state.add_log(json.loads(self._body()).get("lines", []))
                return self._json({"ok": True})
            if u.path == "/api/captures":
                name = q.get("name", [""])[0]
                if not SAFE_NAME.match(name) or ".." in name or name.startswith("/"):
                    return self._json({"error": "bad name"}, HTTPStatus.BAD_REQUEST)
                dest = state.captures / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(self._body())
                return self._json({"ok": True, "path": str(dest)})
            return self._json({"error": "not found"}, HTTPStatus.NOT_FOUND)

    return Handler


def parse_builds(specs: list) -> dict:
    builds = {}
    for spec in specs:
        name, sep, d = spec.partition("=")
        if not sep or not re.fullmatch(r"[\w.\-]+", name):
            raise SystemExit(f"--build wants NAME=DIR, got {spec!r}")
        builds[name] = Path(d).expanduser().resolve()
    return builds


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--build", action="append", default=[], help="NAME=DIR of a PlatformIO build (repeatable)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8790)
    ap.add_argument("--boot-app0", type=Path, default=DEFAULT_BOOT_APP0)
    ap.add_argument("--captures", type=Path, default=Path("captures"))
    args = ap.parse_args(argv)
    state = State(parse_builds(args.build), args.boot_app0, args.captures.resolve())
    srv = ThreadingHTTPServer((args.host, args.port), make_handler(state))
    print(f"xtenia web harness on http://{args.host}:{args.port}  builds={list(state.builds)}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
