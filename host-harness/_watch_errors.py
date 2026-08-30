#!/usr/bin/env python3
"""Live filtered tail of /dev/xteink. Streams every line that matches the
error/warn/page/cache/SD/EPUB pattern. Stdout is line-buffered for Monitor.
"""
import re
import serial
import sys
import time

PORT = "/dev/xteink"
BAUD = 921600

PATTERN = re.compile(
    r"\b(ERR|ERROR|WARN|FAIL|fail|panic|abort|assert|fatal|page|Page|"
    r"cache|CACHE|EPUB|epub|spine|render|font|image|IMAGE|broke|invalid|"
    r"missing|truncat|null|memcpy|stack|heap|alloc|crash|reset|empty|"
    r"timeout|stuck|retry|abort|drop)\b",
    re.I,
)


def main(duration: float = 600.0) -> int:
    try:
        s = serial.Serial(PORT, BAUD, timeout=0.2)
    except Exception as e:
        print(f"open failed: {e}", flush=True)
        return 2

    time.sleep(0.3)
    s.read(65536)  # drain stale

    print(f"watching {PORT} for {duration:.0f}s — keep paging the device",
          flush=True)
    end = time.time() + duration
    buf = b""
    while time.time() < end:
        c = s.read(8192)
        if not c:
            continue
        buf += c
        while b"\n" in buf:
            i = buf.index(b"\n")
            line = buf[:i].decode("utf-8", errors="replace").rstrip("\r")
            buf = buf[i + 1:]
            if PATTERN.search(line):
                print(line, flush=True)
    return 0


if __name__ == "__main__":
    secs = float(sys.argv[1]) if len(sys.argv) > 1 else 600.0
    sys.exit(main(secs))
