#!/usr/bin/env python3
"""Measure SD subsystem reliability across repeated cold boots and I/O.

Written because a card that was physically in the slot the whole time was not
detected for an entire session, and "is the hardware flaky?" is not a question
to answer by opinion. This produces a failure rate.

Two independent things are measured, because they fail for different reasons:

  detection — does the card enumerate at all, and at what SPI clock? The
    firmware cascades 40/20/10/4 MHz (SDCardManager::begin). A card that
    only ever comes up at 40 MHz is healthy; one that needs the lower rungs,
    or that intermittently fails the whole ladder, is marginal — bad
    contacts, a tired card, or too much bus loading.

  I/O — once mounted, does a written file read back byte-identical? Detection
    can succeed while transfers corrupt, which is the more dangerous failure
    because nothing reports it.

Usage:
  sd_reliability.py --cycles 20
  sd_reliability.py --cycles 20 --io-bytes 65536
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from xtenia_harness import Device  # noqa: E402

DETECT_RE = re.compile(r"\[SD\] SD card detected \(SPI (\d+) Hz\)")
FAIL_RE = re.compile(r"\[SD\] SD card not detected")


def reset_and_watch(port: str, baud: int, settle: float) -> tuple[list[int], bool, list[str]]:
    """Hard-reset, then collect SD detection results from the boot log.

    The port is closed and reopened around the reset because the ESP32-C3
    speaks over USB Serial/JTAG: the CDC endpoint re-enumerates and a handle
    held across the reset goes deaf.
    """
    import serial

    with serial.Serial(port, baud, timeout=0.2) as s:
        s.setDTR(False)
        s.setRTS(True)
        time.sleep(0.2)
        s.setRTS(False)

    deadline = time.time() + 20
    dev = None
    while time.time() < deadline and dev is None:
        try:
            dev = Device(port, baud)
        except Exception:
            time.sleep(0.25)
    if dev is None:
        return [], False, ["port did not come back after reset"]

    time.sleep(settle)
    lines = list(dev.logs)
    dev.close()

    speeds = [int(m.group(1)) for line in lines for m in [DETECT_RE.search(line)] if m]
    failed = any(FAIL_RE.search(line) for line in lines)
    errors = [l for l in lines if "[ERR]" in l]
    return speeds, failed, errors


def io_check(port: str, baud: int, size: int, tmp: Path) -> tuple[bool, str]:
    """Write a file to SD via the harness, read it back, compare digests."""
    import subprocess

    harness = str(Path(__file__).resolve().parent / "xtenia_harness.py")
    payload = bytes((i * 7 + 13) & 0xFF for i in range(size))
    src = tmp / "sd_io_src.bin"
    dst = tmp / "sd_io_dst.bin"
    src.write_bytes(payload)

    put = subprocess.run(["python3", harness, "--port", port, "--baud", str(baud),
                          "put", str(src), "/sd_io_test.bin"],
                         capture_output=True, text=True, timeout=180)
    if put.returncode != 0:
        return False, f"put failed: {put.stderr.strip()[:120]}"

    get = subprocess.run(["python3", harness, "--port", port, "--baud", str(baud),
                          "get", "/sd_io_test.bin", "--out", str(dst)],
                         capture_output=True, text=True, timeout=180)
    if get.returncode != 0:
        return False, f"get failed: {get.stderr.strip()[:120]}"

    got = dst.read_bytes()
    subprocess.run(["python3", harness, "--port", port, "--baud", str(baud),
                    "rm", "/sd_io_test.bin"], capture_output=True, text=True, timeout=60)

    if len(got) != size:
        return False, f"size mismatch: wrote {size}, read {len(got)}"
    if hashlib.sha256(got).digest() != hashlib.sha256(payload).digest():
        first = next((i for i in range(size) if got[i] != payload[i]), -1)
        return False, f"content mismatch, first bad byte at {first}"
    return True, "ok"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="/dev/ttyACM0")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--cycles", type=int, default=10)
    ap.add_argument("--settle", type=float, default=8.0,
                    help="seconds to collect boot log after reset")
    ap.add_argument("--io-bytes", type=int, default=32768)
    ap.add_argument("--tmp", type=Path, default=Path("/tmp"))
    args = ap.parse_args()

    print(f"SD reliability: {args.cycles} reset cycles, {args.io_bytes} B I/O check each\n")

    detect_ok = 0
    speed_counts: dict[int, int] = {}
    detect_failures = []
    io_ok = 0
    io_failures = []

    for i in range(args.cycles):
        speeds, failed, errors = reset_and_watch(args.port, args.baud, args.settle)
        if speeds and not failed:
            detect_ok += 1
            for sp in speeds:
                speed_counts[sp] = speed_counts.get(sp, 0) + 1
            shown = "/".join(f"{s // 1000000}MHz" for s in speeds)
        else:
            detect_failures.append((i, errors[:3]))
            shown = "NOT DETECTED"

        ok, detail = io_check(args.port, args.baud, args.io_bytes, args.tmp)
        if ok:
            io_ok += 1
        else:
            io_failures.append((i, detail))

        print(f"  cycle {i:2d}: detect {shown:20} io {'ok' if ok else 'FAIL ' + detail}")

    print(f"\ndetection: {detect_ok}/{args.cycles} boots")
    for sp in sorted(speed_counts, reverse=True):
        print(f"  {sp // 1000000} MHz: {speed_counts[sp]} time(s)")
    for idx, errs in detect_failures:
        print(f"  cycle {idx} failed; errors: {errs}")

    print(f"io: {io_ok}/{args.cycles} round-trips byte-identical")
    for idx, detail in io_failures:
        print(f"  cycle {idx}: {detail}")

    bad = (detect_ok != args.cycles) or (io_ok != args.cycles)
    print("\nVERDICT: " + ("FLAKY — see failures above" if bad else "clean across all cycles"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
