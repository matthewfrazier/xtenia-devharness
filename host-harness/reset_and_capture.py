#!/usr/bin/env python3
"""Reset the X4 and capture the boot log across USB CDC re-enumeration.

The device speaks over the ESP32-C3's USB Serial/JTAG peripheral, so the
CDC endpoint disappears and comes back when the chip resets. A reader that
holds the port open across the reset sees the ROM/bootloader banner and then
nothing at all — the handle it is holding refers to the old enumeration.
That silence looks exactly like a hung application, which is why this is a
script and not an inline one-liner: it is the difference between "the
firmware crashed" and "you kept the wrong file descriptor".

Usage:
  reset_and_capture.py                 # reset, capture 15s
  reset_and_capture.py --seconds 30
  reset_and_capture.py --no-reset      # just attach and listen
"""
from __future__ import annotations

import argparse
import sys
import time

import serial

DEFAULT_PORT = "/dev/ttyACM0"
DEFAULT_BAUD = 115200


def pulse_reset(port: str, baud: int) -> None:
    """Hard-reset via RTS, then release the handle so CDC can re-enumerate."""
    with serial.Serial(port, baud, timeout=0.2) as s:
        s.setDTR(False)
        s.setRTS(True)
        time.sleep(0.2)
        s.setRTS(False)


def reopen(port: str, baud: int, deadline: float) -> serial.Serial | None:
    """Wait for the port to come back after re-enumeration."""
    while time.time() < deadline:
        try:
            return serial.Serial(port, baud, timeout=0.5)
        except (serial.SerialException, OSError):
            time.sleep(0.25)
    return None


def capture(ser: serial.Serial, seconds: float) -> int:
    end = time.time() + seconds
    total = 0
    while time.time() < end:
        try:
            data = ser.read(4096)
        except (serial.SerialException, OSError) as exc:
            print(f"[reset_and_capture] port dropped: {exc}", file=sys.stderr)
            break
        if data:
            total += len(data)
            sys.stdout.write(data.decode("utf-8", "replace"))
            sys.stdout.flush()
    return total


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default=DEFAULT_PORT)
    ap.add_argument("--baud", type=int, default=DEFAULT_BAUD)
    ap.add_argument("--seconds", type=float, default=15.0, help="capture window")
    ap.add_argument("--no-reset", action="store_true", help="attach without resetting")
    args = ap.parse_args()

    if not args.no_reset:
        try:
            pulse_reset(args.port, args.baud)
        except (serial.SerialException, OSError) as exc:
            print(f"[reset_and_capture] cannot open {args.port}: {exc}", file=sys.stderr)
            return 2

    ser = reopen(args.port, args.baud, time.time() + 20)
    if ser is None:
        print(f"[reset_and_capture] {args.port} did not come back", file=sys.stderr)
        return 2

    with ser:
        total = capture(ser, args.seconds)

    if total == 0:
        print("[reset_and_capture] no bytes received — device is silent", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
