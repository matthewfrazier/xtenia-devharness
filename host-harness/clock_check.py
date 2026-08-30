#!/usr/bin/env python3
"""Verify the device clock end to end, without requiring NTP.

The unit has no 32.768 kHz crystal and, in the field, often no reachable NTP
server. Time therefore comes from whatever trustworthy source is at hand — a
browser POSTing its own clock to /api/time is the primary one, since the
device can host its own AP with no infrastructure WiFi at all.

What this checks, in order:

  set     — POST a known epoch and confirm the firmware adopted it, by its own
            log line rather than by trusting the HTTP 200.
  restore — hard reset and confirm the clock comes back from flash rather than
            starting at 1970. This is the cold-boot path: RTC memory is gone,
            so the restored value is a floor, not the truth, and the firmware
            correctly downgrades its source to `restored`.

Deep-sleep resume is deliberately NOT automated. Waking from deep sleep needs
a real GPIO low on the power pin; the harness injects button events in
software, which cannot wake a chip whose CPU is off. A host-driven reset does
wake it, but reports wakeup cause UNDEFINED, so it exercises the cold-boot
path and would silently pass while proving nothing about resume. Run
`--sleep-manual` to do that half with a finger on the button.

Usage:
  clock_check.py --ssid YOUR-NETWORK
  clock_check.py --ip 192.168.1.80
  clock_check.py --ip 192.168.1.80 --sleep-manual
"""
from __future__ import annotations

import argparse
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from xtenia_harness import Device  # noqa: E402

# Clock.cpp log lines. Matching these rather than the HTTP response is the
# point: the response only proves the request was parsed, not that the clock
# moved.
SET_RE = re.compile(r"\[CLOCK\] set epoch=(-?\d+) src=(\w+) drift=(-?\d+) ppm")
RESUMED_RE = re.compile(r"\[CLOCK\] resumed: epoch=(-?\d+) src=(\w+) drift=(-?\d+) ppm")
RESTORED_RE = re.compile(r"\[CLOCK\] cold boot: restored approximate epoch=(-?\d+)")
UNSET_RE = re.compile(r"\[CLOCK\] cold boot: no stored time, clock unset")
DRIFT_RE = re.compile(r"\[CLOCK\] drift (-?\d+) -> (-?\d+) ppm")


def parse_clock_line(line: str) -> dict | None:
    """Decode a CLOCK log line into a state dict, or None if it is not one."""
    m = SET_RE.search(line)
    if m:
        return {"event": "set", "epoch": int(m.group(1)),
                "source": m.group(2), "drift": int(m.group(3))}
    m = RESUMED_RE.search(line)
    if m:
        return {"event": "resumed", "epoch": int(m.group(1)),
                "source": m.group(2), "drift": int(m.group(3))}
    m = RESTORED_RE.search(line)
    if m:
        return {"event": "restored", "epoch": int(m.group(1)), "source": "restored"}
    if UNSET_RE.search(line):
        return {"event": "unset", "epoch": 0, "source": "none"}
    m = DRIFT_RE.search(line)
    if m:
        return {"event": "drift", "from": int(m.group(1)), "to": int(m.group(2))}
    return None


def latest_clock_event(lines, event: str | None = None) -> dict | None:
    """Most recent CLOCK event in `lines`, optionally of one kind."""
    for line in reversed(list(lines)):
        parsed = parse_clock_line(line)
        if parsed and (event is None or parsed["event"] == event):
            return parsed
    return None


def post_time(ip: str, epoch: int, offset_minutes: int, timeout: float = 15.0) -> str:
    """POST an epoch the way the device's own web page does."""
    body = urllib.parse.urlencode({"epoch": epoch, "offset": offset_minutes}).encode()
    req = urllib.request.Request(
        f"http://{ip}/api/time", data=body, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode()


def host_offset_minutes() -> int:
    """Minutes east of UTC for this host, matching the browser's convention."""
    local = time.localtime()
    return int(local.tm_gmtoff // 60)


def hard_reset(port: str, baud: int) -> None:
    """Pulse RTS to reset, the way esptool does."""
    import serial
    with serial.Serial(port, baud, timeout=0.2) as s:
        s.setDTR(False)
        s.setRTS(True)
        time.sleep(0.2)
        s.setRTS(False)


def reopen(port: str, baud: int, timeout: float = 20.0) -> Device:
    """Reopen after a reset; the USB CDC endpoint re-enumerates."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            return Device(port, baud)
        except Exception:
            time.sleep(0.25)
    raise RuntimeError("device did not come back after reset")


# ------------------------------------------------------------------- steps --

def step_set(dev: Device, ip: str, tolerance: int) -> tuple[bool, int]:
    """Set the clock and confirm the firmware says it adopted the value."""
    epoch = int(time.time())
    offset = host_offset_minutes()
    print(f"set: posting epoch={epoch} offset={offset} to {ip}")
    n = len(dev.logs)
    try:
        resp = post_time(ip, epoch, offset)
    except Exception as e:
        print(f"  FAIL: POST /api/time failed: {e}")
        return False, epoch
    print(f"  response: {resp.strip()}")

    deadline = time.time() + 10
    ev = None
    while time.time() < deadline and ev is None:
        ev = latest_clock_event(list(dev.logs)[n:], "set")
        if ev is None:
            time.sleep(0.2)
    if ev is None:
        print("  FAIL: firmware logged no 'set epoch=' line")
        return False, epoch

    delta = abs(ev["epoch"] - epoch)
    ok = ev["source"] == "browser" and delta <= tolerance
    print(f"  device adopted epoch={ev['epoch']} src={ev['source']} "
          f"drift={ev['drift']}ppm (off by {delta}s)")
    print("  " + ("ok" if ok else "FAIL: wrong source or epoch out of tolerance"))
    return ok, epoch


def step_restore(port: str, baud: int, set_epoch: int, tolerance: int) -> bool:
    """Reset and confirm the clock returns from flash rather than from 1970."""
    print("restore: hard reset, expecting a cold-boot restore from flash")
    hard_reset(port, baud)
    dev = reopen(port, baud)
    time.sleep(8.0)
    ev = latest_clock_event(dev.logs)
    dev.close()

    if ev is None:
        print("  FAIL: no CLOCK line in the boot log")
        return False
    if ev["event"] == "unset":
        print("  FAIL: device reports no stored time; the clock did not persist")
        return False
    if ev["event"] != "restored":
        print(f"  FAIL: expected a cold-boot restore, got {ev['event']}")
        return False

    # The stored value is written on every save, so it trails real time by at
    # most the gap between the last save and the reset — plus the reset itself.
    behind = int(time.time()) - ev["epoch"]
    ok = 0 <= behind <= tolerance
    print(f"  restored epoch={ev['epoch']} ({behind}s behind real time)")
    print("  " + ("ok" if ok else f"FAIL: {behind}s behind exceeds {tolerance}s"))
    return ok


def step_sleep_manual(dev: Device, hold_s: float) -> bool:
    """Sleep via the harness, then wait for a human to wake it.

    The harness can put the device to sleep (a software button event reaches
    SleepState fine) but cannot wake it: deep sleep powers down the CPU and
    only a real GPIO low on the power pin brings it back.
    """
    print("sleep: sending a power press to enter deep sleep")
    dev.send("press power")
    time.sleep(hold_s)
    dev.send("release power")
    time.sleep(5.0)
    before = int(time.time())
    print("  device should now be asleep.")
    print("  >>> press the physical POWER button to wake it, then wait <<<")

    deadline = time.time() + 180
    while time.time() < deadline:
        ev = latest_clock_event(dev.logs, "resumed")
        if ev:
            slept = int(time.time()) - before
            skew = int(time.time()) - ev["epoch"]
            print(f"  resumed epoch={ev['epoch']} src={ev['source']} "
                  f"drift={ev['drift']}ppm after ~{slept}s asleep (skew {skew}s)")
            return True
        time.sleep(0.5)
    print("  FAIL: no resume seen within 180s")
    return False


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", default="/dev/ttyACM0")
    ap.add_argument("--baud", type=int, default=921600)
    ap.add_argument("--ip", default=None, help="device IP, if already on WiFi")
    ap.add_argument("--ssid", default=None, help="join this network first")
    ap.add_argument("--tolerance", type=int, default=30,
                    help="seconds of slack allowed on an adopted/restored epoch")
    ap.add_argument("--sleep-manual", action="store_true",
                    help="also test deep-sleep resume; needs a physical button press")
    ap.add_argument("--power-hold", type=float, default=1.2)
    args = ap.parse_args()

    if not args.ip and not args.ssid:
        ap.error("pass --ip if the device is already on WiFi, or --ssid to join")

    ip = args.ip
    if ip is None:
        import subprocess
        joiner = str(Path(__file__).resolve().parent / "wifi_join.py")
        r = subprocess.run(["python3", joiner, "--port", args.port,
                            "--baud", str(args.baud), "--ssid", args.ssid],
                           capture_output=True, text=True, timeout=300)
        print(r.stdout.strip())
        m = re.search(r"(\d+\.\d+\.\d+\.\d+)", r.stdout)
        if not m:
            print("could not determine the device IP from wifi_join", file=sys.stderr)
            return 2
        ip = m.group(1)

    dev = Device(args.port, args.baud)
    results = {}
    try:
        results["set"], set_epoch = step_set(dev, ip, args.tolerance)
        if args.sleep_manual:
            results["sleep"] = step_sleep_manual(dev, args.power_hold)
    finally:
        dev.close()

    results["restore"] = step_restore(args.port, args.baud, set_epoch, args.tolerance)

    print("\n" + " ".join(f"{k}={'ok' if v else 'FAIL'}" for k, v in results.items()))
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
