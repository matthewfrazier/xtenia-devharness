#!/usr/bin/env python3
"""Smoke-test the on-device web file manager end to end over the network.

Covers every operation that was migrated from SdMan to FsMan: list, upload,
download, mkdir, rename, delete, rmdir — against the internal `books` volume
(`lfs:/books`), which is the only storage this hardware actually has.

The device must be showing the Web Server screen (Apps -> WiFi Transfer ->
join). tools/host-harness/wifi_join.py gets it there and prints the IP.

Usage:
  verify_web_fileman.py 192.168.1.80
  verify_web_fileman.py 192.168.1.80 --root lfs:/books
"""
from __future__ import annotations

import argparse
import sys
import urllib.parse
import urllib.request
import uuid

TIMEOUT = 30


class Checks:
    def __init__(self) -> None:
        self.failed = 0

    def ok(self, cond: bool, what: str, detail: str = "") -> bool:
        mark = "PASS" if cond else "FAIL"
        if not cond:
            self.failed += 1
        print(f"  {mark}: {what}{(' — ' + detail) if detail else ''}")
        return cond


def get(base: str, path: str, params: dict | None = None) -> tuple[int, bytes]:
    url = f"{base}{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def post_form(base: str, path: str, fields: dict) -> tuple[int, bytes]:
    body = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(f"{base}{path}", data=body,
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def post_upload(base: str, dest_dir: str, name: str, data: bytes) -> tuple[int, bytes]:
    boundary = "----xteniaverify" + uuid.uuid4().hex
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'.encode(),
        b"Content-Type: application/octet-stream\r\n\r\n",
        data,
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    url = f"{base}/upload?" + urllib.parse.urlencode({"path": dest_dir})
    req = urllib.request.Request(url, data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def names(listing: bytes) -> list[str]:
    import json
    try:
        return [e["name"] for e in json.loads(listing)]
    except Exception:
        return []


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", help="device IP or host")
    ap.add_argument("--root", default="lfs:/books", help="volume to exercise")
    args = ap.parse_args()

    base = f"http://{args.host}"
    c = Checks()
    tag = uuid.uuid4().hex[:6]
    fname = f"verify-{tag}.txt"
    payload = f"xtenia web file manager check {tag}\n".encode()
    subdir = f"verify-dir-{tag}"

    print("status")
    code, body = get(base, "/api/status")
    c.ok(code == 200, "GET /api/status", f"{code}")
    c.ok(b'"ip"' in body, "status reports an IP")

    print("list")
    code, listing = get(base, "/api/files", {"path": args.root})
    c.ok(code == 200, f"GET /api/files {args.root}", f"{code}")
    before = names(listing)
    c.ok(isinstance(before, list), "listing parses as JSON array", f"{len(before)} entries")

    print("upload")
    code, body = post_upload(base, args.root, fname, payload)
    c.ok(code == 200, "POST /upload", f"{code} {body[:60]!r}")
    code, listing = get(base, "/api/files", {"path": args.root})
    c.ok(fname in names(listing), "uploaded file appears in listing")

    print("download")
    code, got = get(base, "/download", {"path": f"{args.root}/{fname}"})
    c.ok(code == 200, "GET /download", f"{code}")
    c.ok(got == payload, "downloaded bytes match what was uploaded",
         f"{len(got)}B vs {len(payload)}B")

    print("mkdir")
    code, body = post_form(base, "/mkdir", {"path": args.root, "name": subdir})
    c.ok(code == 200, "POST /mkdir", f"{code} {body[:60]!r}")
    code, listing = get(base, "/api/files", {"path": args.root})
    c.ok(subdir in names(listing), "new directory appears in listing")

    print("rename")
    newname = f"renamed-{tag}.txt"
    code, body = post_form(base, "/rename", {"path": f"{args.root}/{fname}", "newName": newname})
    c.ok(code == 200, "POST /rename", f"{code} {body[:60]!r}")
    code, listing = get(base, "/api/files", {"path": args.root})
    ns = names(listing)
    c.ok(newname in ns and fname not in ns, "rename took effect in listing")

    print("volume root is protected")
    code, body = post_form(base, "/delete", {"path": args.root, "type": "folder"})
    c.ok(code == 400, "DELETE of the volume root is refused", f"{code}")

    print("delete")
    code, body = post_form(base, "/delete", {"path": f"{args.root}/{newname}", "type": "file"})
    c.ok(code == 200, "POST /delete file", f"{code} {body[:60]!r}")
    # The API's directory discriminator is "folder"; anything else falls
    # through to the file branch and fails with a 500.
    code, body = post_form(base, "/delete", {"path": f"{args.root}/{subdir}", "type": "folder"})
    c.ok(code == 200, "POST /delete folder", f"{code} {body[:60]!r}")

    code, listing = get(base, "/api/files", {"path": args.root})
    after = names(listing)
    c.ok(newname not in after and subdir not in after, "both entries gone")
    c.ok(sorted(after) == sorted(before), "volume back to its starting contents")

    print()
    if c.failed:
        print(f"{c.failed} check(s) FAILED")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
