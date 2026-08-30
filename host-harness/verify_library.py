#!/usr/bin/env python3
"""Confirm every book on the card actually shows up in the on-device library.

"I copied files on and rebooted, are they there?" is the question a reader has
to answer correctly every time, and eyeballing a screenshot does not scale or
survive a regression. This compares the card's real contents against what the
device's file browser says it loaded, across a reboot.

The comparison replicates FileListState's visibility rules (isHidden /
isSupportedFile) so that a file which is legitimately not a book does not read
as a missing one. That duplication is deliberate: the point is to detect the
device disagreeing with the card, which needs an independent expectation
rather than the device's own opinion.

Usage:
  verify_library.py                       # SD root
  verify_library.py --path lfs:/books     # internal flash
  verify_library.py --no-reset            # skip the reboot, check current state
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from reader_soak import Device, NavigationError, go_home, press  # noqa: E402

# FileListState::isSupportedFile
SUPPORTED_EXT = {"epub", "xtc", "xtch", "xtg", "xth", "txt", "md", "markdown",
                 "fb2", "html", "htm"}
# FsHelpers::HIDDEN_FS_ITEMS, plus the dotfile and FOUND. rules in isHidden.
HIDDEN_NAMES = {"System Volume Information", "LOST.DIR", "$RECYCLE.BIN",
                "config", "XTCache", "sleep"}

LOADED_RE = re.compile(r"\[FILELIST\] Loaded (\d+) entries")
# harness `ls` rows: "-     391345 achilles.epub" / "d          0 config"
LS_ROW_RE = re.compile(r"^([-d])\s+(\d+)\s+(.+?)\s*$")


def is_hidden(name: str) -> bool:
    """FileListState::isHidden."""
    if name.startswith("."):
        return True
    if name in HIDDEN_NAMES:
        return True
    return name.startswith("FOUND.")


def is_supported_file(name: str) -> bool:
    """FileListState::isSupportedFile — extension match, case-insensitive."""
    if "." not in name:
        return False
    return name.rsplit(".", 1)[1].lower() in SUPPORTED_EXT


def parse_ls(output: str) -> list[tuple[str, bool]]:
    """(name, is_dir) for each row of harness `ls` output."""
    entries = []
    for line in output.splitlines():
        m = LS_ROW_RE.match(line)
        if m:
            entries.append((m.group(3), m.group(1) == "d"))
    return entries


def expected_entries(entries: list[tuple[str, bool]]) -> list[str]:
    """Names the device's file browser should show, in its sorted order."""
    visible = [name for name, is_dir in entries
               if not is_hidden(name) and (is_dir or is_supported_file(name))]
    return sorted(visible, key=str.lower)


# ------------------------------------------------------------------ device --

def card_listing(port: str, baud: int, path: str) -> list[tuple[str, bool]]:
    harness = str(Path(__file__).resolve().parent / "xtenia_harness.py")
    r = subprocess.run(["python3", harness, "--port", port, "--baud", str(baud),
                        "ls", path], capture_output=True, text=True, timeout=120)
    if r.returncode != 0:
        raise RuntimeError(f"ls {path} failed: {r.stderr.strip()[:200]}")
    return parse_ls(r.stdout)


def hard_reset(port: str, baud: int) -> None:
    import serial
    with serial.Serial(port, baud, timeout=0.2) as s:
        s.setDTR(False)
        s.setRTS(True)
        time.sleep(0.2)
        s.setRTS(False)


def reopen(port: str, baud: int, timeout: float = 20.0) -> Device:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            return Device(port, baud)
        except Exception:
            time.sleep(0.25)
    raise RuntimeError("device did not come back after reset")


def device_entry_count(dev: Device) -> int:
    """Open the file browser and read back how many entries it loaded."""
    go_home(dev)
    time.sleep(1.0)
    fresh = press(dev, "confirm", 3.0)
    for line in fresh:
        m = LOADED_RE.search(line)
        if m:
            return int(m.group(1))
    raise NavigationError(
        "file browser did not report an entry count; got:\n  " + "\n  ".join(fresh[:10]))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="/dev/ttyACM0")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--path", default="/", help="volume root to compare against")
    ap.add_argument("--no-reset", action="store_true",
                    help="do not reboot first; check the device as it stands")
    args = ap.parse_args()

    entries = card_listing(args.port, args.baud, args.path)
    expected = expected_entries(entries)
    print(f"card {args.path}: {len(entries)} raw entries, {len(expected)} should be visible")
    for name in expected:
        print(f"  {name}")

    if not args.no_reset:
        print("rebooting...")
        hard_reset(args.port, args.baud)
        dev = reopen(args.port, args.baud)
        time.sleep(8.0)
    else:
        dev = Device(args.port, args.baud)
        time.sleep(1.5)

    try:
        count = device_entry_count(dev)
    except NavigationError as e:
        print(f"FAIL: {e}", file=sys.stderr)
        return 2
    finally:
        dev.close()

    ok = count == len(expected)
    print(f"\ndevice loaded {count} entries, expected {len(expected)}")
    print("VERDICT: " + ("ok" if ok else "MISMATCH — a file on the card is not in the library"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
