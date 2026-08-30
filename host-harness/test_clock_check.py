#!/usr/bin/env python3
"""Tests for clock_check's log parsing.

The whole test rests on reading the firmware's CLOCK lines correctly: an HTTP
200 from /api/time only proves the request parsed, so the log is the evidence.
Misreading it would turn a broken clock into a green run.

Run: python3 tools/host-harness/test_clock_check.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from clock_check import latest_clock_event, parse_clock_line  # noqa: E402

failures = []


def check(cond: bool, label: str):
    print(("ok  " if cond else "FAIL") + f" {label}")
    if not cond:
        failures.append(label)


def main() -> int:
    # --- the four states Clock::begin/setEpoch can report --------------------
    ev = parse_clock_line("[204] [INF] [CLOCK] set epoch=1756500000 src=browser drift=0 ppm")
    check(ev == {"event": "set", "epoch": 1756500000, "source": "browser", "drift": 0},
          "parses an adopted epoch")

    ev = parse_clock_line("[113] [INF] [CLOCK] resumed: epoch=1756500123 src=browser drift=-42 ppm")
    check(ev == {"event": "resumed", "epoch": 1756500123, "source": "browser", "drift": -42},
          "parses a deep-sleep resume, including negative drift")

    ev = parse_clock_line("[113] [INF] [CLOCK] cold boot: restored approximate epoch=1756499000 (stale)")
    check(ev == {"event": "restored", "epoch": 1756499000, "source": "restored"},
          "parses a cold-boot restore")

    ev = parse_clock_line("[113] [INF] [CLOCK] cold boot: no stored time, clock unset")
    check(ev == {"event": "unset", "epoch": 0, "source": "none"},
          "parses the never-set state")

    ev = parse_clock_line("[CLOCK] drift 0 -> 37 ppm (err 12 s over 324000 s)")
    check(ev == {"event": "drift", "from": 0, "to": 37}, "parses a drift update")

    # An unset clock must never be mistaken for a valid epoch of 0, which
    # would read as 1970 and quietly pass a tolerance check against itself.
    check(parse_clock_line("[CLOCK] cold boot: no stored time, clock unset")["epoch"] == 0
          and parse_clock_line("[CLOCK] cold boot: no stored time, clock unset")["event"] == "unset",
          "unset is distinguishable from a real epoch")

    # --- non-clock lines ----------------------------------------------------
    check(parse_clock_line("[33] [INF] [SD] SD card detected (SPI 40000000 Hz)") is None,
          "an unrelated log line is not a clock event")
    check(parse_clock_line("") is None, "an empty line is not a clock event")
    check(parse_clock_line("[CLOCK] rejected implausible epoch 5 (floor 1735689600) from browser")
          is None, "a rejection is not treated as an adopted epoch")

    # --- scanning a log -----------------------------------------------------
    log = [
        "[INF] [CLOCK] cold boot: no stored time, clock unset",
        "[INF] [SD] SD card detected",
        "[INF] [CLOCK] set epoch=1756500000 src=browser drift=0 ppm",
        "[INF] [MAIN] idle",
    ]
    check(latest_clock_event(log)["event"] == "set", "finds the most recent clock event")
    check(latest_clock_event(log, "unset")["event"] == "unset",
          "can select an earlier event by kind")
    check(latest_clock_event(log, "resumed") is None,
          "absent event kind yields None rather than a wrong event")
    check(latest_clock_event([]) is None, "an empty log yields None")

    # Ordering matters: a stale 'unset' from the boot log must not mask a
    # later successful set.
    check(latest_clock_event(log, "set")["epoch"] == 1756500000,
          "a later set is not masked by an earlier unset")

    print(f"\n{len(failures)} failure(s)")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
