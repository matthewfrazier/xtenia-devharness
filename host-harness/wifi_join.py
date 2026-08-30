#!/usr/bin/env python3
"""Drive the X4 from the home screen into a joined Wi-Fi + running web server.

Why a script and not a scenario YAML: device state persists across harness
invocations (the port open does not reset the chip), and the scenario
runner's capture_frame can hand back a stale frame, so a nav sequence split
across processes is neither reproducible nor observable. Everything here
happens on ONE connection, and the run first walks back to the home screen
so the outcome does not depend on where the last run stopped.

Nav path (see HomeState.cpp / AppLauncherState.cpp / NetworkState.cpp):
  home --left--> apps --confirm--> "File Transfer" --confirm--> mode select
       --confirm--> Wi-Fi list --down x N--> --confirm--> connect

Usage:
  wifi_join.py --list                       # stop at the network list, capture it
  wifi_join.py --index 3                    # select the 4th entry and connect
  wifi_join.py --index 3 --out shot.png
"""
from __future__ import annotations

import argparse
import re
import sys
import time
from pathlib import Path

import serial

sys.path.insert(0, str(Path(__file__).resolve().parent))
from xtenia_harness import DEFAULT_ROTATE_DEG, Device, write_frame  # noqa: E402

IP_RE = re.compile(r"Connected, IP: ([0-9.]+)")
SERVER_RE = re.compile(r"Server started at (\S+)")


# Hold long enough that the press and the release land in different device
# loop iterations. At 0.12s they were arriving in the same millisecond — the
# input manager samples button state once per loop, so it saw the button
# already released and emitted no ButtonPress at all. The symptom is a press
# that produces no log line and no state change, which reads as a dead UI.
PRESS_HOLD_S = 0.35


def press(dev: Device, btn: str, settle: float = 0.9) -> None:
    dev.send(f"press {btn}")
    time.sleep(PRESS_HOLD_S)
    dev.send(f"release {btn}")
    time.sleep(settle)


def capture(dev: Device, out: Path, rotate: int | None) -> None:
    n0 = len(dev.frames)
    dev.send("dump fb")
    deadline = time.time() + 10
    while len(dev.frames) == n0 and time.time() < deadline:
        time.sleep(0.05)
    if len(dev.frames) == n0:
        print("no frame received", file=sys.stderr)
        return
    meta, data = dev.frames[-1]
    write_frame(meta, data, out, rotate_deg=rotate)
    print(f"saved {out} ({meta.w}x{meta.h}, hash={meta.crc32:08x})")


def walk_home(dev: Device, max_presses: int = 8) -> bool:
    """Press Back until the home state announces itself.

    Screen depth varies (a failed connection sits three levels down), so a
    fixed number of Back presses either stops short or overshoots — and every
    press after that shifts the whole nav sequence, which is how a run ends up
    selecting the wrong network. Watch the log instead of counting.
    """
    for _ in range(max_presses):
        n0 = len(dev.logs)
        press(dev, "back", settle=0.9)
        if any("[HOME] Entering" in line for line in list(dev.logs)[n0:]):
            time.sleep(0.8)
            return True
    # Already home when we started: Back is inert there, so no transition was
    # ever logged. Fall back to the most recent state announcement in the log
    # — scanning a fixed-size tail misses it whenever the backs generated more
    # chatter than the window, or the log was freshly cleared by a reboot.
    for line in reversed(list(dev.logs)):
        if "] Entering" in line:
            return "[HOME]" in line
    # No state announcement at all: the log buffer is per-process and the
    # device is silent while idle, so starting the run already at home leaves
    # nothing to match. Eight Back presses land at home from anywhere in the
    # UI, so treat silence as success and let the scan wait be the real check.
    return True


COUNT_RE = re.compile(r"Scan found (\d+) visible networks")
CONNECTING_RE = re.compile(r"Connecting to: (.+?)\s*$")


def network_count(dev: Device) -> int | None:
    for line in reversed(list(dev.logs)):
        m = COUNT_RE.search(line)
        if m:
            return int(m.group(1))
    return None


def nav_to_list(dev: Device) -> bool:
    """home -> Apps -> WiFi Transfer -> mode select -> scanned network list."""
    if not walk_home(dev):
        return False
    press(dev, "left", settle=1.4)      # home -> apps
    press(dev, "confirm", settle=1.4)   # apps -> WiFi Transfer -> network
    press(dev, "confirm", settle=1.5)   # mode select -> join a network
    return wait_for_log(dev, "Scan found", 25.0)


def select_ssid(dev: Device, ssid: str, count: int) -> bool:
    """Walk the rows of ONE scan until confirming a row connects to `ssid`.

    Scan order follows signal strength and reshuffles on every scan, so a row
    index is only meaningful within a single list — re-scanning between
    attempts makes the walk chase a moving target. Stay in the list: a row
    with no stored credential opens the password keyboard, whose Back returns
    to the list (NetworkState::handlePasswordEntry), so Back-then-Down is the
    correct step to the next candidate.
    """
    for row in range(count):
        n0 = len(dev.logs)
        press(dev, "confirm", settle=2.5)
        fresh = list(dev.logs)[n0:]
        print(f"[row {row}] {' | '.join(fresh)}", file=sys.stderr)
        for line in fresh:
            m = CONNECTING_RE.search(line)
            if m:
                if m.group(1) == ssid:
                    return True
                break
        press(dev, "back", settle=1.2)   # keyboard -> list
        press(dev, "down", settle=0.5)
    return False


def wait_for_log(dev: Device, needle: str, timeout: float) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if any(needle in line for line in list(dev.logs)):
            return True
        time.sleep(0.1)
    return False


def find_ip(dev: Device, timeout: float) -> str | None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        for line in list(dev.logs):
            m = IP_RE.search(line)
            if m:
                return m.group(1)
        time.sleep(0.2)
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="/dev/ttyACM0")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--ssid", default=None,
                    help="network to join; must already be in the credential store")
    ap.add_argument("--list", action="store_true",
                    help="stop at the Wi-Fi list and capture it")
    ap.add_argument("--out", default="/tmp/wifi-join.png")
    ap.add_argument("--rotate", type=int, default=DEFAULT_ROTATE_DEG)
    ap.add_argument("--connect-timeout", type=float, default=30.0)
    args = ap.parse_args()

    if not args.ssid and not args.list:
        ap.error("pass --list to inspect the network list, or --ssid NAME to join")

    dev = Device(args.port, args.baud)
    # Opening the port does NOT reset the device (the harness leaves DTR/RTS
    # alone), so a run inherits whatever screen the last one left behind.
    # Walk back to home first — otherwise the nav sequence below is applied
    # to the wrong state and lands somewhere arbitrary. Back is inert on the
    # home screen when no book is open, so over-pressing is safe.
    if not nav_to_list(dev):
        print("never reached a scanned network list", file=sys.stderr)
        dev.close()
        return 2

    out = Path(args.out)
    if args.list:
        capture(dev, out, args.rotate)
        dev.close()
        return 0

    count = network_count(dev) or 8
    # A press issued immediately after the port opens can be swallowed, so
    # spend one throwaway press settling before the walk starts.
    press(dev, "up", settle=0.5)
    if not select_ssid(dev, args.ssid, count):
        print(f"{args.ssid!r} not reachable from any row (tried {count})", file=sys.stderr)
        capture(dev, out, args.rotate)
        dev.close()
        return 1

    ip = find_ip(dev, args.connect_timeout)

    url = None
    if ip:
        # Dismiss the "Connected!" screen; the web server starts on the way
        # to the server screen. Saving the credential may interpose a prompt,
        # so confirm twice — the second press is inert if it did not appear.
        press(dev, "confirm", settle=2.0)
        press(dev, "confirm", settle=2.0)
        for line in reversed(list(dev.logs)):
            m = SERVER_RE.search(line)
            if m:
                url = m.group(1)
                break

    time.sleep(2.0)
    capture(dev, out, args.rotate)
    dev.close()

    if url:
        print(f"web server: {url}")
    if not ip:
        print("no 'Connected, IP:' line seen", file=sys.stderr)
        print("--- device log tail ---", file=sys.stderr)
        for line in list(dev.logs)[-40:]:
            print(line, file=sys.stderr)
        return 1
    print(f"device IP: {ip}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
