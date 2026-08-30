#!/usr/bin/env python3
"""Push EPUBs from a calibre library onto the reader over WiFi.

Works against a *headless* calibre-server install, which the Calibre Wireless
Device protocol cannot (that protocol lives in the calibre desktop GUI — see
issue #1). This reads the library straight off disk, read-only, and uploads
through the device's own HTTP file manager, so it needs no calibre credentials
and never writes to the library.

metadata.db is opened `mode=ro` via a file: URI. calibredb refuses to touch a
library while calibre-server is running, and rightly so — but a read-only
sqlite read is safe, at worst slightly stale.

The device must be showing the Web Server screen; tools/host-harness/
wifi_join.py gets it there and prints the IP.

Usage:
  sync_calibre.py 192.168.1.80 --dry-run
  sync_calibre.py 192.168.1.80                    # -> SD root
  sync_calibre.py 192.168.1.80 --root lfs:/books  # -> internal flash
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_LIBRARY = Path("/home/ra/calibre-library")
TIMEOUT = 300


def library_epubs(library: Path) -> list[tuple[str, Path, int]]:
    """(title, absolute path, size) for every EPUB in the library."""
    db = library / "metadata.db"
    if not db.exists():
        raise SystemExit(f"no metadata.db under {library}")
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT b.title, b.path, d.name, d.uncompressed_size "
        "FROM books b JOIN data d ON d.book = b.id "
        "WHERE d.format = 'EPUB' ORDER BY b.title"
    ).fetchall()
    con.close()

    out = []
    for title, bookdir, name, size in rows:
        path = library / bookdir / f"{name}.epub"
        if path.exists():
            out.append((title, path, path.stat().st_size))
        else:
            print(f"  missing on disk, skipping: {path}", file=sys.stderr)
    return out


def device_listing(host: str, root: str) -> dict[str, int]:
    url = f"http://{host}/api/files?" + urllib.parse.urlencode({"path": root})
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            entries = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise SystemExit(f"cannot list {root} on {host}: HTTP {e.code}")
    except urllib.error.URLError as e:
        raise SystemExit(f"cannot reach {host}: {e.reason}")
    return {e["name"]: e.get("size", 0) for e in entries if not e.get("isDirectory")}


def upload(host: str, root: str, name: str, data: bytes) -> tuple[int, str]:
    boundary = "----xteniacalibre" + uuid.uuid4().hex
    body = b"".join([
        f"--{boundary}\r\n".encode(),
        f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'.encode(),
        b"Content-Type: application/epub+zip\r\n\r\n",
        data,
        f"\r\n--{boundary}--\r\n".encode(),
    ])
    url = f"http://{host}/upload?" + urllib.parse.urlencode({"path": root})
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("host", help="device IP or host")
    ap.add_argument("--library", type=Path, default=DEFAULT_LIBRARY)
    ap.add_argument("--root", default="/",
                    help="device destination: '/' for SD (default), 'lfs:/books' for flash")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    books = library_epubs(args.library)
    if not books:
        print("no EPUBs in the library")
        return 0

    present = device_listing(args.host, args.root)
    print(f"library: {len(books)} EPUB(s)   device {args.root}: {len(present)} file(s)\n")

    sent = skipped = failed = 0
    for title, path, size in books:
        name = path.name
        if present.get(name) == size:
            print(f"  skip   {title[:44]:46} (already there, {size/1e6:.2f} MB)")
            skipped += 1
            continue
        if args.dry_run:
            dest = f"{args.root.rstrip('/')}/{name}"
            print(f"  would  {title[:44]:46} {size/1e6:.2f} MB -> {dest}")
            sent += 1
            continue

        code, body = upload(args.host, args.root, name, path.read_bytes())
        if code == 200:
            print(f"  sent   {title[:44]:46} {size/1e6:.2f} MB")
            sent += 1
        else:
            print(f"  FAIL   {title[:44]:46} HTTP {code}: {body.strip()[:60]}")
            failed += 1

    verb = "would send" if args.dry_run else "sent"
    print(f"\n{verb} {sent}, skipped {skipped}, failed {failed}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
