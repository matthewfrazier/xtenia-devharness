#!/usr/bin/env python3
"""Open a book from the file list and page forward, reporting render failures.

Built to chase "Failed to load page" appearing on most pages of a book. Paging
by hand through a device that takes ~1s per e-ink refresh does not produce a
usable record; this drives the pages and correlates each turn with the device
log lines it emitted, so a failure can be attributed to a specific page.

Reports, per page: whether the reader logged a failure, and the ERR/WARN lines
it emitted. Exit status is non-zero if any page failed.

Usage:
  page_through.py --index 2 --pages 12
  page_through.py --index 2 --pages 12 --capture-dir /tmp/shots
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from xtenia_harness import DEFAULT_ROTATE_DEG, Device, write_frame  # noqa: E402

# Both on-screen failure paths in ReaderState::renderEpubPage.
FAIL_PATTERNS = (
    "Failed to load page",
    "Failed to open content",
    "Memory error",
    "Page load error",
)


def press(dev: Device, btn: str, settle: float = 1.2) -> None:
    dev.send(f"press {btn}")
    time.sleep(0.35)
    dev.send(f"release {btn}")
    time.sleep(settle)


def walk_home(dev: Device, presses: int = 6) -> None:
    for _ in range(presses):
        press(dev, "back", 0.8)
    time.sleep(1.0)


def capture(dev: Device, out: Path, rotate: int | None) -> str | None:
    n0 = len(dev.frames)
    dev.send("dump fb")
    deadline = time.time() + 10
    while len(dev.frames) == n0 and time.time() < deadline:
        time.sleep(0.05)
    if len(dev.frames) == n0:
        return None
    meta, data = dev.frames[-1]
    out.parent.mkdir(parents=True, exist_ok=True)
    write_frame(meta, data, out, rotate_deg=rotate)
    return f"{meta.crc32:08x}"


def interesting(lines: list[str]) -> list[str]:
    out = []
    for line in lines:
        if "[ERR]" in line or "[WRN]" in line:
            out.append(line)
        elif any(p in line for p in FAIL_PATTERNS):
            out.append(line)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="/dev/ttyACM0")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--index", type=int, required=True,
                    help="0-based row in the file list")
    ap.add_argument("--pages", type=int, default=10)
    ap.add_argument("--open-wait", type=float, default=25.0,
                    help="seconds to wait for the first page after opening")
    ap.add_argument("--page-wait", type=float, default=4.0)
    ap.add_argument("--capture-dir", type=Path, default=None)
    ap.add_argument("--rotate", type=int, default=DEFAULT_ROTATE_DEG)
    args = ap.parse_args()

    dev = Device(args.port, args.baud)
    walk_home(dev)

    n0 = len(dev.logs)
    press(dev, "confirm", 2.5)                 # home -> file list
    for _ in range(args.index):
        press(dev, "down", 0.6)
    press(dev, "confirm", 3.0)                 # open
    time.sleep(args.open_wait)

    opened = list(dev.logs)[n0:]
    title = next((l for l in opened if "Opening" in l or "[READER] Entering" in l), "")
    print(f"opened index {args.index} {title}".rstrip())
    for line in interesting(opened):
        print(f"  open: {line}")

    failures = 0
    for i in range(args.pages):
        n = len(dev.logs)
        press(dev, "right", args.page_wait)    # page forward
        fresh = list(dev.logs)[n:]
        bad = [l for l in fresh if any(p in l for p in FAIL_PATTERNS)]
        errs = interesting(fresh)

        crc = None
        if args.capture_dir:
            crc = capture(dev, args.capture_dir / f"page-{i:02d}.png", args.rotate)

        status = "FAIL" if bad else "ok  "
        if bad:
            failures += 1
        print(f"  page {i:2d}: {status}" + (f"  crc={crc}" if crc else ""))
        for line in errs:
            print(f"          {line}")

    print(f"\n{failures}/{args.pages} pages failed")
    dev.close()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
